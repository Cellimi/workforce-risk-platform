"""The group outlook (the owner's machine learning spec, 2027-01-01).

The outlook predicts how many discipline actions a group may see over the coming months, and
what they would cost. A group is a job at a location, a job on a shift, or a job at a
location on a shift. It never predicts for a person. It is kept apart from `detection/`,
because a flag describes the past and an outlook estimates the future.

* `groups.py` counts each group's staffing time and places each action in its group.
* `pooled.py` is the pooled count model's arithmetic: a group starts at the rate of the
  level above it and moves toward its own record as its staffing time builds up.
* `forecast.py` runs it over a client's records: the backtest that must pass before a view
  is shown, and the predictions, each an estimate with its range and its cost.

The endpoint, the page and the working papers' section come in step 6 (`docs/WORKPLAN.md`).
"""

from wri_engine.outlook.forecast import (
    ALL_TYPES,
    ESTIMATE_LABEL,
    Backtest,
    Outlook,
    Prediction,
    backtest,
    outlook,
)
from wri_engine.outlook.groups import (
    ASSIGNMENTS,
    ROSTER,
    ActionPlacement,
    GroupExposure,
    ShiftViews,
    Staffing,
    View,
    group_key,
    place_actions,
    shift_views,
    staffing,
)

__all__ = [
    "ALL_TYPES",
    "ASSIGNMENTS",
    "ESTIMATE_LABEL",
    "Backtest",
    "Outlook",
    "Prediction",
    "backtest",
    "outlook",
    "ROSTER",
    "ActionPlacement",
    "GroupExposure",
    "ShiftViews",
    "Staffing",
    "View",
    "group_key",
    "place_actions",
    "shift_views",
    "staffing",
]
