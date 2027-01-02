"""The group outlook's engine and its backtest (the owner's machine learning spec, step 5).

Accepted when it beats the job average, the planted night-shift effect ranks above the
no-effect groups, and the range test passes, on the synthetic county with shifts. Also, the
spec's tests that must always hold: turning the outlook on or off changes no baseline
figure; shuffling employee ids changes no prediction; the same data gives the same
predictions. And: nothing is shown that has not passed the backtest, and the dataset with
no effects shows nothing unusual.
"""

from __future__ import annotations

import json
import math
import random
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from wri_engine.api.state import EngineState
from wri_engine.generator.generate import generate
from wri_engine.model_settings import load_model_settings
from wri_engine.outlook import View
from wri_engine.outlook.forecast import (
    ESTIMATE_LABEL,
    _fit,
    _known,
    backtest,
    months_before,
    outlook,
)
from wri_engine.outlook.pooled import (
    K_HIGH,
    Cell,
    estimate,
    fit_k,
    negative_binomial_range,
    poisson_deviance,
)
from wri_engine.paths import CONFIG_DIR

SEED = 20260917
PLANTED = ("deputy", "South District", "night")


def _planted_config() -> dict:
    import yaml

    return yaml.safe_load((CONFIG_DIR / "generator_ml.yaml").read_text())["planted_effects"]


def _load(directory: Path) -> EngineState:
    state = EngineState(default_source=directory)
    state.load()
    return state


@pytest.fixture(scope="module")
def county(tmp_path_factory) -> EngineState:
    directory = tmp_path_factory.mktemp("ml")
    generate(seed=SEED, shifts=True).write(directory)
    return _load(directory)


@pytest.fixture(scope="module")
def no_effects(tmp_path_factory) -> EngineState:
    directory = tmp_path_factory.mktemp("ml_null")
    generate(seed=SEED, shifts=True, effects=False).write(directory)
    return _load(directory)


@pytest.fixture(scope="module")
def settings():
    return load_model_settings()


def _net(state: EngineState) -> dict:
    return {ac.action_id: ac.net for ac in state.run().action_costs}


def _outlook(state, settings, view, category=None):
    return outlook(
        state.dataset,
        settings,
        state.as_of,
        view,
        category,
        net_cost=_net(state),
        exclude=state.report.blocked_action_ids,
    )


# ---------------------------------------------------------------------------
# the acceptance line
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("view", [View.JOB_LOCATION, View.JOB_LOCATION_SHIFT])
def test_it_beats_the_job_average_and_its_range_holds(county, settings, view):
    test = backtest(county.dataset, settings, county.as_of, view)
    assert test.months_of_records >= 36
    assert test.groups >= 40
    assert round(test.error_pooled, 3) < round(test.error_job_average, 3)
    # The range test: the 80% range held the real count for 70% to 90% of the groups.
    assert 0.70 <= test.coverage <= 0.90
    assert test.passed and "lower than the job average's" in test.reasons[0]
    # And the group's own past rate alone is worse than both: why the model pools.
    assert test.error_own_rate > test.error_pooled


def _lift(p) -> float:
    return p.rate_per_100 / p.job_per_100


def test_the_planted_night_shift_effect_ranks_above_the_no_effect_groups(county, settings):
    found = _outlook(county, settings, View.JOB_LOCATION_SHIFT)
    assert found.shown
    lifts = {tuple(p.group.values()): _lift(p) for p in found.predictions if p.job_per_100}
    planted = lifts[PLANTED]
    compared = [
        (g["role_family"], g["work_location"], g["shift"])
        for g in _planted_config()["no_effect_groups"]
        if "shift" in g
    ]
    assert len(compared) == 4
    for group in compared:
        assert planted > lifts[group], group
    # Only the pattern Phase 2 planted earlier (corrections officers at the main jail, whose
    # night shift carries it) may rank higher.
    above = [g for g, v in lifts.items() if v > planted]
    assert all(g[:2] == ("corrections_officer", "Main Detention Center") for g in above)

    # A job at a location: the night-shift group's location above the no-effect locations.
    found = _outlook(county, settings, View.JOB_LOCATION)
    lifts = {tuple(p.group.values()): _lift(p) for p in found.predictions if p.job_per_100}
    for g in _planted_config()["no_effect_groups"]:
        if "shift" not in g:
            assert lifts[PLANTED[:2]] > lifts[(g["role_family"], g["work_location"])], g


def test_the_dataset_with_no_effects_shows_nothing_unusual(no_effects, settings):
    known = _known(no_effects.dataset, no_effects.report.blocked_action_ids)
    start = min(w[0] for w in known.when.values())
    for view in View:
        test = backtest(no_effects.dataset, settings, no_effects.as_of, view)
        assert not test.passed, view
        assert "differ too little" in " ".join(test.reasons), view
        assert _outlook(no_effects, settings, view).predictions == ()
        # Learned from every record: no group is told apart from its job's average.
        fit = _fit(no_effects.dataset, known, start, no_effects.as_of, view, None, settings)
        assert fit.k == K_HIGH, view


# ---------------------------------------------------------------------------
# nothing is shown that has not passed
# ---------------------------------------------------------------------------
def test_a_view_that_fails_its_backtest_shows_no_prediction_and_says_why(county, settings):
    found = _outlook(county, settings, View.JOB_LOCATION_SHIFT, "use_of_force")
    assert not found.shown and found.predictions == ()
    body = found.as_dict()
    assert body["shown"] is False and body["predictions"] == []
    assert body["backtest"]["reasons"]
    # Few use-of-force actions: the ranges are so wide they say little.
    assert "must be between 70% and 90%" in " ".join(body["backtest"]["reasons"])


def test_fewer_than_three_years_of_records_is_not_enough(county, settings):
    cut = county.dataset.model_copy(
        update={
            "actions": [a for a in county.dataset.actions if a.incident_date >= date(2024, 10, 1)]
        }
    )
    test = backtest(cut, settings, county.as_of, View.JOB_LOCATION)
    assert not test.passed and test.months_of_records < 36
    assert "outlook_backtest_min_years" in test.reasons[0]


# ---------------------------------------------------------------------------
# what a prediction says
# ---------------------------------------------------------------------------
def test_each_prediction_is_a_labelled_estimate_with_its_range_and_cost(county, settings):
    found = _outlook(county, settings, View.JOB_LOCATION)
    body = found.as_dict()
    assert body["label"] == ESTIMATE_LABEL and "not part of the cost baseline" in body["label"]
    assert body["horizon_months"] == 12 and body["range_level"] == 0.8
    assert body["staffing_basis"] == "assignments"
    assert set(body["unreviewed_settings"]) <= set(body["settings_used"])
    assert "outlook_range_level" in body["unreviewed_settings"]
    for p in found.predictions:
        assert p.low <= p.expected <= p.high + 1
        assert 0 <= p.own_share <= 1
        assert p.explanation.startswith("Based")
        # Expected cost is expected actions times the job's average net cost per action.
        assert p.cost_per_action is not None and isinstance(p.expected_cost, Decimal)
        assert abs(p.expected_cost - p.cost_per_action * Decimal(str(p.expected))) < 1
        assert p.low_cost == p.cost_per_action * p.low
        assert p.as_dict()["estimate"] is True
    few = min(found.predictions, key=lambda p: p.employee_years_on_record)
    assert few.explanation.startswith("Based mostly on the job's average")


def test_the_pooled_rate_is_the_formula_in_the_spec():
    # (n + K x rate above) / (E + K): 6 actions in 40 employee-years, job at 0.05, K = 60.
    e = estimate(6, 40.0, 0.05, 60.0, 10.0, 0.8)
    assert e.rate == pytest.approx((6 + 60 * 0.05) / (40 + 60))
    assert e.own_share == pytest.approx(40 / 100)
    assert e.expected == pytest.approx(e.rate * 10)


def _nb_quantile(q: float, shape: float, p: float) -> int:
    """The negative binomial quantile from its textbook probabilities, worked out apart
    from the engine's own recurrence."""
    total, count = 0.0, 0
    while True:
        total += math.exp(
            math.lgamma(count + shape)
            - math.lgamma(shape)
            - math.lgamma(count + 1)
            + shape * math.log(p)
            + count * math.log(1 - p)
        )
        if total >= q - 1e-12:
            return count
        count += 1


def test_the_range_is_the_negative_binomial_one():
    for shape, p in ((9.0, 0.9), (0.7, 0.5), (30.0, 0.6), (2.5, 0.97)):
        low, high = negative_binomial_range(shape, p, 0.8)
        assert (low, high) == (_nb_quantile(0.1, shape, p), _nb_quantile(0.9, shape, p))
    assert negative_binomial_range(0.0, 0.5, 0.8) == (0, 0)


def _poisson(mean: float, rng: random.Random) -> int:
    limit, count, product = math.exp(-mean), 0, rng.random()
    while product > limit:
        count += 1
        product *= rng.random()
    return count


def test_k_is_learned_from_how_much_the_groups_differ():
    rng = random.Random(1)
    alike = [Cell(_poisson(5.0, rng), 50.0, 0.1) for _ in range(40)]
    differ = [Cell(n, 50.0, 0.1) for n in [0, 1, 0, 2, 15, 18, 1, 0, 20, 3] * 4]
    assert fit_k(alike) > 1000  # no more spread than chance: stay at the job's average
    assert fit_k(differ) < 100  # real differences: each group's record counts
    assert fit_k([]) == K_HIGH


def test_the_error_measure_is_poisson_deviance():
    assert poisson_deviance(3, 3.0) == 0
    assert poisson_deviance(0, 2.0) == 4.0
    assert poisson_deviance(4, 2.0) == pytest.approx(2 * (4 * math.log(2) - 2))


def test_months_are_counted_on_the_calendar():
    assert months_before(date(2026, 9, 17), 12) == date(2025, 9, 17)
    assert months_before(date(2026, 3, 31), 1) == date(2026, 2, 28)


# ---------------------------------------------------------------------------
# the tests that must always hold
# ---------------------------------------------------------------------------
def test_turning_the_outlook_on_or_off_changes_no_baseline_figure(county, settings):
    before = [(ac.action_id, ac.gross, ac.offset, ac.net) for ac in county.run().action_costs]
    dump = county.dataset.model_dump_json()
    for view in View:
        _outlook(county, settings, view)
    county._runs.clear()
    after = [(ac.action_id, ac.gross, ac.offset, ac.net) for ac in county.run().action_costs]
    assert after == before and county.dataset.model_dump_json() == dump


def test_shuffling_employee_ids_changes_no_prediction(county, settings):
    data = county.dataset
    ids = [e.employee_id for e in data.employees]
    shuffled = ids[:]
    random.Random(3).shuffle(shuffled)
    new = {old: f"X{n:05d}" for n, old in zip(range(len(ids)), shuffled, strict=True)}

    def renamed(items, *fields):
        out = []
        for item in items:
            present = [f for f in fields if f in type(item).model_fields]
            update = {f: new.get(getattr(item, f), getattr(item, f)) for f in present}
            out.append(item.model_copy(update=update))
        return out

    other = data.model_copy(
        update={
            "employees": renamed(data.employees, "employee_id", "supervisor_id"),
            "actions": renamed(data.actions, "employee_id", "deciding_official_id"),
            "assignments": renamed(data.assignments, "employee_id"),
            "separations": renamed(data.separations, "employee_id"),
            "leave_periods": renamed(data.leave_periods, "employee_id"),
            "appeals": renamed(data.appeals, "employee_id"),
        }
    )
    for view in (View.JOB_LOCATION, View.JOB_LOCATION_SHIFT):
        mine = outlook(data, settings, county.as_of, view, exclude=county.report.blocked_action_ids)
        theirs = outlook(
            other, settings, county.as_of, view, exclude=county.report.blocked_action_ids
        )
        assert mine.as_dict() == theirs.as_dict()


def test_the_same_data_gives_the_same_predictions(county, settings):
    one = _outlook(county, settings, View.JOB_LOCATION_SHIFT).as_dict()
    two = _outlook(county, settings, View.JOB_LOCATION_SHIFT).as_dict()
    assert json.dumps(one, sort_keys=True) == json.dumps(two, sort_keys=True)
    assert one["meta"]["data_fingerprint"] and one["meta"]["engine_version"]


def test_no_prediction_carries_an_employee_id(county, settings):
    ids = {e.employee_id for e in county.dataset.employees}
    for view in View:
        text = json.dumps(_outlook(county, settings, view).as_dict())
        assert not [i for i in ids if f'"{i}"' in text or f" {i} " in text]


def test_a_job_without_shift_data_has_no_shift_views(county, settings):
    found = _outlook(county, settings, View.JOB_LOCATION_SHIFT)
    assert "equipment_operator" in found.hidden_shift_jobs
    assert not [p for p in found.predictions if p.group["job"] == "equipment_operator"]
    assert not [p for p in found.predictions if p.group["shift"] == "unknown"]
