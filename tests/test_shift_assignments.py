"""Shift and assignment data, and staffing time by group (machine learning spec, step 2).

Accepted when old files load unchanged and existing cost totals do not move by a cent. The
new fields are optional, are never costed, and only place time and actions in groups.
"""

from __future__ import annotations

import csv
import hashlib
import json
import random
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from template_fixture import write_template
from wri_engine.adapters.template import TABLES, TemplateAdapter, suggest_mapping, template_zip
from wri_engine.costing.engine import run_costing
from wri_engine.detection.exposure import employee_years
from wri_engine.model_settings import load_model_settings
from wri_engine.outlook import (
    ASSIGNMENTS,
    ROSTER,
    View,
    place_actions,
    shift_views,
    staffing,
)
from wri_engine.outlook.groups import ActionPlacement
from wri_engine.schema import Assignment, CanonicalDataset, Shift

AS_OF = date(2026, 9, 17)
START, END = date(2023, 1, 1), date(2025, 12, 31)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _cost_fingerprint(adapter, data, assumptions) -> tuple[str, Decimal]:
    run = run_costing(
        data,
        as_of=AS_OF,
        org=adapter.org,
        assumptions=assumptions,
        excluded_action_ids=adapter.report.blocked_action_ids,
        sector=adapter.sector,
    )
    lines = sorted(
        (li.action_id, str(li.component), li.subcomponent, str(li.amount), li.formula)
        for ac in run.action_costs
        for li in ac.line_items
    )
    total = sum((Decimal(line[3]) for line in lines), Decimal(0))
    return hashlib.sha256(json.dumps(lines).encode()).hexdigest(), total


def _rewrite(path: Path, change) -> None:
    """Rewrite a CSV with `change(row)` applied to each row, adding any new columns."""
    with open(path, newline="") as fh:
        rows = list(csv.DictReader(fh))
    rows = [change(dict(r)) for r in rows]
    fields = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


def _write(path: Path, rows: list[dict]) -> None:
    fields = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture(scope="module")
def template_dir(loaded, org, tmp_path_factory) -> Path:
    data, _ = loaded
    return write_template(data, org, tmp_path_factory.mktemp("template"))


def _synthetic_history(data: CanonicalDataset, seed: int = 7) -> list[dict]:
    """A made-up assignment history for the sample: each person starts on one shift and
    about a third move once, to another location or shift."""
    rng = random.Random(seed)
    places = sorted({e.work_location for e in data.employees})
    shifts = ["day", "evening", "night", "rotating"]
    rows = []
    for employee in data.employees:
        first_shift = rng.choice(shifts)
        move = date(2024, rng.randint(1, 12), 1)
        if rng.random() < 0.33 and employee.hire_date < move:
            rows.append(
                {
                    "employee_id": employee.employee_id,
                    "start_date": employee.hire_date.isoformat(),
                    "end_date": date.fromordinal(move.toordinal() - 1).isoformat(),
                    "work_location": rng.choice(places),
                    "shift": first_shift,
                }
            )
            rows.append(
                {
                    "employee_id": employee.employee_id,
                    "start_date": move.isoformat(),
                    "end_date": "",
                    "work_location": employee.work_location,
                    "shift": rng.choice(shifts),
                }
            )
        else:
            rows.append(
                {
                    "employee_id": employee.employee_id,
                    "start_date": employee.hire_date.isoformat(),
                    "end_date": "",
                    "work_location": "",
                    "shift": first_shift,
                }
            )
    return rows


# ---------------------------------------------------------------------------
# old files load unchanged; not a cent moves
# ---------------------------------------------------------------------------
def test_a_file_without_the_new_fields_loads_as_before(template_dir):
    adapter = TemplateAdapter()
    data = adapter.load(template_dir)
    assert data.assignments == []
    assert all(a.incident_shift == Shift.UNKNOWN for a in data.actions)
    assert all(a.incident_location is None for a in data.actions)
    rules = set(adapter.report.counts_by_rule())
    assert not rules & {
        "untranslated_shift",
        "unusable_assignment_row",
        "orphan_assignment",
        "overlapping_assignments",
    }
    # No assignments file is not something to report: it changes no cost.
    assert not [i for i in adapter.report.issues if "assignments" in i.entity_id]


def test_shift_and_assignment_data_move_no_cost_by_a_cent(
    loaded, template_dir, tmp_path, assumptions
):
    before_adapter = TemplateAdapter()
    before = _cost_fingerprint(before_adapter, before_adapter.load(template_dir), assumptions)

    for table in TABLES.values():
        source = template_dir / table.file
        if source.exists():
            (tmp_path / table.file).write_bytes(source.read_bytes())
    rng = random.Random(3)
    _rewrite(
        tmp_path / "actions.csv",
        lambda r: {
            **r,
            "incident_shift": rng.choice(["day", "night", "evening", "rotating", "", "Graveyard"]),
            "incident_location": rng.choice(["", "Annex B"]),
        },
    )
    _write(tmp_path / "assignments.csv", _synthetic_history(loaded[0]))

    after_adapter = TemplateAdapter()
    after_data = after_adapter.load(tmp_path)
    assert after_data.assignments and any(
        a.incident_shift != Shift.UNKNOWN for a in after_data.actions
    )
    assert after_adapter.report.blocked_action_ids == before_adapter.report.blocked_action_ids
    assert _cost_fingerprint(after_adapter, after_data, assumptions) == before


# ---------------------------------------------------------------------------
# the intake template and its mapping
# ---------------------------------------------------------------------------
EMPLOYEES = [
    {
        "employee_id": eid,
        "department": "Distribution",
        "job_family": "Warehouse Associate",
        "annual_base_salary": "41600",
        "flsa_status": "non_exempt",
        "is_sworn": "N",
        "minimum_staffing_role": "N",
        "work_schedule": "weekday_8",
        "turnover_profile": "civilian_standard",
        "work_location": "Plant 1",
        "hire_date": "2020-03-02",
    }
    for eid in ("E1", "E2")
]


def _action(action_id: str, shift: str = "", location: str = "") -> dict:
    return {
        "action_id": action_id,
        "employee_id": "E1",
        "incident_date": "2025-06-01",
        "decision_date": "2025-06-10",
        "misconduct_category": "tardiness",
        "action_type": "written_reprimand",
        "Tour": shift,
        "incident_location": location,
    }


def test_client_shift_labels_translate_through_the_mapping(tmp_path, assumptions):
    _write(tmp_path / "employees.csv", EMPLOYEES)
    _write(
        tmp_path / "actions.csv",
        [
            _action("A1", "Nights"),
            _action("A2", "D"),
            _action("A3", ""),
            _action("A4", "Graveyard", "Plant 9"),
        ],
    )
    mapping = {
        "tables": {
            "actions": {
                "columns": {"incident_shift": "Tour"},
                "values": {"incident_shift": {"Nights": "night", "D": "day"}},
            }
        }
    }
    adapter = TemplateAdapter(mapping=mapping)
    data = adapter.load(tmp_path)
    shifts = {a.action_id: a.incident_shift for a in data.actions}
    assert shifts == {
        "A1": Shift.NIGHT,
        "A2": Shift.DAY,
        "A3": Shift.UNKNOWN,
        "A4": Shift.UNKNOWN,
    }
    assert {a.action_id: a.incident_location for a in data.actions}["A4"] == "Plant 9"
    # An untranslated code is reported once and never sets the action aside.
    untranslated = [i for i in adapter.report.issues if i.rule_id == "untranslated_shift"]
    assert len(untranslated) == 1 and "'Graveyard' (1)" in untranslated[0].message
    assert untranslated[0].severity == "warning" and not untranslated[0].blocks_action_ids
    assert adapter.report.blocked_action_ids == set()
    assert len(data.actions) == 4


def test_the_assignments_file_is_read_and_its_problems_reported(tmp_path):
    _write(tmp_path / "employees.csv", EMPLOYEES)
    _write(tmp_path / "actions.csv", [_action("A1")])
    _write(
        tmp_path / "assignments.csv",
        [
            {
                "employee_id": "E1",
                "start_date": "2020-03-02",
                "end_date": "2024-06-30",
                "work_location": "Plant 2",
                "shift": "night",
            },
            {"employee_id": "E1", "start_date": "2024-06-01", "shift": "day"},  # overlaps
            {"employee_id": "E2", "start_date": "2020-03-02", "shift": "Swing"},
            {"employee_id": "E9", "start_date": "2021-01-01", "shift": "day"},  # not on roster
            {"employee_id": "E2", "start_date": "not a date"},
            {"employee_id": "E2", "start_date": "2022-01-01", "end_date": "2021-01-01"},
        ],
    )
    adapter = TemplateAdapter()
    data = adapter.load(tmp_path)
    counts = adapter.report.counts_by_rule()
    assert counts["unusable_assignment_row"] == 2
    assert counts["orphan_assignment"] == 1
    assert counts["overlapping_assignments"] == 1
    assert counts["untranslated_shift"] == 1
    assert len(data.assignments) == 4
    first = data.assignments_by_employee()["E1"][0]
    assert (first.work_location, first.shift, first.end_date) == (
        "Plant 2",
        Shift.NIGHT,
        date(2024, 6, 30),
    )
    current = data.assignments_by_employee()["E1"][1]
    assert current.end_date is None and current.work_location is None
    # Assignments block nothing: no cost depends on them.
    assert adapter.report.blocked_action_ids == set()
    assert all(
        i.severity == "warning"
        for i in adapter.report.issues
        if i.entity == "assignment" or i.rule_id == "untranslated_shift"
    )


def test_the_template_offers_the_new_fields(tmp_path):
    import io
    import zipfile

    archive = zipfile.ZipFile(io.BytesIO(template_zip()))
    assert "assignments.csv" in archive.namelist()
    header = archive.read("assignments.csv").decode().strip().split(",")
    assert header == ["employee_id", "start_date", "end_date", "work_location", "shift"]
    actions = archive.read("actions.csv").decode().strip().split(",")
    assert actions[-3:] == ["incident_shift", "incident_location", "narrative"]
    assert TABLES["assignments"].field("shift").choices == (
        "day",
        "evening",
        "night",
        "rotating",
        "unknown",
    )
    assert not TABLES["assignments"].required


def test_a_client_assignment_export_is_recognised(tmp_path):
    _write(tmp_path / "employees.csv", EMPLOYEES)
    _write(tmp_path / "actions.csv", [_action("A1")])
    _write(
        tmp_path / "postings.csv",
        [
            {
                "EMP_NBR": "E1",
                "EFF_DT": "2020-03-02",
                "THRU_DT": "",
                "SITE": "Plant 1",
                "TOUR": "Nights",
            }
        ],
    )
    suggestion = suggest_mapping(tmp_path)
    table = suggestion["suggested_mapping"]["tables"]["assignments"]
    assert table["file"] == "postings.csv"
    assert table["columns"] == {
        "employee_id": "EMP_NBR",
        "start_date": "EFF_DT",
        "end_date": "THRU_DT",
        "work_location": "SITE",
        "shift": "TOUR",
    }
    assert suggestion["tables"]["assignments"]["codes_to_translate"] == {"shift": {"Nights": 1}}


# ---------------------------------------------------------------------------
# staffing time by group
# ---------------------------------------------------------------------------
def test_without_assignments_time_is_counted_as_detection_counts_it(loaded):
    data, _ = loaded
    result = staffing(data, START, END, View.JOB_LOCATION)
    assert result.basis == ROSTER and result.days_from_roster == 0
    expected = employee_years(data, START, END)
    assert set(result.groups) == set(expected)
    for key, group in result.groups.items():
        assert group.people == expected[key].people
        assert group.employee_years == pytest.approx(expected[key].employee_years, rel=1e-12)
    # and no shift is known
    by_shift = staffing(data, START, END, View.JOB_SHIFT)
    assert {key[1] for key in by_shift.groups} == {"unknown"}


def _one_person(loaded, assignments, **employee_changes) -> CanonicalDataset:
    person = (
        loaded[0]
        .employees[0]
        .model_copy(
            update={
                "employee_id": "P1",
                "work_location": "Roster Site",
                "hire_date": date(2023, 1, 1),
                "separation_date": None,
                "separation_reason": None,
                **employee_changes,
            }
        )
    )
    return CanonicalDataset(employees=[person], assignments=assignments)


def test_a_person_who_moves_is_counted_where_they_were(loaded):
    data = _one_person(
        loaded,
        [
            # starts on 2023-03-01: January and February are counted on the roster
            Assignment(
                employee_id="P1",
                start_date=date(2023, 3, 1),
                end_date=date(2023, 12, 31),
                work_location="North",
                shift=Shift.DAY,
            ),
            # overlaps the next by a month; the later one holds the shared days
            Assignment(
                employee_id="P1",
                start_date=date(2024, 1, 1),
                end_date=date(2024, 7, 31),
                work_location="South",
                shift=Shift.NIGHT,
            ),
            Assignment(employee_id="P1", start_date=date(2024, 7, 1), shift=Shift.EVENING),
        ],
    )
    result = staffing(data, date(2023, 1, 1), date(2024, 12, 31), View.JOB_LOCATION_SHIFT)
    job = data.employees[0].role_family
    days = {key: g.days for key, g in result.groups.items()}
    assert days == {
        (job, "Roster Site", "unknown"): 59,  # 2023-01-01 to 2023-02-28
        (job, "North", "day"): 306,  # 2023-03-01 to 2023-12-31
        (job, "South", "night"): 182,  # 2024-01-01 to 2024-06-30
        (job, "Roster Site", "evening"): 184,  # 2024-07-01 to 2024-12-31, no location given
    }
    assert sum(days.values()) == (date(2024, 12, 31) - date(2023, 1, 1)).days + 1
    assert result.basis == ASSIGNMENTS and result.days_from_roster == 59
    assert all(g.people == 1 for g in result.groups.values())


def test_time_outside_employment_or_the_period_is_not_counted(loaded):
    data = _one_person(
        loaded,
        [Assignment(employee_id="P1", start_date=date(2020, 1, 1), shift=Shift.NIGHT)],
        hire_date=date(2023, 6, 1),
        separation_date=date(2023, 6, 30),
    )
    result = staffing(data, date(2023, 1, 1), date(2023, 12, 31), View.JOB_SHIFT)
    assert [g.days for g in result.groups.values()] == [30]
    assert staffing(data, date(2024, 1, 1), date(2024, 12, 31), View.JOB_SHIFT).groups == {}


@pytest.mark.parametrize("view", list(View))
def test_every_day_is_counted_exactly_once_in_every_view(loaded, tmp_path, view):
    data, _ = loaded
    history = [
        Assignment(
            employee_id=r["employee_id"],
            start_date=date.fromisoformat(r["start_date"]),
            end_date=date.fromisoformat(r["end_date"]) if r["end_date"] else None,
            work_location=r["work_location"] or None,
            shift=Shift(r["shift"]),
        )
        for r in _synthetic_history(data)
    ]
    with_history = data.model_copy(update={"assignments": history})
    total = sum(g.days for g in staffing(data, START, END, View.JOB_LOCATION).groups.values())
    result = staffing(with_history, START, END, view)
    assert sum(g.days for g in result.groups.values()) == total


def test_shuffling_employee_ids_changes_no_group_figure(loaded):
    """The spec's invariant: the ids people carry decide nothing."""
    data, _ = loaded
    history = [
        Assignment(employee_id=e.employee_id, start_date=e.hire_date, shift=Shift.NIGHT)
        for e in data.employees[::3]
    ]
    data = data.model_copy(update={"assignments": history})
    ids = [e.employee_id for e in data.employees]
    shuffled = ids[:]
    random.Random(11).shuffle(shuffled)
    rename = dict(zip(ids, shuffled, strict=True))
    renamed = CanonicalDataset(
        employees=[
            e.model_copy(update={"employee_id": rename[e.employee_id]})
            for e in reversed(data.employees)
        ],
        actions=[
            a.model_copy(update={"employee_id": rename.get(a.employee_id, a.employee_id)})
            for a in data.actions
        ],
        assignments=[
            a.model_copy(update={"employee_id": rename[a.employee_id]}) for a in data.assignments
        ],
    )
    for view in View:
        assert staffing(data, START, END, view) == staffing(renamed, START, END, view)
    assert place_actions(data) == place_actions(renamed)


# ---------------------------------------------------------------------------
# which group an action belongs to
# ---------------------------------------------------------------------------
def test_an_action_is_placed_by_the_day_it_happened(loaded):
    base = _one_person(
        loaded,
        [
            Assignment(
                employee_id="P1",
                start_date=date(2023, 1, 1),
                end_date=date(2023, 12, 31),
                work_location="North",
                shift=Shift.NIGHT,
            ),
            Assignment(employee_id="P1", start_date=date(2024, 1, 1)),
        ],
    )
    action = (
        loaded[0]
        .actions[0]
        .model_copy(update={"employee_id": "P1", "incident_date": date(2023, 5, 1)})
    )

    def placed(**changes) -> ActionPlacement:
        data = base.model_copy(update={"actions": [action.model_copy(update=changes)]})
        return place_actions(data)[action.action_id]

    job = base.employees[0].role_family
    # the assignment on the day
    assert placed() == ActionPlacement(job, "North", Shift.NIGHT, "assignment", "assignment")
    # the record beats the assignment
    assert placed(incident_location="Annex", incident_shift=Shift.DAY) == ActionPlacement(
        job, "Annex", Shift.DAY, "incident", "incident"
    )
    # an assignment with no place or shift: the roster's place, and no shift
    assert placed(incident_date=date(2024, 3, 1)) == ActionPlacement(
        job, "Roster Site", Shift.UNKNOWN, "roster", "none"
    )
    # an action whose employee is not on the roster is not placed
    orphan = base.model_copy(update={"actions": [action.model_copy(update={"employee_id": "X"})]})
    assert place_actions(orphan) == {}


# ---------------------------------------------------------------------------
# when shift views may be shown
# ---------------------------------------------------------------------------
def _placements(job: str, known: int, unknown: int) -> list[ActionPlacement]:
    return [ActionPlacement(job, "L", Shift.NIGHT, "roster", "incident")] * known + [
        ActionPlacement(job, "L", Shift.UNKNOWN, "roster", "none")
    ] * unknown


def test_shift_views_follow_the_unknown_shift_setting():
    settings = load_model_settings()
    limit = settings.value("outlook_shift_unknown_max_share")
    assert limit == Decimal("0.20")
    views = shift_views(
        _placements("at_limit", 80, 20) + _placements("over", 79, 21) + _placements("none", 5, 0),
        jobs=["at_limit", "over", "none", "idle"],
        settings=settings,
    )
    assert views["at_limit"].shown  # 20% is not more than 20%
    assert not views["over"].shown and "21 of this job's 100" in views["over"].reason
    assert views["none"].shown
    assert not views["idle"].shown and views["idle"].actions == 0


def test_no_shift_data_means_no_shift_views(loaded):
    data, _ = loaded
    placements = place_actions(data).values()
    views = shift_views(placements, {e.role_family for e in data.employees}, load_model_settings())
    assert views and not any(v.shown for v in views.values())
    assert all("no shift" in v.reason for v in views.values())
