"""The settings the classifier and the group outlook run on, from `config/models.yaml`.

The owner's machine learning spec (2027-01-01) adds two components. The **classifier**
codes a discipline record's misconduct type from its words. The **group
outlook** predicts how many discipline actions a job at a location, or on a shift, may see
in the coming months, and what they would cost. Neither scores a person.

Every threshold either one uses lives in `config/models.yaml` and is fetched here by id, as
the cost engine fetches its coefficients from `config/assumptions.yaml`. A setting that is
missing is an error, never a default. Nothing here is a cost coefficient, and nothing here
changes what an action costs.

Each setting has the same shape as a cost assumption: value, unit, source, who owns it,
and whether the owner has reviewed it.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

import yaml

from wri_engine.costing.assumptions import (
    Assumption,
    AssumptionSet,
    MissingAssumptionError,
)
from wri_engine.paths import CONFIG_DIR

MODELS_FILE = CONFIG_DIR / "models.yaml"

# -- the ids the components fetch ------------------------------------------------------
HOLDOUT_SHARE = "classifier_holdout_share"
MIN_TRAINING_EXAMPLES = "classifier_min_training_examples"
HORIZON_MONTHS = "outlook_horizon_months"
RANGE_LEVEL = "outlook_range_level"
BACKTEST_MIN_YEARS = "outlook_backtest_min_years"
BACKTEST_HOLDOUT_MONTHS = "outlook_backtest_holdout_months"
COVERAGE_MIN = "outlook_range_coverage_min"
COVERAGE_MAX = "outlook_range_coverage_max"
SHIFT_UNKNOWN_MAX_SHARE = "outlook_shift_unknown_max_share"

SETTING_IDS = (
    HOLDOUT_SHARE,
    MIN_TRAINING_EXAMPLES,
    HORIZON_MONTHS,
    RANGE_LEVEL,
    BACKTEST_MIN_YEARS,
    BACKTEST_HOLDOUT_MONTHS,
    COVERAGE_MIN,
    COVERAGE_MAX,
    SHIFT_UNKNOWN_MAX_SHARE,
)

#: A share: between 0 and 1.
PROPORTION = "proportion"
#: Units that count whole things.
WHOLE_UNITS = ("labelled examples", "months", "years")
SECTIONS = ("settings",)


class ModelSettingsError(ValueError):
    """`config/models.yaml` says something that cannot be right."""


@dataclass(frozen=True)
class ModelSettings:
    """The settings as loaded. Ask for each one by id."""

    numbers: AssumptionSet
    path: Path

    def _missing(self, setting_id: str) -> MissingAssumptionError:
        return MissingAssumptionError(
            f"model setting {setting_id!r} is not defined in {self.path.name}. Add it there: "
            "a model never falls back to a default."
        )

    def value(self, setting_id: str) -> Decimal:
        """A number, exactly as written in the file."""
        if setting_id not in self.numbers:
            raise self._missing(setting_id)
        return self.numbers.get(setting_id).value

    def whole(self, setting_id: str) -> int:
        """A number that counts whole things (examples, months, years)."""
        return int(self.value(setting_id))

    @property
    def unreviewed(self) -> tuple[str, ...]:
        """The settings still standing as proposed, not yet reviewed by the owner. Wherever a
        component's result is shown, it says which of these it used."""
        return tuple(sorted(a.id for a in self.numbers.assumptions.values() if a.is_placeholder))


def _decimal(entry: dict) -> dict:
    """YAML gives floats; through str, 0.95 stays 0.95."""
    return {k: Decimal(str(v)) if k in ("value", "low", "high") else v for k, v in entry.items()}


def _check_number(setting: Assumption) -> None:
    value = setting.value
    if setting.unit == PROPORTION and not Decimal(0) <= value <= Decimal(1):
        raise ModelSettingsError(f"model setting {setting.id}: a proportion must be 0 to 1")
    if setting.unit in WHOLE_UNITS and (value != value.to_integral_value() or value < 1):
        raise ModelSettingsError(f"model setting {setting.id}: must be a whole number, 1 or more")
    if setting.unit != PROPORTION and setting.unit not in WHOLE_UNITS:
        raise ModelSettingsError(f"model setting {setting.id}: unit {setting.unit!r} is not known")


def load_model_settings(path: Path | None = None) -> ModelSettings:
    """Read `config/models.yaml`. Every id the components use must be there; otherwise this
    is an error."""
    path = Path(path or MODELS_FILE)
    with open(path) as fh:
        raw = yaml.safe_load(fh) or {}
    unknown = sorted(set(raw) - set(SECTIONS))
    if unknown:
        raise ModelSettingsError(f"{path.name}: unknown section(s) {', '.join(unknown)}")

    numbers: dict[str, Assumption] = {}
    for entry in raw.get("settings") or []:
        setting = Assumption(**_decimal(entry))
        if setting.id in numbers:
            raise ModelSettingsError(f"duplicate model setting id {setting.id!r} in {path.name}")
        _check_number(setting)
        numbers[setting.id] = setting
    settings = ModelSettings(AssumptionSet(numbers), path)
    missing = sorted(i for i in SETTING_IDS if i not in numbers)
    if missing:
        raise MissingAssumptionError(
            f"the models use settings that are not in {path.name}: " + ", ".join(missing)
        )

    if settings.value(COVERAGE_MIN) > settings.value(COVERAGE_MAX):
        raise ModelSettingsError(f"{COVERAGE_MIN} is above {COVERAGE_MAX}")

    return settings
