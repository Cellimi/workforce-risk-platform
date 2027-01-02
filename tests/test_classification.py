"""The classifier (the owner's machine learning spec, step 4).

Accepted when the trained model beats the keyword rules on the held-out set, and no code is
committed without a person's approval or the auto-accept bar. Also: the words are read from
CSV columns, Word files and text PDFs, and a scan goes to a person; a code the client's
mapping gives beats the model; three categories always go to a person; a decision is kept
in the engagement's folder, never the database; the evidence is for record-level roles only.
"""

from __future__ import annotations

import csv
import io
import json
import zipfile
from pathlib import Path

import pytest

from classifier_fixture import narrated_template, template_files
from test_accounts_engagements import ANALYST, CLIENT, LEAD, Installation
from wri_engine.api.state import EngineState
from wri_engine.classification.evaluate import compare, score, split, synthetic_examples
from wri_engine.classification.intake import (
    CaseText,
    Letter,
    current_proposer,
    keep_model,
    models_in,
    propose,
    read_letters,
)
from wri_engine.classification.letter_facts import read_letter
from wri_engine.classification.model import HYPERPARAMETERS, TrainedModel, train
from wri_engine.classification.review import (
    APPROVED,
    AUTO_ACCEPTED,
    CORRECTED,
    FILE_NAME,
    Decision,
    DecisionBook,
    standings,
)
from wri_engine.classification.rules import NEEDS_REVIEW, RULES, KeywordRules, load_keywords
from wri_engine.classification.text import extract, normalize
from wri_engine.generator.generate import generate
from wri_engine.model_settings import load_model_settings
from wri_engine.orgconfig import default_org_config
from wri_engine.schema import ActionType

SEED = 20260917
TRAIN_SEEDS = (20260917, 101, 202)
HELD_OUT_SEED = 7  # never used to choose anything about the model


@pytest.fixture(scope="module")
def synthetic(tmp_path_factory) -> dict[int, Path]:
    root = tmp_path_factory.mktemp("synthetic")
    out = {}
    for seed in (*TRAIN_SEEDS, HELD_OUT_SEED):
        out[seed] = root / str(seed)
        generate(seed=seed, narratives=True).write(out[seed])
    return out


@pytest.fixture(scope="module")
def comparison(synthetic):
    learn = [e for s in TRAIN_SEEDS for e in synthetic_examples(synthetic[s])]
    held = synthetic_examples(synthetic[HELD_OUT_SEED])
    return compare(learn, held, seed=SEED, trained_on="2027-01-02")


def _state(tmp_path, **changes) -> tuple[EngineState, dict]:
    legacy = narrated_template(tmp_path / "source", **changes)
    state = EngineState(
        default_source=tmp_path / "source", classification_dir=tmp_path / "classification"
    )
    state.load()
    return state, legacy


def _rows(path: Path) -> list[dict]:
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


def _total(state: EngineState):
    return sum(li.amount for ac in state.run().action_costs for li in ac.line_items)


# ---------------------------------------------------------------------------
# the acceptance line
# ---------------------------------------------------------------------------
def test_the_trained_model_beats_the_rules_on_the_held_out_set(comparison):
    assert comparison.held_out > 500
    assert comparison.model_beats_rules
    assert comparison.model.macro_f1 > comparison.rules.macro_f1 + 0.05
    # Per category, not overall: each category is scored on its own.
    model = {c.category: c for c in comparison.model.by_category}
    assert set(model) >= {"attendance_awol", "use_of_force", NEEDS_REVIEW}
    assert model[NEEDS_REVIEW].recall == 1.0  # theft and ethics go to a person


def test_no_code_is_committed_without_approval_or_the_bar(tmp_path):
    state, legacy = _state(tmp_path)
    queue = state.proposals.queue
    waiting = {q.case.action_id for q in queue}
    assert waiting and waiting <= set(legacy)
    costed = {a.action_id for a in state.dataset.actions}
    assert not waiting & costed
    report = state.report.as_dict()
    assert report["counts_by_rule"]["awaiting_code_review"] == len(waiting)
    assert waiting <= set(state.report.blocked_action_ids)
    # Nothing was accepted without a person: no decision has been made yet.
    assert DecisionBook(tmp_path / "classification").everything() == []
    # The queue starts with what the proposer is least sure of.
    scores = [q.proposal.score for q in queue]
    assert scores == sorted(scores)


# ---------------------------------------------------------------------------
# reading words
# ---------------------------------------------------------------------------
def test_words_are_read_from_word_files_and_text_pdfs(synthetic):
    directory = synthetic[SEED]
    rows = _rows(directory / "truth" / "letters.csv")
    for row in rows:
        extracted = extract(row["file"], (directory / row["file"]).read_bytes())
        assert extracted.readable, row["file"]
        assert row["ACTN_NBR"] in extracted.text
        facts = read_letter(extracted.text)
        assert facts.incident_date.value == row["incident_date"], row["file"]
        assert facts.decision_date.value == row["decision_date"], row["file"]
        days = int(row["suspension_days"] or 0)
        low, high = ActionType(row["action_type"]).expected_suspension_days
        if low <= days <= high:
            assert facts.penalty.value == row["action_type"], row["file"]
        else:
            # The generator seeds rows whose days contradict their action type. The letter
            # is read as it is written, and the reviewer sees the two side by side.
            assert facts.penalty.value != row["action_type"]
        assert (facts.suspension_days.value if facts.suspension_days else "0") == (
            row["suspension_days"] or "0"
        )
        assert facts.charge is not None
        # Each fact is shown beside the words it was read from.
        for fact in (facts.incident_date, facts.decision_date, facts.penalty):
            # (A bare value in a labelled box is shown after its label and a colon.)
            flat = " ".join(extracted.text.replace(":", " ").split())
            assert fact.source and " ".join(fact.source.replace(":", " ").split()) in flat


def test_a_scan_is_not_guessed_at(tmp_path):
    from reportlab.pdfgen.canvas import Canvas

    buffer = io.BytesIO()
    canvas = Canvas(buffer, invariant=1)
    canvas.rect(72, 72, 400, 600, fill=1)  # an image of a page, no text
    canvas.save()
    extracted = extract("A00001.pdf", buffer.getvalue())
    assert not extracted.readable and "scan" in extracted.reason
    assert not extract("x.docx", b"not a zip").readable
    assert not extract("x.exe", b"MZ").readable
    bomb = zipfile.ZipFile(buffer := io.BytesIO(), "w")
    bomb.writestr("word/document.xml", '<!DOCTYPE x [<!ENTITY a "aa">]><x>&a;</x>')
    bomb.close()
    assert not extract("x.docx", buffer.getvalue()).readable

    # A record whose only letter is a scan goes to a person, with the reason.
    case = CaseText("A1", "", "", (Letter("A1.pdf", extracted, None),))
    proposals = propose(
        [case],
        current_proposer(None),
        DecisionBook(),
        load_model_settings(),
        sorted(default_org_config().misconduct_categories),
        "2027-01-02T00:00:00+00:00",
    )
    (item,) = proposals.queue
    assert item.proposal.category == NEEDS_REVIEW and "scan" in item.proposal.reason
    assert "could not be read" in item.why


def test_letters_are_matched_by_name_or_by_the_one_id_they_name(tmp_path):
    folder = tmp_path / "letters"
    folder.mkdir()
    (folder / "A00007.txt").write_text("Charge: late to roll call.")
    (folder / "notice-1.txt").write_text("Case A00008. Charge: asleep on post.")
    (folder / "notice-2.txt").write_text("Cases A00007 and A00008 were heard together.")
    (folder / "notice-3.txt").write_text("No case number at all.")
    found = read_letters(folder, {"A00007", "A00008"})
    assert [lt.name for lt in found.by_action["A00007"]] == ["A00007.txt"]
    assert [lt.name for lt in found.by_action["A00008"]] == ["notice-1.txt"]
    assert found.ambiguous == ("notice-2.txt",) and found.unmatched == ("notice-3.txt",)


def test_the_clean_up_is_the_same_for_the_rules_and_the_model():
    abbreviations = load_keywords().abbreviations
    assert normalize("The EE was AWOL 2 hrs, supv could not reach!", abbreviations) == (
        "the employee was absent without leave 2 hours supervisor could not reach"
    )
    assert normalize("No call/no show w/o leave.", abbreviations) == "no call no show without leave"


# ---------------------------------------------------------------------------
# the keyword rules and the model
# ---------------------------------------------------------------------------
def test_the_rules_propose_with_their_words_and_send_theft_to_a_person():
    rules = KeywordRules()
    late = rules.propose("ee arrived 20 minutes late for the day shift")
    assert (late.category, late.subtype) == ("tardiness", "Late to shift")
    assert "minutes late" in late.evidence and late.proposer == RULES
    theft = rules.propose("took county fuel card for personal fuel purchases")
    assert theft.category == NEEDS_REVIEW and theft.subtype is None
    nothing = rules.propose("see attached")
    assert nothing.category == NEEDS_REVIEW and nothing.score == 0
    both = rules.propose("arrived 30 minutes late and refused a direct order from the sgt")
    assert both.secondary and both.category not in both.secondary


def test_every_rule_names_a_real_category_and_subtype():
    taxonomy = default_org_config().misconduct_categories
    phrases = load_keywords().phrases
    assert set(phrases) == set(taxonomy) | {NEEDS_REVIEW}
    for category, subtypes in phrases.items():
        if category != NEEDS_REVIEW:
            assert set(subtypes) <= set(taxonomy[category].subtypes)


def test_the_model_shows_the_words_it_decided_on_and_reads_back_the_same(comparison):
    model = comparison.trained
    proposal = model.propose("employee found asleep on duty at the annex")
    assert proposal.category == "neglect_of_duty"
    assert proposal.evidence and all(w in model.vocabulary for w in proposal.evidence)
    again = TrainedModel.from_json(model.to_json())
    for text in ("arrived late", "positive random test", "zzz qqq"):
        assert again.propose(text) == model.propose(text)
    unknown = model.propose("zzz qqq")
    assert unknown.category == NEEDS_REVIEW and unknown.score == 0


def test_the_kept_model_agrees_with_scikit_learn(synthetic):
    """The saved weights are read back without scikit-learn; they must give its answers."""
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.linear_model import LogisticRegression

    from wri_engine.classification.model import _strength, _terms
    from wri_engine.classification.text import words

    examples = synthetic_examples(synthetic[SEED])
    model = train(examples, seed=SEED, trained_on="2027-01-02")
    ordered = sorted(examples, key=lambda e: (e.category, e.text))
    abbreviations = load_keywords().abbreviations
    vectorizer = TfidfVectorizer(
        analyzer=lambda t: _terms(words(t, abbreviations)), sublinear_tf=True
    )
    fitted = LogisticRegression(
        **_strength(LogisticRegression),
        class_weight="balanced",
        max_iter=HYPERPARAMETERS["max_iter"],
        random_state=SEED,
    ).fit(vectorizer.fit_transform([e.text for e in ordered]), [e.category for e in ordered])
    held = synthetic_examples(synthetic[HELD_OUT_SEED])[:60]
    expected = fitted.predict_proba(vectorizer.transform([e.text for e in held]))
    for example, row in zip(held, expected, strict=True):
        ours = model.probabilities(example.text)
        for category, p in zip(fitted.classes_, row, strict=True):
            assert ours[category] == pytest.approx(p, abs=1e-9)


def test_the_same_records_and_seed_give_the_same_model(synthetic):
    examples = synthetic_examples(synthetic[SEED])
    first = train(examples, seed=SEED, trained_on="2027-01-02").to_json()
    shuffled = list(reversed(examples))
    assert train(shuffled, seed=SEED, trained_on="2027-01-02").to_json() == first
    learn, held = split(examples, 0.25, seed=3)
    assert (learn, held) == split(list(reversed(examples)), 0.25, seed=3)
    assert split(examples, 0.25, seed=4) != (learn, held)


def test_precision_and_recall_are_per_category():
    result = score(["a", "a", "a", "b"], ["a", "a", "b", "a"])
    by = {c.category: c for c in result.by_category}
    assert (by["a"].precision, by["a"].recall) == (2 / 3, 2 / 3)
    assert (by["b"].precision, by["b"].recall) == (0.0, 0.0)
    assert result.accuracy == 0.5 and result.macro_f1 == pytest.approx((2 / 3 + 0) / 2)


def test_a_model_trained_on_too_few_records_does_not_beat_the_rules(synthetic):
    """One small county's three years of notes are not enough; the rules go on proposing."""
    learn = synthetic_examples(synthetic[SEED])
    held = synthetic_examples(synthetic[HELD_OUT_SEED])
    small = compare(learn, held, seed=SEED, trained_on="2027-01-02")
    assert not small.model_beats_rules
    assert small.trained.meta["adopted"] is False


# ---------------------------------------------------------------------------
# the review queue
# ---------------------------------------------------------------------------
def test_a_code_the_mapping_gives_beats_the_model(tmp_path):
    state, legacy = _state(tmp_path)
    waiting = {q.case.action_id for q in state.proposals.queue}
    mapped = [a for a in state.dataset.actions if a.action_id not in legacy]
    assert mapped and not {a.action_id for a in mapped} & waiting
    # The client's own coded records, with their words, are what its model learns from.
    assert len(state.labelled) == len(mapped) and {e.source for e in state.labelled} == {
        "client_code"
    }


def test_words_alone_change_nothing(tmp_path, org, assumptions):
    """An export with every code mapped costs the same with or without its words."""
    narrated_template(tmp_path / "with", legacy_share=0)
    narrated_template(tmp_path / "without", legacy_share=0)
    rows = _rows(tmp_path / "without" / "actions.csv")
    for row in rows:
        row["narrative"] = ""
    with open(tmp_path / "without" / "actions.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    totals = []
    for name in ("with", "without"):
        state = EngineState(default_source=tmp_path / name)
        state.load()
        assert state.proposals is None
        totals.append(_total(state))
    assert totals[0] == totals[1]


def test_approving_a_code_costs_the_action_and_is_kept_in_the_engagement_folder(tmp_path):
    state, _ = _state(tmp_path)
    before = _total(state)
    item = next(q for q in state.proposals.queue if q.proposal.category == "tardiness")
    decision = Decision(
        action_id=item.case.action_id,
        text_fingerprint=item.case.fingerprint,
        proposal=item.proposal.as_dict(),
        category="tardiness",
        subtype=item.proposal.subtype,
        secondary=(),
        how=APPROVED,
        decided_by="Analyst (analyst@firm.example)",
        decided_at="2027-01-02T10:00:00+00:00",
    )
    state.decide([decision])
    action = next(a for a in state.dataset.actions if a.action_id == item.case.action_id)
    assert action.misconduct_category == "tardiness"
    assert item.case.action_id not in {q.case.action_id for q in state.proposals.queue}
    assert _total(state) > before
    file = tmp_path / "classification" / FILE_NAME
    line = json.loads(file.read_text().splitlines()[0])
    assert line["decided_by"].startswith("Analyst") and line["proposal"]["evidence"]

    # New words for the same record send it back to the queue.
    path = tmp_path / "source" / "actions.csv"
    rows = _rows(path)
    for row in rows:
        if row["action_id"] == item.case.action_id:
            row["narrative"] += " (amended)"
    with open(path, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    state.load()
    assert item.case.action_id in {q.case.action_id for q in state.proposals.queue}


def _reviewed(category: str, n: int, right: int, proposer: str = RULES) -> list[Decision]:
    return [
        Decision(
            action_id=f"R{category}{i}",
            text_fingerprint="x",
            proposal={"category": category, "proposer": proposer},
            category=category if i < right else "policy_violation",
            subtype=None,
            secondary=(),
            how=APPROVED if i < right else CORRECTED,
            decided_by="someone",
            decided_at="2027-01-02",
        )
        for i in range(n)
    ]


def test_a_category_skips_review_only_once_it_has_met_the_bar():
    settings = load_model_settings()
    table = standings(
        _reviewed("tardiness", 50, 48)
        + _reviewed("attendance_awol", 49, 49)
        + _reviewed("insubordination", 60, 56)
        + _reviewed("drug_alcohol", 80, 80)
        + _reviewed("vehicle_misuse", 60, 60, proposer="model:abc"),
        RULES,
        ["tardiness", "attendance_awol", "insubordination", "drug_alcohol", "vehicle_misuse"],
        settings,
    )
    assert table["tardiness"].auto_accept  # 96% on 50
    assert not table["attendance_awol"].auto_accept  # 49 examples
    assert not table["insubordination"].auto_accept  # 93%
    assert not table["drug_alcohol"].auto_accept  # always a person
    assert not table["vehicle_misuse"].auto_accept  # another proposer's record


def test_codes_accepted_by_the_bar_are_kept_as_such_and_never_count_towards_it(tmp_path):
    state, _ = _state(tmp_path)
    book = DecisionBook(tmp_path / "classification")
    book.add(_reviewed("tardiness", 50, 50) + _reviewed("drug_alcohol", 60, 60))
    state.dataset = None
    state.load()
    auto = [d for d in book.everything() if d.how == AUTO_ACCEPTED]
    assert auto and {d.category for d in auto} == {"tardiness"}
    assert all(d.decided_by == "auto-accept" for d in auto)
    queued = {q.proposal.category for q in state.proposals.queue}
    assert "tardiness" not in queued
    costed = {a.action_id: a for a in state.dataset.actions}
    assert all(costed[d.action_id].misconduct_category == "tardiness" for d in auto)
    reviewed = standings(book.everything(), RULES, ["tardiness"], load_model_settings())
    assert reviewed["tardiness"].reviewed == 50


def test_drug_alcohol_force_and_harassment_always_go_to_a_person(tmp_path):
    state, _ = _state(tmp_path)
    book = DecisionBook(tmp_path / "classification")
    for category in ("drug_alcohol", "use_of_force", "harassment_violence"):
        book.add(_reviewed(category, 100, 100))
    state.dataset = None
    state.load()
    assert not [d for d in book.everything() if d.how == AUTO_ACCEPTED]


def test_a_client_model_is_trained_only_on_enough_records_and_kept_with_its_results(
    tmp_path, monkeypatch
):
    state, _ = _state(tmp_path)
    with pytest.raises(ValueError, match="classifier_min_training_examples"):
        state.train_classifier(seed=1, trained_on="2027-01-02")
    assert models_in(tmp_path / "classification") == []

    raw = (
        Path(load_model_settings().path)
        .read_text()
        .replace("value: 500\n  low: 500\n  high: 500", "value: 100\n  low: 100\n  high: 100")
    )
    lowered = tmp_path / "models.yaml"
    lowered.write_text(raw)
    state._model_settings = load_model_settings(lowered)
    result = state.train_classifier(seed=1, trained_on="2027-01-02")
    (kept,) = models_in(tmp_path / "classification")
    assert kept.meta["trained_on"] == "2027-01-02"
    assert kept.meta["data_fingerprint"] == result.trained.meta["data_fingerprint"]
    assert kept.meta["engine_version"] and kept.meta["test"]["held_out_records"] > 0
    assert kept.meta["adopted"] == result.model_beats_rules
    assert "classifier_min_training_examples" in kept.meta["unreviewed_settings"]
    # Kept again, a second file: nothing is ever replaced.
    keep_model(tmp_path / "classification", result.trained)
    assert len(models_in(tmp_path / "classification")) == 2


def test_a_model_that_did_not_beat_the_rules_is_never_used(tmp_path, comparison):
    folder = tmp_path / "classification"
    beaten = TrainedModel.from_json(comparison.trained.to_json())
    beaten.meta["adopted"] = False
    keep_model(folder, beaten)
    assert current_proposer(folder).model is None
    keep_model(folder, comparison.trained)
    assert current_proposer(folder).model is not None


# ---------------------------------------------------------------------------
# through the API
# ---------------------------------------------------------------------------
@pytest.fixture
def site(tmp_path):
    site = Installation(tmp_path)
    for person in (LEAD, ANALYST, CLIENT):
        site.add_user(person)
    site.engagement = site.new_engagement("FY27", "Pine Valley County")
    site.add_member(site.engagement, LEAD, "admin")
    site.add_member(site.engagement, ANALYST, "hr_analyst")
    site.add_member(site.engagement, CLIENT, "executive")
    files = tmp_path / "export"
    site.legacy = narrated_template(files)
    site.base = f"/engagements/{site.engagement}"
    lead = site.auth(LEAD)
    posted = site.http.post(
        f"{site.base}/intake/files",
        files=[("files", (n, d, "text/csv")) for n, d in template_files(files)],
        headers=lead,
    )
    assert posted.status_code == 200, posted.text
    # A letter, addressed to the person by employee number, as letters are.
    first = next(iter(site.legacy))
    employee = next(
        r["employee_id"] for r in _rows(files / "actions.csv") if r["action_id"] == first
    )
    site.letter_action, site.letter_employee = first, employee
    letter = (
        f"TO: Employee No. {employee}\nDATE: March 3, 2026\nRE: Case {first}\n"
        f"The charge sustained is as follows. {employee} arrived 40 minutes late for the day "
        "shift.\n"
        "The penalty is a written reprimand."
    )
    sent = site.http.post(
        f"{site.base}/intake/letters",
        files=[("files", ("notice.txt", letter.encode(), "text/plain"))],
        headers=lead,
    )
    assert sent.status_code == 200, sent.text
    preview = site.http.put(f"{site.base}/intake/mapping", json={"mapping": {}}, headers=lead)
    assert preview.json()["codes_awaiting_review"] > 0
    assert site.http.post(f"{site.base}/intake/commit", headers=lead).status_code == 200
    return site


def test_the_queue_is_for_record_level_roles_only(site):
    url = f"{site.base}/classification/queue"
    assert site.http.get(url, headers=site.auth(CLIENT)).status_code == 403
    assert (
        site.http.get(f"{site.base}/classification/status", headers=site.auth(CLIENT)).status_code
        == 403
    )
    assert (
        site.http.post(
            f"{site.base}/classification/decisions",
            json={"decisions": [{"action_id": "A1", "category": "tardiness"}]},
            headers=site.auth(CLIENT),
        ).status_code
        == 403
    )
    body = site.http.get(url, headers=site.auth(ANALYST)).json()
    assert body["awaiting"] > 0 and body["items"]
    assert "classifier_auto_accept_min_precision" in body["unreviewed_settings"]


def test_a_letter_is_read_and_the_analyst_never_sees_a_real_employee_id(site):
    def item(who):
        queue = site.http.get(
            f"{site.base}/classification/queue", params={"limit": 2000}, headers=site.auth(who)
        ).json()
        return next(i for i in queue["items"] if i["action_id"] == site.letter_action)

    mine = item(ANALYST)
    (letter,) = mine["letters"]
    assert letter["facts"]["decision_date"]["value"] == "2026-03-03"
    assert letter["facts"]["penalty"]["value"] == "written_reprimand"
    assert site.letter_employee not in json.dumps(mine)
    assert "arrived 40 minutes late" in letter["facts"]["charge"]["value"]
    assert site.letter_employee in json.dumps(item(LEAD))  # admin sees real identifiers


def test_a_decision_through_the_api_is_checked_then_kept(site, tmp_path):
    url, headers = f"{site.base}/classification/decisions", site.auth(ANALYST)
    queue = site.http.get(f"{site.base}/classification/queue", headers=headers).json()
    first = queue["items"][0]
    refused = [
        {"action_id": "nope", "category": "tardiness"},
        {"action_id": first["action_id"], "category": NEEDS_REVIEW},
        {"action_id": first["action_id"], "category": "not_a_category"},
        {"action_id": first["action_id"]},
        {"action_id": first["action_id"], "custom_label": "Tardiness"},
        {"action_id": first["action_id"], "category": "tardiness", "subtype": "Excessive force"},
    ]
    for body in refused:
        response = site.http.post(url, json={"decisions": [body]}, headers=headers)
        assert response.status_code in (400, 409), body
    made = site.http.post(
        url,
        json={
            "decisions": [
                {"action_id": first["action_id"], "custom_label": "Theft of county property"}
            ]
        },
        headers=headers,
    )
    assert made.status_code == 200, made.text
    assert made.json()["corrected"] == 1
    assert made.json()["still_awaiting"] == queue["awaiting"] - 1
    file = tmp_path / "engagements" / site.engagement / "classification" / FILE_NAME
    line = json.loads(file.read_text().splitlines()[-1])
    assert line["custom"] and line["how"] == CORRECTED and ANALYST[0] in line["decided_by"]
    # The client's words stay with the client's files, never in the database.
    assert first["narrative"]
    assert first["narrative"].encode() not in (tmp_path / "wri.db").read_bytes()
    # The audit log says decisions were made, never what they said.
    audit = "\n".join(p.read_text() for p in tmp_path.rglob("audit*.jsonl"))
    assert "Theft of county property" not in audit


def test_training_is_for_the_engagement_lead_and_is_refused_below_the_minimum(site):
    url = f"{site.base}/classification/train"
    assert site.http.post(url, json={}, headers=site.auth(ANALYST)).status_code == 403
    refused = site.http.post(url, json={}, headers=site.auth(LEAD))
    assert refused.status_code == 409 and "classifier_min_training_examples" in refused.text
    status = site.http.get(f"{site.base}/classification/status", headers=site.auth(ANALYST)).json()
    assert status["proposer"]["kind"] == "keyword rules" and status["models"] == []


def test_the_classifier_never_enters_a_baseline_figure_it_was_not_approved_for(site):
    """Before any decision, the summary counts only the actions with a mapped code."""
    summary = site.http.get(f"{site.base}/costs/summary", headers=site.auth(LEAD)).json()
    validation = site.http.get(f"{site.base}/datasets/validation", headers=site.auth(LEAD)).json()
    assert validation["counts_by_rule"]["awaiting_code_review"] > 0
    assert summary["actions_costed"] == validation["actions_costed"]


def test_one_engagements_decisions_never_reach_another(site, tmp_path):
    other = site.new_engagement("FY28", "Cedar Ridge Schools")
    site.add_member(other, LEAD, "admin")
    lead = site.auth(LEAD)
    files = tmp_path / "export2"
    narrated_template(files)
    site.http.post(
        f"/engagements/{other}/intake/files",
        files=[("files", (n, d, "text/csv")) for n, d in template_files(files)],
        headers=lead,
    )
    site.http.put(f"/engagements/{other}/intake/mapping", json={"mapping": {}}, headers=lead)
    site.http.post(f"/engagements/{other}/intake/commit", headers=lead)
    queue = site.http.get(f"{site.base}/classification/queue", headers=lead).json()
    first = queue["items"][0]["action_id"]
    made = site.http.post(
        f"{site.base}/classification/decisions",
        json={"decisions": [{"action_id": first, "category": "tardiness"}]},
        headers=lead,
    )
    assert made.status_code == 200
    theirs = site.http.get(
        f"/engagements/{other}/classification/queue", params={"limit": 2000}, headers=lead
    ).json()
    assert first in {i["action_id"] for i in theirs["items"]}
