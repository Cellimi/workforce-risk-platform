"""The pooled count model: the arithmetic, with no data in it.

**The idea.** Most groups are too small to predict from their own history: a group with two
actions on record in three years might have been lucky or unlucky. So each group starts at
the rate of the level above it (its job's, for a job at a location) and moves toward its own
record as the evidence builds:

    group rate = (group's actions + K x rate above) / (group's employee-years + K)

`K` is counted in employee-years. It says how much of a group's own staffing time it takes
before its record counts as much as the level above: a group with K employee-years of
history is predicted half from its own record and half from the level above. `K` is not
chosen by anyone. It is learned from the client's own data, as the value under which the
groups' actual counts were most likely (the gamma-Poisson model: each group's true rate
varies around the rate above it, and its actions arrive at that rate). A large `K` means the
groups differ little beyond chance, and every prediction stays near the level above; a small
one means they differ a great deal, and each group's own record counts for more.

**The range.** A group's count over the coming months is uncertain twice over: its true rate
is not known exactly, and even at a known rate the count varies. Together these give a
negative binomial distribution, from which the range is read (at the setting
`outlook_range_level`, 80%: the count should fall inside it four times in five).

Everything here is exact arithmetic on counts and years, checkable by hand, and has no
randomness: the same counts give the same predictions, always.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

#: `K` is searched over this span, in employee-years, on a fine grid of equal ratios. At the
#: top of it the groups are treated as no different from the level above.
K_LOW, K_HIGH = 0.01, 100_000.0
K_STEPS = 561  # 80 steps per tenfold


@dataclass(frozen=True)
class Cell:
    """One group's history, for fitting `K`: its actions, its employee-years, and the rate
    of the level above it (actions per employee-year)."""

    actions: int
    years: float
    prior_rate: float


def _log_likelihood(cells: list[Cell], k: float) -> float:
    """How likely the groups' counts are under a given `K` (the negative binomial)."""
    total = 0.0
    for c in cells:
        shape = k * c.prior_rate
        total += (
            math.lgamma(c.actions + shape)
            - math.lgamma(shape)
            - math.lgamma(c.actions + 1)
            + shape * math.log(k / (k + c.years))
            + c.actions * math.log(c.years / (k + c.years))
        )
    return total


def fit_k(cells: list[Cell]) -> float:
    """The `K` under which these groups' counts were most likely. Groups with no time, or
    whose level above has no actions, say nothing about `K` and are left out. With none
    left, the top of the span: every group predicted at the level above."""
    usable = [c for c in cells if c.years > 0 and c.prior_rate > 0]
    if not usable:
        return K_HIGH
    step = math.log(K_HIGH / K_LOW) / (K_STEPS - 1)
    grid = [K_LOW * math.exp(i * step) for i in range(K_STEPS - 1)] + [K_HIGH]
    scores = [_log_likelihood(usable, k) for k in grid]
    best = max(range(K_STEPS), key=lambda i: (scores[i], i))  # a tie goes to more pooling
    return grid[best]


@dataclass(frozen=True)
class Estimate:
    """A group's rate, and its count over future time, with a range."""

    rate: float  # actions per employee-year
    expected: float
    low: int
    high: int
    #: The share of the rate that comes from the group's own record; the rest comes from
    #: the level above.
    own_share: float


def estimate(
    actions: int, years: float, prior_rate: float, k: float, future_years: float, level: float
) -> Estimate:
    """The pooled rate and the count expected over `future_years`, with the central range
    holding `level` of the probability."""
    shape = k * prior_rate + actions
    scale = k + years
    rate = shape / scale if scale > 0 else 0.0
    own = years / scale if scale > 0 else 0.0
    expected = rate * future_years
    low, high = negative_binomial_range(shape, scale / (scale + future_years), level)
    return Estimate(rate, expected, low, high, own)


def negative_binomial_range(shape: float, p: float, level: float) -> tuple[int, int]:
    """The central range of a negative binomial count with this shape and success
    probability: the counts at (1 - level) / 2 and 1 - (1 - level) / 2 of the way up."""
    if shape <= 0 or p >= 1:
        return 0, 0
    tail = (1 - level) / 2
    low_at, high_at = tail, 1 - tail
    probability = math.exp(shape * math.log(p))  # the chance of none
    cumulative, count, low = probability, 0, None
    while True:
        if low is None and cumulative >= low_at - 1e-12:
            low = count
        if cumulative >= high_at - 1e-12:
            return low, count
        probability *= (shape + count) / (count + 1) * (1 - p)
        count += 1
        cumulative += probability
        if count > 1_000_000:  # not reached on any real group; a guard, not a rule
            return low or 0, count


def poisson_deviance(actual: int, expected: float) -> float:
    """How far a prediction was from what happened, the usual measure for counts: zero when
    exact, larger the further off. A prediction of none when some happened is infinitely
    wrong, so a floor keeps that finite and very large."""
    expected = max(expected, 1e-9)
    if actual == 0:
        return 2 * expected
    return 2 * (actual * math.log(actual / expected) - (actual - expected))
