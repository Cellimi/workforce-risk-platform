"""The settings the classifier and the group outlook run on, from `config/models.yaml`.

The owner's machine learning spec (2027-01-01) adds two components. The **classifier**
proposes a misconduct type for a discipline record, for a person to approve. The **group
outlook** predicts how many discipline actions a job at a location, or on a shift, may see
in the coming months, and what they would cost. Neither scores a person.

Every threshold either one uses lives in `config/models.yaml` and is fetched here by id, as
the cost engine fetches its coefficients from `config/assumptions.yaml`. A setting that is
missing is an error, never a default. Nothing here is a cost coefficient, and nothing here
can move a dollar of the cost baseline.

The file has two parts:

* ``settings``: numbers, in the same shape as a cost assumption (value, unit, source, who
  owns it, whether the owner has reviewed it).
* ``category_lists``: lists of misconduct categories, such as those whose codes always go to
  a person. Each id in a list must be a category in `config/org_county.yaml`; the taxonomy
  itself is not changed here.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, model_validator

from wri_engine.costing.assumptions import (
    VALID_CONFIDENCE,
    VALID_STATUSES,
    Assumption,
    AssumptionSet,
    MissingAssumptionError,
)
from wri_engine.orgconfig import OrgConfig, load_org_config
from wri_engine.paths import CONFIG_DIR

MODELS_FILE = CONFIG_DIR / "models.yaml"

# -- the ids the components fetch ------------------------------------------------------
AUTO_ACCEPT_MIN_PRECISION = "classifier_auto_accept_min_precision"
AUTO_ACCEPT_MIN_EXAMPLES = "classifier_auto_accept_min_examples"
ALWAYS_REVIEW = "classifier_always_review_categories"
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
    AUTO_ACCEPT_MIN_PRECISION,
    AUTO_ACCEPT_MIN_EXAMPLES,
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
LIST_IDS = (ALWAYS_REVIEW,)

#: A share: between 0 and 1.
PROPORTION = "proportion"
#: Units that count whole things.
WHOLE_UNITS = ("reviewed examples", "labelled examples", "months", "years")
SECTIONS = ("settings", "category_lists")


class ModelSettingsError(ValueError):
    """`config/models.yaml` says something that cannot be right."""


class CategoryList(BaseModel):
    """A list of misconduct categories, with the same record of where it came from and who
    reviewed it as a number."""

    model_config = ConfigDict(extra="forbid")

    id: str
    categories: tuple[str, ...]
    applies_to: dict[str, Any]
    source: str
    confidence: str
    owner: str
    status: str
    last_reviewed: str
    notes: str = ""

    @model_validator(mode="after")
    def _check(self) -> CategoryList:
        if not self.categories:
            raise ValueError(f"model setting {self.id}: the list is empty")
        if len(set(self.categories)) != len(self.categories):
            raise ValueError(f"model setting {self.id}: a category is listed twice")
        if self.confidence not in VALID_CONFIDENCE:
            raise ValueError(f"model setting {self.id}: confidence {self.confidence!r} is invalid")
        if self.status not in VALID_STATUSES:
            raise ValueError(f"model setting {self.id}: status {self.status!r} is not valid")
        if not self.source.strip():
            raise ValueError(f"model setting {self.id}: source is required")
        return self

    @property
    def is_placeholder(self) -> bool:
        return self.status == "TBD-MIKE"


@dataclass(frozen=True)
class ModelSettings:
    """The settings as loaded. Ask for each one by id."""

    numbers: AssumptionSet
    lists: dict[str, CategoryList]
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

    def categories(self, setting_id: str) -> tuple[str, ...]:
        if setting_id not in self.lists:
            raise self._missing(setting_id)
        return self.lists[setting_id].categories

    @property
    def unreviewed(self) -> tuple[str, ...]:
        """The settings still standing as proposed, not yet reviewed by the owner. Wherever a
        component's result is shown, it says which of these it used."""
        numbers = [a.id for a in self.numbers.assumptions.values() if a.is_placeholder]
        lists = [c.id for c in self.lists.values() if c.is_placeholder]
        return tuple(sorted(numbers + lists))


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


def load_model_settings(path: Path | None = None, org: OrgConfig | None = None) -> ModelSettings:
    """Read `config/models.yaml`. Every id the components use must be there, and every
    category named must be in the taxonomy; otherwise this is an error."""
    path = Path(path or MODELS_FILE)
    with open(path) as fh:
        raw = yaml.safe_load(fh) or {}
    unknown = sorted(set(raw) - set(SECTIONS))
    if unknown:
        raise ModelSettingsError(f"{path.name}: unknown section(s) {', '.join(unknown)}")

    numbers: dict[str, Assumption] = {}
    lists: dict[str, CategoryList] = {}
    for entry in raw.get("settings") or []:
        setting = Assumption(**_decimal(entry))
        if setting.id in numbers:
            raise ModelSettingsError(f"duplicate model setting id {setting.id!r} in {path.name}")
        _check_number(setting)
        numbers[setting.id] = setting
    for entry in raw.get("category_lists") or []:
        listed = CategoryList(**entry)
        if listed.id in lists or listed.id in numbers:
            raise ModelSettingsError(f"duplicate model setting id {listed.id!r} in {path.name}")
        lists[listed.id] = listed

    settings = ModelSettings(AssumptionSet(numbers), lists, path)
    missing = sorted({i for i in SETTING_IDS if i not in numbers} | set(LIST_IDS) - set(lists))
    if missing:
        raise MissingAssumptionError(
            f"the models use settings that are not in {path.name}: " + ", ".join(missing)
        )

    if settings.value(COVERAGE_MIN) > settings.value(COVERAGE_MAX):
        raise ModelSettingsError(f"{COVERAGE_MIN} is above {COVERAGE_MAX}")

    known = set((org or load_org_config()).misconduct_categories)
    for listed in lists.values():
        strangers = [c for c in listed.categories if c not in known]
        if strangers:
            raise ModelSettingsError(
                f"model setting {listed.id}: not a misconduct category in the taxonomy: "
                + ", ".join(strangers)
            )
    return settings
