"""The generator's optional layers for the machine learning components (spec step 3).

Accepted when the same seed gives the same files, and the default output is identical to
today's. The layers add shifts and an assignment history, case notes and legacy codes,
decision letters, planted effects, and a dataset with no effects at all.
"""

from __future__ import annotations

import csv
import hashlib
import io
import zipfile
from datetime import date
from pathlib import Path

import pytest

from wri_engine.adapters.county_hr_csv import CountyHrCsvAdapter
from wri_engine.costing.engine import run_costing
from wri_engine.generator.cli import main
from wri_engine.generator.generate import generate
from wri_engine.outlook import View, place_actions, staffing
from wri_engine.schema import Shift

SEED = 20260917

#: SHA-256 of every file the default export wrote before the optional layers existed
#: (main at e29cc0d). The default export must never move from these.
DEFAULT_DIGESTS = {
    SEED: {
        "hr_admn_leave.csv": "ae588ee2f2f6ce38f7ad1996165a3b43e244d8162b17f0dec1b7b7a9a70171af",
        "hr_appl_grv.csv": "a45457049a603035880c5a310221ba1251c5627d3e3ac56c00e30315f5de9ef6",
        "hr_disc_actn.csv": "aa9f3def55e02f1614038382000b371d031d4dbc42e0d2ccf68b41723d9d76af",
        "hr_empl_master.csv": "59822cb0ce1cc3f9992310c3932b5f922ecc871946ae713b5e865167a19329b0",
        "hr_sepn.csv": "986325ccb285208e0f82a754d29e4d48612cac335050e154e18cda1b44af4855",
        "manifest.json": "d033a7e55beb9eaa1b699b0f045be823bed9b716ea7cfdad0d4e8deb0284bd77",
        "sample/hr_admn_leave.csv": (
            "5295a11df7211957c009e410e4e6b0780c39aa14d33f83b7e3a5ddc6371745f3"
        ),
        "sample/hr_appl_grv.csv": "d66c451f74a13e781b56e33c84cf2b4d72dfefbe2ddc4548a69ab616cdeb20b1",
        "sample/hr_disc_actn.csv": (
            "b35734c8c19d3525c45dd8e83de0b18f892a592d7fa8fd816ceaa4bbc5952535"
        ),
        "sample/hr_empl_master.csv": (
            "6e689573f088f0682ab668038f590031dd803c569165f3b1d45c05c8894d3c32"
        ),
        "sample/hr_sepn.csv": "fc7c8644f45eb8a39cb02d9ec10d0529e70204c9f14e364eeb5f36359ffbefff",
        "sample/manifest.json": "b4e29783795778d73cef8dcf22da55cc1589265605c1049b64311c8a96b6d25d",
    },
    7: {
        "hr_admn_leave.csv": "4694ee6633d99763a05580f98998b8ac88a72b7e52dccd99fb4cfbc27c8d8c7a",
        "hr_appl_grv.csv": "43e11ee5314a8bb45d4fa14d2a71a26ab0ccee7d0a7f41e12043145fe85b4e22",
        "hr_disc_actn.csv": "15c62178c87837bd64a6a84c7605b1adb03b35b4e2e63ed524d6417cd7ce143c",
        "hr_empl_master.csv": "86ff0a2b06ae82e2534aeac91b94c5f9f895cc1e1226bdf7edf88b990a968d62",
        "hr_sepn.csv": "f3e667d322b59e7beb0c780abf84215b51dd7d03583b8083e576ad7843b942c7",
        "manifest.json": "ebb1981e3b8e1b2822ec5b0f54f19cdcc65bf8d98baf174e54c257927fdfd227",
    },
}


def _digests(directory: Path) -> dict[str, str]:
    return {
        str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    }


def _rows(path: Path) -> list[dict]:
    with open(path, newline="") as fh:
        return list(csv.DictReader(fh))


@pytest.fixture(scope="module")
def ml_dir(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("ml")
    main(["--seed", str(SEED), "--shifts", "--narratives", "--out", str(out)])
    return out


@pytest.fixture(scope="module")
def null_dir(tmp_path_factory) -> Path:
    out = tmp_path_factory.mktemp("null")
    main(["--seed", str(SEED), "--shifts", "--no-effects", "--out", str(out)])
    return out


# ---------------------------------------------------------------------------
# the acceptance line
# ---------------------------------------------------------------------------
def test_the_default_output_is_identical_to_before(tmp_path):
    main(["--seed", str(SEED), "--out", str(tmp_path), "--sample-out", str(tmp_path / "sample")])
    assert _digests(tmp_path) == DEFAULT_DIGESTS[SEED]
    other = tmp_path / "other"
    generate(seed=7).write(other)
    assert _digests(other) == DEFAULT_DIGESTS[7]


def test_the_same_seed_gives_the_same_files_with_every_option(ml_dir, tmp_path):
    main(["--seed", str(SEED), "--shifts", "--narratives", "--out", str(tmp_path)])
    again = _digests(tmp_path)
    assert again == _digests(ml_dir)
    assert any(name.endswith(".docx") for name in again)
    assert any(name.endswith(".pdf") for name in again)
    different = tmp_path / "different"
    generate(seed=SEED + 1, shifts=True, narratives=True).write(different)
    assert _digests(different) != again


def test_a_sample_is_only_cut_from_the_default_export(tmp_path):
    with pytest.raises(SystemExit):
        main(["--shifts", "--out", str(tmp_path), "--sample-out", str(tmp_path / "s")])


# ---------------------------------------------------------------------------
# shifts and the assignment history
# ---------------------------------------------------------------------------
def test_the_assignment_history_agrees_with_the_roster(ml_dir):
    roster = {r["EMP_NBR"]: r for r in _rows(ml_dir / "hr_empl_master.csv")}
    history: dict[str, list[dict]] = {}
    for row in _rows(ml_dir / "hr_asgn_hist.csv"):
        history.setdefault(row["EMP_NBR"], []).append(row)
    assert set(history) == set(roster)
    moved = 0
    for emp_id, stints in history.items():
        assert stints[-1]["WORK_LOC"] == roster[emp_id]["WORK_LOC"]
        assert stints[0]["BEG_DT"] == roster[emp_id]["HIRE_DT"]
        assert stints[-1]["END_DT"] == roster[emp_id]["TERM_DT"]
        assert {s["SHIFT_CD"] for s in stints} <= {"D", "E", "N", "R", "U"}
        moved += len(stints) > 1
    assert 0.15 < moved / len(history) < 0.45


def test_the_county_adapter_reads_shifts_and_no_cost_moves(ml_dir, assumptions, org):
    adapter = CountyHrCsvAdapter(org=org)
    data = adapter.load(ml_dir)
    assert len(data.assignments) == len(_rows(ml_dir / "hr_asgn_hist.csv"))
    assert not {"untranslated_shift", "unusable_assignment_row", "orphan_assignment"} & set(
        adapter.report.counts_by_rule()
    )
    known = sum(a.incident_shift != Shift.UNKNOWN for a in data.actions)
    assert 0.8 < known / len(data.actions) < 0.98
    assert any(a.incident_location for a in data.actions)

    # The shift and place are never costed: blanking them changes no dollar.
    blanked = data.model_copy(
        update={
            "assignments": [],
            "actions": [
                a.model_copy(update={"incident_shift": Shift.UNKNOWN, "incident_location": None})
                for a in data.actions
            ],
        }
    )

    def total(d):
        run = run_costing(
            d,
            as_of=date(2026, 9, 17),
            org=org,
            assumptions=assumptions,
            excluded_action_ids=adapter.report.blocked_action_ids,
        )
        return sum(li.amount for ac in run.action_costs for li in ac.line_items)

    assert total(data) == total(blanked)


def test_one_job_is_left_without_shifts_so_its_shift_views_hide(ml_dir):
    from wri_engine.model_settings import load_model_settings
    from wri_engine.outlook import shift_views

    data = CountyHrCsvAdapter().load(ml_dir)
    views = shift_views(
        place_actions(data).values(),
        {e.role_family for e in data.employees},
        load_model_settings(),
    )
    assert not views["equipment_operator"].shown
    assert views["equipment_operator"].unknown_shift > 0.2 * views["equipment_operator"].actions
    assert views["deputy"].shown and views["corrections_officer"].shown


# ---------------------------------------------------------------------------
# planted effects, and none
# ---------------------------------------------------------------------------
def _attendance_rates(directory: Path) -> dict[tuple[str, ...], float]:
    """Attendance actions per 100 employee-years, by job, location and shift."""
    manifest = __import__("json").loads((directory / "manifest.json").read_text())
    start = date.fromisoformat(manifest["window_start"])
    end = date.fromisoformat(manifest["as_of_date"])
    data = CountyHrCsvAdapter().load(directory)
    groups = staffing(data, start, end, View.JOB_LOCATION_SHIFT).groups
    placed = place_actions(data)
    counts: dict[tuple[str, ...], int] = {}
    for action in data.actions:
        p = placed.get(action.action_id)
        if p and action.misconduct_category == "attendance_awol":
            key = (p.job, p.location, str(p.shift))
            counts[key] = counts.get(key, 0) + 1
    return {
        key: 100 * counts.get(key, 0) / g.employee_years
        for key, g in groups.items()
        if g.employee_years >= 50
    }


def test_the_night_shift_effect_stands_out_where_it_was_planted(ml_dir):
    rates = _attendance_rates(ml_dir)
    planted = rates[("deputy", "South District", "night")]
    other_deputies = [
        v
        for k, v in rates.items()
        if k[0] == "deputy"
        and k[1:]
        != (
            "South District",
            "night",
        )
    ]
    assert planted > 2 * max(other_deputies)


def test_the_dataset_with_no_effects_has_none(null_dir):
    manifest = __import__("json").loads((null_dir / "manifest.json").read_text())
    assert manifest["options"]["effects"] is False
    assert manifest["effects"]["planted"] == []
    assert manifest["effects"]["embedded_pattern"] is None
    assert not (null_dir / "truth" / "planted_actions.csv").exists()
    rates = _attendance_rates(null_dir)
    deputies = [v for k, v in rates.items() if k[0] == "deputy"]
    # Nothing planted: the night group at South District is ordinary among deputies.
    assert rates[("deputy", "South District", "night")] <= max(deputies)
    assert rates[("deputy", "South District", "night")] < 2 * min(v for v in deputies if v) + 1


def test_the_planted_effects_are_recorded_with_groups_to_compare(ml_dir):
    manifest = __import__("json").loads((ml_dir / "manifest.json").read_text())
    effects = manifest["effects"]
    kinds = {e["kind"]: e for e in effects["planted"]}
    assert kinds["night_shift"]["added_actions"] > 0
    rising = kinds["rising"]["added_actions_by_period"]
    assert rising[0] == 0 and rising[2] > rising[1] > 0
    assert effects["embedded_pattern"]["role_family"] == "corrections_officer"
    assert len(effects["no_effect_groups"]) >= 3
    planted = _rows(ml_dir / "truth" / "planted_actions.csv")
    assert len(planted) == kinds["night_shift"]["added_actions"] + sum(rising)
    actions = {r["ACTN_NBR"]: r for r in _rows(ml_dir / "hr_disc_actn.csv")}
    assert all(actions[r["ACTN_NBR"]]["ACTN_CD"] != "RMV" for r in planted)


def test_the_rising_group_rises(ml_dir):
    manifest = __import__("json").loads((ml_dir / "manifest.json").read_text())
    start = date.fromisoformat(manifest["window_start"])
    span = (date.fromisoformat(manifest["as_of_date"]) - start).days + 1
    data = CountyHrCsvAdapter().load(ml_dir)
    placed = place_actions(data)
    thirds = [0, 0, 0]
    for action in data.actions:
        p = placed.get(action.action_id)
        if p and (p.job, p.location) == ("maintenance_worker", "North Yard"):
            thirds[min(2, max(0, (action.incident_date - start).days * 3 // span))] += 1
    assert thirds[2] > 1.5 * thirds[0]


# ---------------------------------------------------------------------------
# case notes, legacy codes and letters
# ---------------------------------------------------------------------------
def test_every_action_has_an_untidy_note_and_an_answer(ml_dir):
    actions = _rows(ml_dir / "hr_disc_actn.csv")
    key = {r["ACTN_NBR"]: r for r in _rows(ml_dir / "truth" / "narratives.csv")}
    assert set(key) == {a["ACTN_NBR"] for a in actions}
    assert all(a["CHRG_NARR"].strip() for a in actions)
    notes = [a["CHRG_NARR"] for a in actions]
    assert sum(n == n.lower() for n in notes) > len(notes) * 0.2  # no capitals
    assert sum(not n.rstrip().endswith(".") for n in notes) > len(notes) * 0.3
    assert any(" w/ " in n or " EE " in f" {n} " or "supv" in n for n in notes)
    # Notes never carry an employee id, so the words a code rests on never name anyone.
    ids = {a["EMP_NBR"] for a in actions}
    assert not any(i in n for n in notes for i in ids)
    expected = [r["expected_category"] for r in key.values()]
    assert "needs_review" in expected
    assert all(
        r["county_category"] in {"conduct_unbecoming", "policy_violation"}
        for r in key.values()
        if r["expected_category"] == "needs_review"
    )
    assert sum(bool(r["secondary_categories"]) for r in key.values()) > len(key) * 0.08


def test_the_same_conduct_arrives_under_several_codes(ml_dir):
    key = _rows(ml_dir / "truth" / "narratives.csv")
    attendance = {r["raw_code"] for r in key if r["county_category"] == "attendance_awol"}
    assert {"AWOL", "ATT-02", "No call/no show", ""} <= attendance


def test_the_county_costs_the_same_with_notes_and_never_keeps_them(tmp_path, org, assumptions):
    plain, noted = tmp_path / "plain", tmp_path / "noted"
    generate(seed=SEED).write(plain)
    generate(seed=SEED, narratives=True).write(noted)
    totals = []
    for folder in (plain, noted):
        adapter = CountyHrCsvAdapter(org=org)
        data = adapter.load(folder)
        assert "CHRG_NARR" not in data.model_dump_json()
        run = run_costing(
            data,
            as_of=date(2026, 9, 17),
            org=org,
            assumptions=assumptions,
            excluded_action_ids=adapter.report.blocked_action_ids,
        )
        totals.append(sum(li.amount for ac in run.action_costs for li in ac.line_items))
    assert totals[0] == totals[1]
    note = _rows(noted / "hr_disc_actn.csv")[0]["CHRG_NARR"]
    assert note not in (noted / "manifest.json").read_text()


def test_decision_letters_come_in_three_layouts_and_two_formats(ml_dir):
    key = _rows(ml_dir / "truth" / "letters.csv")
    assert len(key) == 60
    assert {(r["layout"], r["format"]) for r in key} == {
        (layout, fmt) for layout in ("memo", "form", "letter") for fmt in ("docx", "pdf")
    }
    assert all(r["action_type"] != "documented_counseling" for r in key)
    for row in key:
        content = (ml_dir / row["file"]).read_bytes()
        if row["format"] == "pdf":
            assert content.startswith(b"%PDF")
            continue
        document = zipfile.ZipFile(io.BytesIO(content)).read("word/document.xml").decode()
        decided = date.fromisoformat(row["decision_date"])
        written = {
            "memo": f"{decided.strftime('%B')} {decided.day}, {decided.year}",
            "form": decided.strftime("%m/%d/%Y"),
            "letter": f"day of {decided.strftime('%B')}, {decided.year}",
        }[row["layout"]]
        assert written in document
        assert row["ACTN_NBR"] in document
        if row["layout"] == "form":
            assert "<w:tbl>" in document
