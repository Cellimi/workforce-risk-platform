"""How much staffing time each group had, and which group each action belongs to.

A **group** is a job at a work location, a job on a shift, or a job at a location on a shift.
Never a person: nothing here keeps a figure for an employee once it has been added into its
group, and which id a person carries changes no group's figure.

**Staffing time** is counted in employee-years: each person counts for the days they were
employed in the period, divided by 365.25. It is kept as whole days until the end, so the
result does not depend on the order the records arrive in.

**Where someone's time is counted.** With an assignment history (`assignments.csv`), each
day is counted at the location and on the shift the person was assigned to that day. A day
no assignment covers is counted where the roster puts them, with the shift unknown. Without
an assignment history, all of a person's time is counted where the roster puts them today,
as Phase 2 detection does, and no shift is known. Which of the two was used is returned as
the `basis`, so a page can say so.

**Which group an action belongs to** is decided by the day of the incident: where the
record says it happened, else where the person was assigned that day, else the roster. Its
shift is the one the record gives, else the assigned shift that day, else unknown. A shift
is never guessed from a work schedule.

**Shift views need shift data.** A job's shift views are hidden when there is no shift data
at all, or when more of its actions have an unknown shift than
`outlook_shift_unknown_max_share` in `config/models.yaml` allows.

The job is the one on the roster. A person who changed jobs during the period is counted in
their current job throughout; the assignment history records places and shifts, not jobs.

Nothing here is costed, and nothing here changes a cost.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum

from wri_engine.detection.exposure import DAYS_PER_YEAR
from wri_engine.model_settings import SHIFT_UNKNOWN_MAX_SHARE, ModelSettings
from wri_engine.schema import Assignment, CanonicalDataset, DisciplineAction, Employee, Shift

#: Where the staffing time came from.
ASSIGNMENTS = "assignments"
ROSTER = "roster"


class View(StrEnum):
    """The groupings the outlook offers. Each is within one job."""

    JOB_LOCATION = "job_location"
    JOB_SHIFT = "job_shift"
    JOB_LOCATION_SHIFT = "job_location_shift"

    @property
    def uses_shift(self) -> bool:
        return self != View.JOB_LOCATION


@dataclass(frozen=True)
class GroupExposure:
    """A group's staffing time over the period."""

    days: int
    people: int

    @property
    def employee_years(self) -> float:
        return self.days / DAYS_PER_YEAR


@dataclass(frozen=True)
class Staffing:
    """Staffing time by group, and what it rests on."""

    view: View
    #: `assignments` or `roster`.
    basis: str
    groups: dict[tuple[str, ...], GroupExposure]
    #: With an assignment history: the days no assignment covered, counted on the roster.
    days_from_roster: int


@dataclass(frozen=True)
class ActionPlacement:
    """Which group one action belongs to, and where each part of that came from."""

    job: str
    location: str
    shift: Shift
    #: `incident`, `assignment` or `roster`.
    location_from: str
    #: `incident`, `assignment`, or `none` when the shift is unknown.
    shift_from: str


@dataclass(frozen=True)
class ShiftViews:
    """Whether a job's shift views may be shown, and why not."""

    job: str
    shown: bool
    actions: int
    unknown_shift: int
    reason: str


def group_key(view: View, job: str, location: str, shift: Shift) -> tuple[str, ...]:
    if view == View.JOB_LOCATION:
        return (job, location)
    if view == View.JOB_SHIFT:
        return (job, str(shift))
    return (job, location, str(shift))


# ---------------------------------------------------------------------------
# assignments, made one-per-day
# ---------------------------------------------------------------------------
def _effective(stints: list[Assignment]) -> list[tuple[date, date | None, Assignment]]:
    """Each assignment's days, earliest first, with no day counted twice: where two
    overlap, the one that started later holds the shared days."""
    ordered = sorted(stints, key=lambda a: a.start_date)
    out = []
    for index, stint in enumerate(ordered):
        last = stint.end_date
        if index + 1 < len(ordered):
            cut = ordered[index + 1].start_date - timedelta(days=1)
            last = cut if last is None else min(last, cut)
        if last is None or last >= stint.start_date:
            out.append((stint.start_date, last, stint))
    return out


def _on(stints: list[tuple[date, date | None, Assignment]], day: date) -> Assignment | None:
    for first, last, stint in stints:
        if first <= day and (last is None or day <= last):
            return stint
    return None


def _placements(
    employee: Employee,
    stints: list[tuple[date, date | None, Assignment]],
    start: date,
    end: date,
) -> tuple[list[tuple[str, Shift, int]], int]:
    """(location, shift, days) for one person's time in the period, and how many of those
    days no assignment covered."""
    first = max(employee.hire_date, start)
    last = min(employee.separation_date or end, end)
    if last < first:
        return [], 0
    roster = employee.work_location
    out: list[tuple[str, Shift, int]] = []
    from_roster = 0
    cursor = first
    for a_first, a_last, stint in stints:
        lo = max(a_first, cursor)
        hi = min(a_last or last, last)
        if hi < lo:
            continue
        if lo > cursor:
            gap = (lo - cursor).days
            out.append((roster, Shift.UNKNOWN, gap))
            from_roster += gap
        out.append((stint.work_location or roster, stint.shift, (hi - lo).days + 1))
        cursor = hi + timedelta(days=1)
    if cursor <= last:
        gap = (last - cursor).days + 1
        out.append((roster, Shift.UNKNOWN, gap))
        from_roster += gap
    return out, from_roster


# ---------------------------------------------------------------------------
# staffing time by group
# ---------------------------------------------------------------------------
def staffing(data: CanonicalDataset, start: date, end: date, view: View) -> Staffing:
    """Employee-years by group between two dates, both counted."""
    history = data.assignments_by_employee()
    basis = ASSIGNMENTS if data.assignments else ROSTER
    days: dict[tuple[str, ...], int] = {}
    people: dict[tuple[str, ...], set[str]] = {}
    from_roster = 0
    for employee in data.employees:
        stints = _effective(history.get(employee.employee_id, []))
        placed, missing = _placements(employee, stints, start, end)
        if basis == ASSIGNMENTS:
            from_roster += missing
        for location, shift, n in placed:
            key = group_key(view, employee.role_family, location, shift)
            days[key] = days.get(key, 0) + n
            people.setdefault(key, set()).add(employee.employee_id)
    groups = {key: GroupExposure(days[key], len(people[key])) for key in sorted(days)}
    return Staffing(view, basis, groups, from_roster)


# ---------------------------------------------------------------------------
# actions by group
# ---------------------------------------------------------------------------
def place_actions(data: CanonicalDataset) -> dict[str, ActionPlacement]:
    """The group of every action whose employee is on the roster, by action id."""
    employees = data.employees_by_id()
    history = {k: _effective(v) for k, v in data.assignments_by_employee().items()}
    out: dict[str, ActionPlacement] = {}
    for action in data.actions:
        employee = employees.get(action.employee_id)
        if employee is None:
            continue  # an orphan action is reported at load and cannot be placed
        out[action.action_id] = _place(action, employee, history.get(employee.employee_id, []))
    return out


def _place(
    action: DisciplineAction,
    employee: Employee,
    stints: list[tuple[date, date | None, Assignment]],
) -> ActionPlacement:
    stint = _on(stints, action.incident_date)
    if action.incident_location:
        location, location_from = action.incident_location, "incident"
    elif stint is not None and stint.work_location:
        location, location_from = stint.work_location, "assignment"
    else:
        location, location_from = employee.work_location, "roster"
    if action.incident_shift != Shift.UNKNOWN:
        shift, shift_from = action.incident_shift, "incident"
    elif stint is not None and stint.shift != Shift.UNKNOWN:
        shift, shift_from = stint.shift, "assignment"
    else:
        shift, shift_from = Shift.UNKNOWN, "none"
    return ActionPlacement(employee.role_family, location, shift, location_from, shift_from)


# ---------------------------------------------------------------------------
# when shift views may be shown
# ---------------------------------------------------------------------------
def shift_views(
    placements: Iterable[ActionPlacement],
    jobs: Iterable[str],
    settings: ModelSettings,
) -> dict[str, ShiftViews]:
    """For each job: may its shift views be shown?

    `placements` are the actions in the period the outlook looks at. Hidden when no action
    anywhere has a known shift, when the job has no actions to check, or when more of the
    job's actions have an unknown shift than the setting allows.
    """
    placements = list(placements)
    limit = settings.value(SHIFT_UNKNOWN_MAX_SHARE)
    any_shift = any(p.shift != Shift.UNKNOWN for p in placements)
    out: dict[str, ShiftViews] = {}
    for job in sorted(set(jobs) | {p.job for p in placements}):
        mine = [p for p in placements if p.job == job]
        unknown = sum(1 for p in mine if p.shift == Shift.UNKNOWN)
        if not any_shift:
            shown, reason = False, "The records give no shift, so there are no shift views."
        elif not mine:
            shown, reason = False, "This job has no actions in the period to check shifts on."
        elif unknown > limit * len(mine):
            shown, reason = (
                False,
                f"{unknown} of this job's {len(mine)} actions have no known shift, more than "
                f"the {limit:.0%} allowed ({SHIFT_UNKNOWN_MAX_SHARE}), so its shift views are "
                "hidden.",
            )
        else:
            shown, reason = (
                True,
                (
                    f"{unknown} of this job's {len(mine)} actions have no known shift, within the "
                    f"{limit:.0%} allowed ({SHIFT_UNKNOWN_MAX_SHARE})."
                ),
            )
        out[job] = ShiftViews(job, shown, len(mine), unknown, reason)
    return out
