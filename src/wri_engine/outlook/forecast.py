"""The group outlook: how many discipline actions a group may see, and what they would cost.

**What it predicts.** For a job at a location, a job on a shift, or a job at a location on a
shift, and for every type of misconduct together or one type: the number of discipline
actions expected over the next `outlook_horizon_months`, with a range
(`outlook_range_level`), and what they would cost at the job's average cost per action in
the cost baseline. Never for a person: every figure here is a group's, and which id a
person carries changes nothing.

**Predicted discipline, not predicted misconduct.** The records show who was written up. A
strict supervisor and a real conduct problem look the same in them.

**How.** The pooled count model in `pooled.py`. Each group starts at the rate of the level
above it and moves toward its own record as its staffing time builds up:

* a job at a location, or a job on a shift, starts at the job's rate;
* a job at a location on a shift starts at that job-at-location's pooled rate;
* one type of misconduct follows the same chain within that type.

`K`, the amount of staffing time it takes for a group's own record to count as much as the
level above, is learned from the client's own records, once for each view and type.

**The time it looks at.** The records run from the first incident on file to the as-of date.
An action counts when its incident falls in the period and the client had decided it by the
end of the period: as of any date, that is all anyone knew. The time to come is staffed as
the last 12 months were.

**The backtest comes first.** Before a view is shown for a client, the last
`outlook_backtest_holdout_months` of the client's records are hidden, predicted from what
came before, and compared with what happened. A view is shown only if the records cover at
least `outlook_backtest_min_years`, the pooled model's error is lower than the job average's
alone, and the range held the real count for between `outlook_range_coverage_min` and
`outlook_range_coverage_max` of the groups. Otherwise it is not shown, and the reason is
given: there is not enough evidence to predict. Error is measured as the mean Poisson
deviance per group, the usual measure for counts.

**What an outlook is not.** It is an estimate about the future. It is labelled as one, it
always shows its range, and it never enters the cost baseline (CLAUDE.md rule 9 and the
models' rule 3): nothing here changes a cost, and the cost baseline is read, never written.
It says how much and where, never why (the models' rule 5).
"""

from __future__ import annotations

import calendar
import hashlib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from importlib.metadata import PackageNotFoundError, version

from wri_engine.model_settings import (
    BACKTEST_HOLDOUT_MONTHS,
    BACKTEST_MIN_YEARS,
    COVERAGE_MAX,
    COVERAGE_MIN,
    HORIZON_MONTHS,
    RANGE_LEVEL,
    SHIFT_UNKNOWN_MAX_SHARE,
    ModelSettings,
)
from wri_engine.outlook.groups import (
    ActionPlacement,
    View,
    group_key,
    place_actions,
    shift_views,
    staffing,
)
from wri_engine.outlook.pooled import Cell, estimate, fit_k, poisson_deviance
from wri_engine.schema import CanonicalDataset, Shift

#: Every type of misconduct together.
ALL_TYPES = None
DAYS_PER_MONTH = 365.25 / 12
#: A group's share of the prediction from its own record, below which it is "mostly the
#: level above" and above which "mostly its own". Wording only: no figure depends on it.
MOSTLY = 1 / 3

ESTIMATE_LABEL = (
    "Estimate. A prediction of discipline, not of misconduct: the records show who was "
    "written up, and a strict supervisor and a real conduct problem look the same in them. "
    "It is not part of the cost baseline and is never added to it."
)

#: The settings an outlook reads, said beside every result.
SETTINGS_USED = (
    HORIZON_MONTHS,
    RANGE_LEVEL,
    BACKTEST_MIN_YEARS,
    BACKTEST_HOLDOUT_MONTHS,
    COVERAGE_MIN,
    COVERAGE_MAX,
    SHIFT_UNKNOWN_MAX_SHARE,
)


def months_before(day: date, months: int) -> date:
    """The same day of the month, `months` earlier (the last day, where that month is
    shorter)."""
    index = day.year * 12 + day.month - 1 - months
    year, month = divmod(index, 12)
    month += 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


# ---------------------------------------------------------------------------
# what happened, by group
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _Known:
    """The actions as of one date, placed in their groups."""

    placements: dict[str, ActionPlacement]
    #: action id -> (incident date, decision date, category)
    when: dict[str, tuple[date, date, str]]

    def between(self, start: date, end: date, known_by: date) -> list[tuple[str, ActionPlacement]]:
        return [
            (action_id, p)
            for action_id, p in self.placements.items()
            if start <= self.when[action_id][0] <= end and self.when[action_id][1] <= known_by
        ]

    def category(self, action_id: str) -> str:
        return self.when[action_id][2]


def _known(data: CanonicalDataset, exclude: Iterable[str]) -> _Known:
    left_out = set(exclude)
    placements = {k: v for k, v in place_actions(data).items() if k not in left_out}
    when = {
        a.action_id: (a.incident_date, a.decision_date, a.misconduct_category)
        for a in data.actions
        if a.action_id in placements
    }
    return _Known(placements, when)


def _counts(
    rows: list[tuple[str, ActionPlacement]], known: _Known, view: View, category: str | None
) -> dict[tuple[str, ...], int]:
    out: dict[tuple[str, ...], int] = {}
    for action_id, p in rows:
        if category is not None and known.category(action_id) != category:
            continue
        key = group_key(view, p.job, p.location, p.shift)
        out[key] = out.get(key, 0) + 1
    return out


def _years(data: CanonicalDataset, start: date, end: date, view: View):
    found = staffing(data, start, end, view)
    return found.basis, {k: g.employee_years for k, g in found.groups.items()}


# ---------------------------------------------------------------------------
# the pooled fit for one view and type
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _GroupFit:
    key: tuple[str, ...]
    actions: int
    years: float
    prior_rate: float
    #: The job's actions and years, for "the same job elsewhere".
    job_actions: int
    job_years: float


@dataclass(frozen=True)
class _Fit:
    view: View
    category: str | None
    k: float
    groups: dict[tuple[str, ...], _GroupFit]
    #: For a three-part view: the K of the job-at-location level it starts from.
    parent_k: float | None
    basis: str
    hidden_shift_jobs: dict[str, str]


def _fit(
    data: CanonicalDataset,
    known: _Known,
    start: date,
    end: date,
    view: View,
    category: str | None,
    settings: ModelSettings,
) -> _Fit:
    rows = known.between(start, end, end)
    basis, years_jl = _years(data, start, end, View.JOB_LOCATION)
    counts_jl = _counts(rows, known, View.JOB_LOCATION, category)
    job_years: dict[str, float] = {}
    for (job, _), y in years_jl.items():
        job_years[job] = job_years.get(job, 0.0) + y
    job_actions: dict[str, int] = {}
    for (job, _), n in counts_jl.items():
        job_actions[job] = job_actions.get(job, 0) + n
    job_rate = {j: job_actions.get(j, 0) / y for j, y in job_years.items() if y > 0}

    hidden: dict[str, str] = {}
    if view.uses_shift:
        checked = shift_views((p for _, p in rows), job_years, settings)
        hidden = {job: v.reason for job, v in checked.items() if not v.shown}

    def level(view_: View, counts, years, prior_of) -> tuple[float, dict]:
        cells, fits = [], {}
        for key, y in years.items():
            job = key[0]
            if y <= 0 or job not in job_rate:
                continue
            if view_.uses_shift and (key[-1] == str(Shift.UNKNOWN) or job in hidden):
                continue
            prior = prior_of(key)
            n = counts.get(key, 0)
            cells.append(Cell(n, y, prior))
            fits[key] = _GroupFit(key, n, y, prior, job_actions.get(job, 0), job_years[job])
        return fit_k(cells), fits

    if view == View.JOB_LOCATION_SHIFT:
        k_parent, parents = level(
            View.JOB_LOCATION, counts_jl, years_jl, lambda key: job_rate[key[0]]
        )
        parent_rate = {
            key: estimate(g.actions, g.years, g.prior_rate, k_parent, 0.0, 0.5).rate
            for key, g in parents.items()
        }
        _, years_v = _years(data, start, end, view)
        counts_v = _counts(rows, known, view, category)
        years_v = {k: y for k, y in years_v.items() if (k[0], k[1]) in parent_rate}
        k, groups = level(view, counts_v, years_v, lambda key: parent_rate[(key[0], key[1])])
        return _Fit(view, category, k, groups, k_parent, basis, hidden)

    if view == View.JOB_LOCATION:
        years_v, counts_v = years_jl, counts_jl
    else:
        _, years_v = _years(data, start, end, view)
        counts_v = _counts(rows, known, view, category)
    k, groups = level(view, counts_v, years_v, lambda key: job_rate[key[0]])
    return _Fit(view, category, k, groups, None, basis, hidden)


# ---------------------------------------------------------------------------
# the backtest
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Backtest:
    """The last months hidden, predicted from what came before, and compared."""

    view: View
    category: str | None
    records_start: date
    cutoff: date
    end: date
    months_of_records: int
    groups: int
    #: Mean Poisson deviance per group: lower is better.
    error_pooled: float | None
    error_job_average: float | None
    error_own_rate: float | None
    #: The share of groups whose real count fell inside the range.
    coverage: float | None
    passed: bool
    reasons: tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "view": str(self.view),
            "category": self.category,
            "records_start": self.records_start.isoformat(),
            "hidden_from": (self.cutoff + timedelta(days=1)).isoformat(),
            "hidden_to": self.end.isoformat(),
            "months_of_records": self.months_of_records,
            "groups": self.groups,
            "error_pooled": _round(self.error_pooled),
            "error_job_average": _round(self.error_job_average),
            "error_own_rate": _round(self.error_own_rate),
            "range_coverage": _round(self.coverage),
            "passed": self.passed,
            "reasons": list(self.reasons),
        }


def _round(value: float | None, places: int = 4) -> float | None:
    return None if value is None else round(value, places)


def _records_start(known: _Known, end: date) -> date | None:
    dates = [w[0] for w in known.when.values() if w[0] <= end and w[1] <= end]
    return min(dates) if dates else None


def backtest(
    data: CanonicalDataset,
    settings: ModelSettings,
    as_of: date,
    view: View,
    category: str | None = ALL_TYPES,
    exclude: Iterable[str] = (),
    known: _Known | None = None,
) -> Backtest:
    """Hide the last months, predict them from what came before, and compare."""
    known = known or _known(data, exclude)
    holdout = settings.whole(BACKTEST_HOLDOUT_MONTHS)
    needed = settings.whole(BACKTEST_MIN_YEARS) * 12
    level = float(settings.value(RANGE_LEVEL))
    low_ok, high_ok = float(settings.value(COVERAGE_MIN)), float(settings.value(COVERAGE_MAX))
    start = _records_start(known, as_of) or as_of
    months = round((as_of - start).days / DAYS_PER_MONTH)
    cutoff = months_before(as_of, holdout)
    empty = Backtest(
        view, category, start, cutoff, as_of, months, 0, None, None, None, None, False, ()
    )
    if months < needed:
        return _failed(
            empty,
            f"The records cover {months} months; at least {needed} are needed "
            f"({BACKTEST_MIN_YEARS}).",
        )

    fit = _fit(data, known, start, cutoff, view, category, settings)
    _, future = _years(data, months_before(cutoff, 12) + timedelta(days=1), cutoff, view)
    scale = holdout / 12
    actual = _counts(known.between(cutoff + timedelta(days=1), as_of, as_of), known, view, category)
    pooled, average, own, inside = [], [], [], 0
    for key, g in fit.groups.items():
        ahead = future.get(key, 0.0) * scale
        if ahead <= 0:
            continue
        real = actual.get(key, 0)
        e = estimate(g.actions, g.years, g.prior_rate, fit.k, ahead, level)
        job_rate = g.job_actions / g.job_years
        pooled.append(poisson_deviance(real, e.expected))
        average.append(poisson_deviance(real, job_rate * ahead))
        own.append(poisson_deviance(real, g.actions / g.years * ahead))
        inside += e.low <= real <= e.high
    if not pooled:
        return _failed(
            empty, "No group had staffing time both before and during the hidden months."
        )
    n = len(pooled)
    result = Backtest(
        view,
        category,
        start,
        cutoff,
        as_of,
        months,
        n,
        sum(pooled) / n,
        sum(average) / n,
        sum(own) / n,
        inside / n,
        False,
        (),
    )
    reasons = []
    # Lower as shown, to three places. Where the groups differ no more than chance would
    # make them, the model learns to predict every group at its job's average, and its
    # error then matches the job average's in all but the last digits: that is no win.
    pooled_shown, average_shown = round(result.error_pooled, 3), round(result.error_job_average, 3)
    if pooled_shown == average_shown:
        reasons.append(
            f"On the hidden {holdout} months the model did no better than the job average "
            f"(error {pooled_shown:.3f} for both): the groups differ too little from their "
            "job's average to predict them apart."
        )
    elif pooled_shown > average_shown:
        reasons.append(
            f"On the hidden {holdout} months the model's error ({pooled_shown:.3f}) was higher "
            f"than the job average's ({average_shown:.3f})."
        )
    if not low_ok <= result.coverage <= high_ok:
        reasons.append(
            f"The {level:.0%} range held the real count for {result.coverage:.0%} of the {n} "
            f"groups; it must be between {low_ok:.0%} and {high_ok:.0%} "
            f"({COVERAGE_MIN}, {COVERAGE_MAX})."
        )
    if reasons:
        return _failed(result, *reasons)
    return replace(
        result,
        passed=True,
        reasons=(
            f"On the hidden {holdout} months the model's error ({pooled_shown:.3f}) was lower "
            f"than the job average's ({average_shown:.3f}), and the {level:.0%} range held the "
            f"real count for {result.coverage:.0%} of the {n} groups.",
        ),
    )


def _failed(result: Backtest, *reasons: str) -> Backtest:
    return replace(result, passed=False, reasons=tuple(reasons))


# ---------------------------------------------------------------------------
# the outlook
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Prediction:
    """One group's outlook. An estimate: never a baseline figure."""

    group: dict[str, str]
    actions_on_record: int
    employee_years_on_record: float
    employee_years_ahead: float
    expected: float
    low: int
    high: int
    rate_per_100: float
    #: The rate this group started from (the job's, or the job at this location's).
    starting_rate_per_100: float
    starting_from: str
    #: The job's rate across all its groups, and at its other groups only (None where it
    #: has no other).
    job_per_100: float
    job_elsewhere_per_100: float | None
    own_share: float
    explanation: str
    cost_per_action: Decimal | None
    cost_basis: str
    expected_cost: Decimal | None
    low_cost: Decimal | None
    high_cost: Decimal | None

    def as_dict(self) -> dict:
        def money(v: Decimal | None) -> str | None:
            return None if v is None else str(v)

        return {
            "group": self.group,
            "estimate": True,
            "actions_on_record": self.actions_on_record,
            "employee_years_on_record": round(self.employee_years_on_record, 2),
            "employee_years_ahead": round(self.employee_years_ahead, 2),
            "expected_actions": round(self.expected, 2),
            "range": [self.low, self.high],
            "rate_per_100_employee_years": round(self.rate_per_100, 2),
            "starting_rate_per_100_employee_years": round(self.starting_rate_per_100, 2),
            "starting_from": self.starting_from,
            "job_per_100_employee_years": round(self.job_per_100, 2),
            "job_elsewhere_per_100_employee_years": _round(self.job_elsewhere_per_100, 2),
            "share_from_own_record": round(self.own_share, 3),
            "share_from_level_above": round(1 - self.own_share, 3),
            "explanation": self.explanation,
            "cost_per_action": money(self.cost_per_action),
            "cost_basis": self.cost_basis,
            "expected_cost": money(self.expected_cost),
            "cost_range": [money(self.low_cost), money(self.high_cost)],
        }


@dataclass(frozen=True)
class Outlook:
    view: View
    category: str | None
    as_of: date
    horizon_months: int
    range_level: float
    #: `assignments` or `roster`: where the staffing time came from.
    basis: str
    backtest: Backtest
    #: Empty unless the backtest passed: nothing is shown that has not.
    predictions: tuple[Prediction, ...]
    k: float | None
    parent_k: float | None
    hidden_shift_jobs: dict[str, str]
    unreviewed_settings: tuple[str, ...]
    meta: dict = field(default_factory=dict)

    @property
    def shown(self) -> bool:
        return self.backtest.passed

    def as_dict(self) -> dict:
        return {
            "view": str(self.view),
            "category": self.category,
            "as_of": self.as_of.isoformat(),
            "horizon_months": self.horizon_months,
            "range_level": self.range_level,
            "staffing_basis": self.basis,
            "staffing_note": STAFFING_NOTE[self.basis],
            "shown": self.shown,
            "backtest": self.backtest.as_dict(),
            "predictions": [p.as_dict() for p in self.predictions],
            "k_employee_years": _round(self.k, 2),
            "parent_k_employee_years": _round(self.parent_k, 2),
            "hidden_shift_views": self.hidden_shift_jobs,
            "label": ESTIMATE_LABEL,
            "settings_used": list(SETTINGS_USED),
            "unreviewed_settings": list(self.unreviewed_settings),
            "meta": self.meta,
        }


STAFFING_NOTE = {
    "assignments": "Staffing time is counted from the assignment history: each day where the "
    "person was assigned that day.",
    "roster": "There is no assignment history, so staffing time is counted on the current "
    "roster: all of a person's time where they work today.",
}


def _group_labels(view: View, key: tuple[str, ...]) -> dict[str, str]:
    if view == View.JOB_LOCATION:
        return {"job": key[0], "location": key[1]}
    if view == View.JOB_SHIFT:
        return {"job": key[0], "shift": key[1]}
    return {"job": key[0], "location": key[1], "shift": key[2]}


def _explain(own: float, n: int, years: float, starting_from: str) -> str:
    record = f"{n} action{'s' if n != 1 else ''} in {years:,.0f} employee-years"
    if own < MOSTLY:
        return (
            f"Based mostly on {starting_from}, because this group has little on record ({record})."
        )
    if own > 1 - MOSTLY:
        return f"Based mostly on this group's own record ({record})."
    return f"Based on this group's own record ({record}) and on {starting_from}, about equally."


def _average_costs(
    known: _Known, net: Mapping[str, Decimal], category: str | None
) -> tuple[dict[str, Decimal], Decimal | None]:
    """The mean net cost per costed action, by job, of the type asked for (all types when
    none), and the same across every job."""
    by_job: dict[str, list[Decimal]] = {}
    for action_id, p in known.placements.items():
        if action_id not in net:
            continue
        if category is not None and known.category(action_id) != category:
            continue
        by_job.setdefault(p.job, []).append(net[action_id])
    means = {j: sum(v, Decimal(0)) / len(v) for j, v in by_job.items()}
    everything = [c for v in by_job.values() for c in v]
    return means, (sum(everything, Decimal(0)) / len(everything) if everything else None)


def _cents(value: Decimal) -> Decimal:
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def outlook(
    data: CanonicalDataset,
    settings: ModelSettings,
    as_of: date,
    view: View,
    category: str | None = ALL_TYPES,
    *,
    net_cost: Mapping[str, Decimal] | None = None,
    exclude: Iterable[str] = (),
) -> Outlook:
    """The outlook for every group in a view, after its backtest. `net_cost` is the cost
    baseline's net cost by action id (read, never changed); `exclude` the actions the
    intake left out of the figures."""
    known = _known(data, exclude)
    test = backtest(data, settings, as_of, view, category, known=known)
    horizon = settings.whole(HORIZON_MONTHS)
    level = float(settings.value(RANGE_LEVEL))
    unreviewed = tuple(s for s in settings.unreviewed if s in SETTINGS_USED)
    start = test.records_start
    fit = _fit(data, known, start, as_of, view, category, settings)
    meta = {
        "model": "pooled count model (gamma-Poisson, negative binomial range)",
        "engine_version": _engine_version(),
        "data_fingerprint": _fingerprint(known, start, as_of),
        "records_from": start.isoformat(),
        "records_to": as_of.isoformat(),
    }
    if not test.passed:
        return Outlook(
            view,
            category,
            as_of,
            horizon,
            level,
            fit.basis,
            test,
            (),
            None,
            None,
            fit.hidden_shift_jobs,
            unreviewed,
            meta,
        )

    _, future = _years(data, months_before(as_of, 12) + timedelta(days=1), as_of, view)
    costs, overall = _average_costs(known, net_cost or {}, category)
    starting_from = (
        "the job at this location" if view == View.JOB_LOCATION_SHIFT else "the job's average"
    )
    out = []
    for key, g in fit.groups.items():
        ahead = future.get(key, 0.0) * horizon / 12
        if ahead <= 0:
            continue  # nobody is staffed there now
        e = estimate(g.actions, g.years, g.prior_rate, fit.k, ahead, level)
        elsewhere_years = g.job_years - g.years if view == View.JOB_LOCATION else None
        elsewhere = None
        if view == View.JOB_LOCATION and elsewhere_years and elsewhere_years > 0:
            elsewhere = 100 * (g.job_actions - g.actions) / elsewhere_years
        elif view != View.JOB_LOCATION:
            elsewhere = _job_elsewhere(fit, key)
        per_action, basis = _cost_for(key[0], costs, overall, category)
        per_action = None if per_action is None else _cents(per_action)
        out.append(
            Prediction(
                group=_group_labels(view, key),
                actions_on_record=g.actions,
                employee_years_on_record=g.years,
                employee_years_ahead=ahead,
                expected=e.expected,
                low=e.low,
                high=e.high,
                rate_per_100=100 * e.rate,
                starting_rate_per_100=100 * g.prior_rate,
                starting_from=starting_from,
                job_per_100=100 * g.job_actions / g.job_years,
                job_elsewhere_per_100=elsewhere,
                own_share=e.own_share,
                explanation=_explain(e.own_share, g.actions, g.years, starting_from),
                cost_per_action=per_action,
                cost_basis=basis,
                expected_cost=None
                if per_action is None
                else _cents(per_action * Decimal(repr(round(e.expected, 6)))),
                low_cost=None if per_action is None else _cents(per_action * e.low),
                high_cost=None if per_action is None else _cents(per_action * e.high),
            )
        )
    out.sort(key=lambda p: (-p.expected, tuple(p.group.values())))
    return Outlook(
        view,
        category,
        as_of,
        horizon,
        level,
        fit.basis,
        test,
        tuple(out),
        fit.k,
        fit.parent_k,
        fit.hidden_shift_jobs,
        unreviewed,
        meta,
    )


def _job_elsewhere(fit: _Fit, key: tuple[str, ...]) -> float | None:
    """The same job's rate at its other groups in this view."""
    same_job = [g for k, g in fit.groups.items() if k[0] == key[0] and k != key]
    years = sum(g.years for g in same_job)
    return 100 * sum(g.actions for g in same_job) / years if years > 0 else None


def _cost_for(
    job: str, costs: dict[str, Decimal], overall: Decimal | None, category: str | None
) -> tuple[Decimal | None, str]:
    kind = "actions of this type" if category is not None else "actions"
    if job in costs:
        return costs[job], f"the average net cost of this job's {kind} in the cost baseline"
    if overall is not None:
        return overall, (
            f"the average net cost of {kind} across every job in the cost baseline (this job "
            "has none on record)"
        )
    return None, "no cost: the cost baseline has no such actions"


def _engine_version() -> str:
    try:
        return version("wri-engine")
    except PackageNotFoundError:  # pragma: no cover - an unpacked source tree
        return "unknown"


def _fingerprint(known: _Known, start: date, end: date) -> str:
    """A fingerprint of what the outlook learned from: each action's group, dates and type.
    No employee id enters it, so the same records under other ids give the same one."""
    lines = sorted(
        f"{p.job}|{p.location}|{p.shift}|{known.when[a][0]}|{known.when[a][1]}|{known.when[a][2]}"
        for a, p in known.placements.items()
    )
    digest = hashlib.sha256(f"{start}|{end}\n".encode() + "\n".join(lines).encode())
    return digest.hexdigest()
