"""The model settings (machine learning spec, step 1).

Accepted when every setting loads by id and a missing id is an error. The taxonomy is not
changed, and nothing here touches the cost registry or the detection settings.
"""

from __future__ import annotations

from decimal import Decimal

import pytest
import yaml

from wri_engine.costing.assumptions import MissingAssumptionError, load_assumptions
from wri_engine.detection import load_detection_settings
from wri_engine.model_settings import (
    ALWAYS_REVIEW,
    COVERAGE_MAX,
    COVERAGE_MIN,
    LIST_IDS,
    MODELS_FILE,
    SETTING_IDS,
    ModelSettingsError,
    load_model_settings,
)
from wri_engine.paths import CONFIG_DIR

#: Every model setting still standing as proposed (by the spec, or by the build where the spec
#: gives no number), not yet reviewed by the owner.
#: When the owner reviews one, in his own words, take it out of this set in the same change.
MODELS_AWAITING_OWNER_REVIEW = {
    "classifier_auto_accept_min_precision",
    "classifier_auto_accept_min_examples",
    "classifier_always_review_categories",
    "classifier_holdout_share",
    "classifier_min_training_examples",
    "outlook_horizon_months",
    "outlook_range_level",
    "outlook_backtest_min_years",
    "outlook_backtest_holdout_months",
    "outlook_range_coverage_min",
    "outlook_range_coverage_max",
    "outlook_shift_unknown_max_share",
}

#: The twelve categories in config/org_county.yaml. The spec keeps them unchanged.
TAXONOMY = {
    "attendance_awol",
    "tardiness",
    "time_falsification",
    "insubordination",
    "conduct_unbecoming",
    "policy_violation",
    "use_of_force",
    "vehicle_misuse",
    "harassment_violence",
    "drug_alcohol",
    "neglect_of_duty",
    "off_duty_misconduct",
}


def _raw() -> dict:
    return yaml.safe_load(MODELS_FILE.read_text())


def _write(tmp_path, raw: dict):
    path = tmp_path / "models.yaml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False))
    return path


# ---------------------------------------------------------------------------
# every setting loads by id
# ---------------------------------------------------------------------------
def test_every_setting_loads_by_id_with_the_spec_values():
    settings = load_model_settings()
    assert MODELS_FILE == CONFIG_DIR / "models.yaml"
    assert set(settings.numbers.assumptions) == set(SETTING_IDS)
    assert set(settings.lists) == set(LIST_IDS)
    assert {i: settings.value(i) for i in SETTING_IDS} == {
        "classifier_auto_accept_min_precision": Decimal("0.95"),
        "classifier_auto_accept_min_examples": Decimal("50"),
        "classifier_holdout_share": Decimal("0.25"),
        "classifier_min_training_examples": Decimal("500"),
        "outlook_horizon_months": Decimal("12"),
        "outlook_range_level": Decimal("0.80"),
        "outlook_backtest_min_years": Decimal("3"),
        "outlook_backtest_holdout_months": Decimal("12"),
        "outlook_range_coverage_min": Decimal("0.70"),
        "outlook_range_coverage_max": Decimal("0.90"),
        "outlook_shift_unknown_max_share": Decimal("0.20"),
    }
    assert settings.whole("classifier_auto_accept_min_examples") == 50
    assert settings.categories(ALWAYS_REVIEW) == (
        "drug_alcohol",
        "use_of_force",
        "harassment_violence",
    )


def test_every_setting_says_where_it_came_from_and_who_owns_it():
    settings = load_model_settings()
    entries = [*settings.numbers.assumptions.values(), *settings.lists.values()]
    for entry in entries:
        assert entry.source.strip() and entry.notes.strip()
        assert entry.owner == "Michael V. Celli"
        assert entry.applies_to["component"] in {"classifier", "outlook"}
    for number in settings.numbers.assumptions.values():
        # a setting, not an estimate: the Low and High modes do not move it
        assert number.low == number.value == number.high


def test_each_starts_as_proposed_until_the_owner_reviews_it():
    """The spec's rule 8: new values start as TBD-MIKE. A session never confirms one."""
    settings = load_model_settings()
    assert set(settings.unreviewed) == MODELS_AWAITING_OWNER_REVIEW, (
        "a model setting changed standing: update MODELS_AWAITING_OWNER_REVIEW"
    )


# ---------------------------------------------------------------------------
# a missing id is an error
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("setting_id", SETTING_IDS)
def test_a_missing_setting_is_an_error_not_a_default(tmp_path, setting_id):
    raw = _raw()
    raw["settings"] = [e for e in raw["settings"] if e["id"] != setting_id]
    with pytest.raises(MissingAssumptionError, match=setting_id):
        load_model_settings(_write(tmp_path, raw))


def test_a_missing_list_is_an_error_not_a_default(tmp_path):
    raw = _raw()
    raw["category_lists"] = []
    with pytest.raises(MissingAssumptionError, match=ALWAYS_REVIEW):
        load_model_settings(_write(tmp_path, raw))


def test_asking_for_an_id_that_is_not_there_is_an_error():
    settings = load_model_settings()
    with pytest.raises(MissingAssumptionError, match="models.yaml"):
        settings.value("outlook_no_such_setting")
    with pytest.raises(MissingAssumptionError, match="models.yaml"):
        settings.categories("classifier_no_such_list")
    # a list is not a number, and a number is not a list
    with pytest.raises(MissingAssumptionError):
        settings.value(ALWAYS_REVIEW)
    with pytest.raises(MissingAssumptionError):
        settings.categories(COVERAGE_MIN)


# ---------------------------------------------------------------------------
# what the file may not say
# ---------------------------------------------------------------------------
def _with(raw: dict, setting_id: str, **changes) -> dict:
    for entry in raw["settings"]:
        if entry["id"] == setting_id:
            entry.update(changes)
    return raw


def test_a_proportion_outside_zero_to_one_is_refused(tmp_path):
    raw = _with(_raw(), "outlook_range_level", value=80, low=80, high=80)
    with pytest.raises(ModelSettingsError, match="proportion"):
        load_model_settings(_write(tmp_path, raw))


def test_a_count_must_be_whole(tmp_path):
    raw = _with(_raw(), "outlook_horizon_months", value=12.5, low=12.5, high=12.5)
    with pytest.raises(ModelSettingsError, match="whole number"):
        load_model_settings(_write(tmp_path, raw))


def test_an_unknown_unit_is_refused(tmp_path):
    raw = _with(_raw(), "outlook_backtest_min_years", unit="decades")
    with pytest.raises(ModelSettingsError, match="unit"):
        load_model_settings(_write(tmp_path, raw))


def test_the_coverage_band_cannot_be_upside_down(tmp_path):
    raw = _with(_raw(), COVERAGE_MIN, value=0.95, low=0.95, high=0.95)
    with pytest.raises(ModelSettingsError, match=COVERAGE_MAX):
        load_model_settings(_write(tmp_path, raw))


def test_a_duplicate_id_is_refused(tmp_path):
    raw = _raw()
    raw["settings"].append(dict(raw["settings"][0]))
    with pytest.raises(ModelSettingsError, match="duplicate"):
        load_model_settings(_write(tmp_path, raw))


def test_an_unknown_section_is_refused(tmp_path):
    raw = _raw()
    raw["thresholds"] = []
    with pytest.raises(ModelSettingsError, match="thresholds"):
        load_model_settings(_write(tmp_path, raw))


def test_a_listed_category_must_be_in_the_taxonomy(tmp_path):
    raw = _raw()
    raw["category_lists"][0]["categories"] = ["drug_alcohol", "theft"]
    with pytest.raises(ModelSettingsError, match="theft"):
        load_model_settings(_write(tmp_path, raw))


# ---------------------------------------------------------------------------
# what step 1 leaves alone
# ---------------------------------------------------------------------------
def test_the_taxonomy_is_unchanged(org):
    """Confirmed by the owner on 2027-01-01: the classifier uses the twelve categories as
    they are. "Needs review" is a work queue, not a category."""
    assert set(org.misconduct_categories) == TAXONOMY
    assert "needs_review" not in org.misconduct_categories


def test_model_settings_are_not_cost_coefficients_or_detection_settings():
    ids = set(SETTING_IDS) | set(LIST_IDS)
    cost_registry = load_assumptions()
    assert not ids & set(cost_registry.assumptions)
    assert len(cost_registry.assumptions) == 186
    assert not ids & set(load_detection_settings().assumptions)
