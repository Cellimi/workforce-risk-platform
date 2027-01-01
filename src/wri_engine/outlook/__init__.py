"""The group outlook (the owner's machine learning spec, 2027-01-01).

The outlook will predict how many discipline actions a group may see over the coming months,
and what they would cost. A group is a job at a location, a job on a shift, or a job at a
location on a shift. It never predicts for a person. It is kept apart from `detection/`,
because a flag describes the past and an outlook estimates the future.

Built in steps (`docs/WORKPLAN.md`). What is here so far is step 2: `groups.py`, which counts
each group's staffing time and places each action in its group. The prediction itself, and
the backtest it must pass before anything is shown, come in step 5.
"""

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
    "ASSIGNMENTS",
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
