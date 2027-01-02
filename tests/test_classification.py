"""The classifier (the owner's machine learning spec, step 4, as he changed it 2027-01-02).

Accepted when the trained model beats the keyword rules on the held-out set. Every record
whose export gives no standard code is coded from its words and costed at once, with no
person in the loop; text that fits none of the twelve is costed as Unclassified. Also: the
words are read from CSV columns, Word files and text PDFs, and a scan is reported; a code
the client's mapping gives beats the model; a person may correct a code, and the correction
is kept in the engagement's folder, never the database; the words are shown to record-level
roles only.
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
    UNCLASSIFIED,
    UNCLASSIFIED_LABEL,
    CaseText,
    Letter,
    assigned,
    current_proposer,
    keep_model,
    models_in,
    read_letters,
)
from wri_engine.classification.letter_facts import read_letter
from wri_engine.classification.model import HYPERPARAMETERS, TrainedModel, train
from wri_engine.classification.review import (
    APPROVED,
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
    assert model[NEEDS_REVIEW].recall == 1.0  # theft and ethics are never forced into one


def test_every_record_without_a_standard_code_is_coded_from_its_words_and_costed(tmp_path):
    """The owner's decision of 2027-01-02: no code waits for a person."""
    state, legacy = _state(tmp_path)
    coded = {c.case.action_id: c for c in state.coded}
    assert coded and set(coded) <= set(legacy)
    actions = {a.action_id: a for a in state.dataset.actions}
    assert set(coded) <= set(actions)
    # Nothing blocks one for its code. (The generator plants other faults, such as an
    # action naming an employee who is not on file, and those block as they always did.)
    about_code = {
        a
        for i in state.report.issues
        if i.field == "misconduct_category" and i.blocks_action_ids
        for a in i.blocks_action_ids
    }
    assert not set(coded) & about_code
    costed = state.run().by_action()
    assert len(set(coded) & set(costed)) > 150
    for action_id, item in coded.items():
        assert actions[action_id].misconduct_category == item.category
        assert actions[action_id].misconduct_coded_by == "classifier"
        if action_id in costed:
            assert costed[action_id].dimensions["misconduct_coded_by"] == "classifier"
    report = state.report.as_dict()
    assert report["counts_by_rule"]["coded_by_classifier"] == 1
    assert "awaiting_code_review" not in report["counts_by_rule"]
    # No person was asked, and nothing was written on anyone's behalf.
    assert DecisionBook(tmp_path / "classification").everything() == []
    # The keyword rules, with no model yet, get most of them right on synthetic notes.
    truth = {a: (UNCLASSIFIED if c == NEEDS_REVIEW else c) for a, c in legacy.items()}
    right = sum(item.category == truth[a] for a, item in coded.items())
    assert right / len(coded) > 0.7
    # Actions whose code the export gave say nothing about the classifier.
    mapped = [a for a in actions.values() if a.action_id not in coded]
    assert all(a.misconduct_coded_by is None for a in mapped)
    assert all(
        "misconduct_coded_by" not in costed[a.action_id].dimensions
        for a in mapped
        if a.action_id in costed
    )


def test_text_that_fits_no_category_is_costed_as_unclassified(tmp_path):
    state, _ = _state(tmp_path)
    unclassified = [c for c in state.coded if c.category == UNCLASSIFIED]
    assert unclassified
    assert state.org.misconduct_categories[UNCLASSIFIED].label == UNCLASSIFIED_LABEL
    report = state.report.as_dict()
    assert report["counts_by_rule"]["unclassified_by_classifier"] == 1
    # Kept out of the "custom category" warning, which asks for a mapping that cannot exist.
    assert UNCLASSIFIED not in {
        i["entity_id"] for i in report["issues"] if i["rule_id"] == "custom_misconduct_category"
    }
    run = state.run()
    costed = [ac for ac in run.action_costs if ac.dimensions["misconduct_category"] == UNCLASSIFIED]
    assert len(costed) == len(unclassified)
    assert all(ac.dimensions["misconduct_category_label"] == "Unclassified" for ac in costed)
    assert sum(ac.net for ac in costed) > 0


def test_use_of_force_is_never_given_to_someone_who_is_not_sworn(tmp_path, comparison):
    text = "Deputy used excessive force on an inmate during the cell extraction."
    rules = KeywordRules()
    assert rules.propose(text).category == "use_of_force"
    assert rules.propose(text, frozenset({"use_of_force"})).category != "use_of_force"
    model = comparison.trained
    assert model.propose(text, rules).category == "use_of_force"
    assert model.propose(text, rules, frozenset({"use_of_force"})).category != "use_of_force"
    # And in a load: no action the classifier coded is refused by the sworn-only check.
    state, _ = _state(tmp_path)
    refused = {
        i["entity_id"]
        for i in state.report.as_dict()["issues"]
        if i["rule_id"] == "sworn_only_category_misapplied"
    }
    assert not refused & {c.case.action_id for c in state.coded}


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

    # A record whose only letter is a scan is costed as Unclassified, and says why.
    case = CaseText("A1", "", "", (Letter("A1.pdf", extracted, None),))
    proposal = current_proposer(None).propose(case)
    assert assigned(proposal) == UNCLASSIFIED and "scan" in proposal.reason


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
# where a code comes from, and a person's check
# ---------------------------------------------------------------------------
def test_a_code_the_mapping_gives_beats_the_model(tmp_path):
    state, legacy = _state(tmp_path)
    coded = {c.case.action_id for c in state.coded}
    mapped = [a for a in state.dataset.actions if a.action_id not in legacy]
    assert mapped and not {a.action_id for a in mapped} & coded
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
        assert state.coded == []
        totals.append(_total(state))
    assert totals[0] == totals[1]


def test_a_person_may_correct_a_code_and_the_correction_is_kept(tmp_path):
    state, _ = _state(tmp_path)
    before = _total(state)
    item = next(c for c in state.coded if c.category == "tardiness")
    decision = Decision(
        action_id=item.case.action_id,
        text_fingerprint=item.case.fingerprint,
        proposal=item.proposal.as_dict(),
        category="attendance_awol",
        subtype=None,
        secondary=(),
        how=CORRECTED,
        decided_by="Analyst (analyst@firm.example)",
        decided_at="2027-01-02T10:00:00+00:00",
    )
    state.decide([decision])
    action = next(a for a in state.dataset.actions if a.action_id == item.case.action_id)
    assert action.misconduct_category == "attendance_awol"
    assert action.misconduct_coded_by == "person"
    assert item.case.action_id not in {c.case.action_id for c in state.coded}
    # The action was costed before and after: a correction moves it, it adds nothing.
    assert _total(state) == before
    # The correction teaches this client's model; the classifier's own codes never do.
    assert [e.source for e in state.labelled if e.text == item.case.text] == ["review"]
    assert "classifier" not in {e.source for e in state.labelled}
    file = tmp_path / "classification" / FILE_NAME
    line = json.loads(file.read_text().splitlines()[0])
    assert line["decided_by"].startswith("Analyst") and line["proposal"]["evidence"]

    # New words for the same record: the classifier codes it again.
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
    assert item.case.action_id in {c.case.action_id for c in state.coded}


def _checked(category: str, n: int, kept: int, proposer: str = RULES) -> list[Decision]:
    return [
        Decision(
            action_id=f"R{category}{i}",
            text_fingerprint="x",
            proposal={"category": category, "proposer": proposer},
            category=category if i < kept else "policy_violation",
            subtype=None,
            secondary=(),
            how=APPROVED if i < kept else CORRECTED,
            decided_by="someone",
            decided_at="2027-01-02",
        )
        for i in range(n)
    ]


def test_how_the_codes_held_up_is_counted_per_category_and_gates_nothing(tmp_path):
    table = {
        s.category: s
        for s in standings(
            _checked("tardiness", 10, 9)
            + _checked("drug_alcohol", 4, 2)
            + _checked("vehicle_misuse", 6, 6, proposer="model:abc"),
            RULES,
            ["tardiness", "drug_alcohol", "vehicle_misuse", "insubordination"],
        )
    }
    assert table["tardiness"].precision == 0.9
    assert table["drug_alcohol"].precision == 0.5
    assert "vehicle_misuse" not in table  # another proposer's record
    assert "insubordination" not in table  # nobody checked one
    # A poor record changes nothing: every code is still costed.
    state, _ = _state(tmp_path)
    coded = {c.case.action_id for c in state.coded}
    DecisionBook(tmp_path / "classification").add(_checked("drug_alcohol", 50, 0))
    state.dataset = None
    state.load()
    assert {c.case.action_id for c in state.coded} == coded
    assert coded <= {a.action_id for a in state.dataset.actions}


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
    # Whichever codes the records now, every one is costed.
    assert {c.case.action_id for c in state.coded} <= {a.action_id for a in state.dataset.actions}
    assert state.proposer.model is (kept if result.model_beats_rules else None) or (
        result.model_beats_rules and state.proposer.id == kept.proposer_id
    )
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
    assert preview.json()["codes_by_classifier"] > 0
    assert site.http.post(f"{site.base}/intake/commit", headers=lead).status_code == 200
    return site


def test_the_codes_and_their_words_are_for_record_level_roles_only(site):
    url = f"{site.base}/classification/codes"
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
    assert body["coded"] > 0 and body["items"] and body["unclassified"] > 0
    scores = [i["proposal"]["score"] for i in body["items"]]
    assert scores == sorted(scores)  # the least certain first
    assert "classifier_holdout_share" in body["unreviewed_settings"]
    assert UNCLASSIFIED in {c["id"] for c in body["categories"]}


def test_a_letter_is_read_and_the_analyst_never_sees_a_real_employee_id(site):
    def item(who):
        listed = site.http.get(
            f"{site.base}/classification/codes", params={"limit": 2000}, headers=site.auth(who)
        ).json()
        return next(i for i in listed["items"] if i["action_id"] == site.letter_action)

    mine = item(ANALYST)
    (letter,) = mine["letters"]
    assert letter["facts"]["decision_date"]["value"] == "2026-03-03"
    assert letter["facts"]["penalty"]["value"] == "written_reprimand"
    assert site.letter_employee not in json.dumps(mine)
    assert "arrived 40 minutes late" in letter["facts"]["charge"]["value"]
    assert site.letter_employee in json.dumps(item(LEAD))  # admin sees real identifiers


def test_a_decision_through_the_api_is_checked_then_kept(site, tmp_path):
    url, headers = f"{site.base}/classification/decisions", site.auth(ANALYST)
    listed = site.http.get(f"{site.base}/classification/codes", headers=headers).json()
    first = listed["items"][0]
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
    assert made.json()["still_unchecked"] == listed["coded"] - 1
    file = tmp_path / "engagements" / site.engagement / "classification" / FILE_NAME
    line = json.loads(file.read_text().splitlines()[-1])
    assert line["custom"] and line["how"] == CORRECTED and ANALYST[0] in line["decided_by"]
    second = listed["items"][1]
    confirmed = site.http.post(
        url,
        json={"decisions": [{"action_id": second["action_id"], "category": second["category"]}]},
        headers=headers,
    )
    assert confirmed.status_code == 200 and confirmed.json()["approved"] == 1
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


def test_every_action_is_in_the_figures_whether_or_not_anyone_checked_its_code(site):
    summary = site.http.get(f"{site.base}/costs/summary", headers=site.auth(LEAD)).json()
    validation = site.http.get(f"{site.base}/datasets/validation", headers=site.auth(LEAD)).json()
    assert validation["counts_by_rule"]["coded_by_classifier"] == 1
    assert "awaiting_code_review" not in validation["counts_by_rule"]
    assert summary["actions_costed"] == validation["actions_costed"]
    listed = site.http.get(
        f"{site.base}/costs/actions", params={"limit": 2000}, headers=site.auth(LEAD)
    ).json()
    by = {a["action_id"]: a.get("misconduct_coded_by") for a in listed["actions"]}
    assert by[site.letter_action] == "classifier"
    assert sum(v == "classifier" for v in by.values()) > 150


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
    listed = site.http.get(f"{site.base}/classification/codes", headers=lead).json()
    first = listed["items"][0]["action_id"]
    made = site.http.post(
        f"{site.base}/classification/decisions",
        json={"decisions": [{"action_id": first, "category": "tardiness"}]},
        headers=lead,
    )
    assert made.status_code == 200
    theirs = site.http.get(
        f"/engagements/{other}/classification/codes", params={"limit": 2000}, headers=lead
    ).json()
    assert first in {i["action_id"] for i in theirs["items"]}
