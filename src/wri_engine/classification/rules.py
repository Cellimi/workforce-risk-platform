"""The keyword rules: the first proposer, and the baseline a trained model has to beat.

A rule is a word or phrase listed under a misconduct category and subtype in
`config/classifier_keywords.yaml`. Each category scores how many of its phrases the text
contains; the highest-scoring one is proposed, with the phrases that matched as its
evidence, and every other category that matched is offered as a secondary charge. Text that
matches nothing, or matches the theft and ethics phrases at least as strongly as any
category, reads as **none of the twelve**, and the record is costed as "Unclassified".

The rules need no training and can be read by anyone, which is why they come first. They
are also easily fooled by a misspelling or a phrase nobody listed, which is why a model
trained on the client's own records replaces them once it proves better on records it did
not see (`model.py`, `evaluate.py`).

What becomes of the code is decided in the intake adapter: it is the record's code unless a
person has corrected it (`review.py`).
"""

from __future__ import annotations

import functools
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from wri_engine.classification.text import normalize
from wri_engine.orgconfig import OrgConfig, default_org_config
from wri_engine.paths import CONFIG_DIR

KEYWORDS_FILE = CONFIG_DIR / "classifier_keywords.yaml"

#: The classifier's own label for text that fits none of the twelve. Such a record is costed
#: under "Unclassified" (`intake.UNCLASSIFIED`), never forced into one of the twelve.
NEEDS_REVIEW = "needs_review"
RULES = "keyword_rules"


@dataclass(frozen=True)
class Proposal:
    """What a proposer suggests for one record, and on what words."""

    category: str  # a category id, or NEEDS_REVIEW
    subtype: str | None
    #: 0 to 1. For the rules, the proposed category's share of every phrase that matched;
    #: for a trained model, its probability. The queue shows the lowest first.
    score: float
    evidence: tuple[str, ...]
    secondary: tuple[str, ...] = ()
    proposer: str = RULES
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "category": self.category,
            "subtype": self.subtype,
            "score": self.score,
            "evidence": list(self.evidence),
            "secondary": list(self.secondary),
            "proposer": self.proposer,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class Keywords:
    abbreviations: dict[str, str]
    #: category -> subtype -> normalized phrases
    phrases: dict[str, dict[str, tuple[str, ...]]] = field(default_factory=dict)


@functools.lru_cache(maxsize=4)
def load_keywords(path: Path | None = None, org: OrgConfig | None = None) -> Keywords:
    """Read the rules. A category or subtype that is not in the taxonomy is an error."""
    path = Path(path or KEYWORDS_FILE)
    raw = yaml.safe_load(path.read_text()) or {}
    abbreviations = {str(k).lower(): str(v).lower() for k, v in raw["abbreviations"].items()}
    taxonomy = (org or default_org_config()).misconduct_categories
    phrases: dict[str, dict[str, tuple[str, ...]]] = {}
    for category, subtypes in raw["keywords"].items():
        if category != NEEDS_REVIEW and category not in taxonomy:
            raise ValueError(f"{path.name}: {category!r} is not a misconduct category")
        for subtype, listed in subtypes.items():
            if category != NEEDS_REVIEW and subtype not in taxonomy[category].subtypes:
                raise ValueError(f"{path.name}: {subtype!r} is not a subtype of {category}")
            normalized = tuple(dict.fromkeys(normalize(str(p), {}) for p in listed))
            phrases.setdefault(category, {})[subtype] = normalized
    return Keywords(abbreviations, phrases)


def _matches(padded: str, phrases: tuple[str, ...]) -> list[str]:
    return [p for p in phrases if f" {p} " in padded]


class KeywordRules:
    """Propose a code from the phrases a text contains."""

    proposer_id = RULES

    def __init__(self, keywords: Keywords | None = None):
        self.keywords = keywords or load_keywords()

    def matches(self, text: str) -> dict[str, dict[str, list[str]]]:
        """category -> subtype -> the phrases of it the text contains."""
        padded = f" {normalize(text, self.keywords.abbreviations)} "
        found: dict[str, dict[str, list[str]]] = {}
        for category, subtypes in self.keywords.phrases.items():
            for subtype, phrases in subtypes.items():
                hit = _matches(padded, phrases)
                if hit:
                    found.setdefault(category, {})[subtype] = hit
        return found

    def secondary(self, text: str, primary: str) -> tuple[str, ...]:
        """Every other category the text mentions: the other charges in a note."""
        return tuple(sorted(c for c in self.matches(text) if c not in (primary, NEEDS_REVIEW)))

    def subtype(self, text: str, category: str) -> str | None:
        """The subtype of `category` whose phrases the text matches most, if any."""
        by_subtype = self.matches(text).get(category, {})
        if not by_subtype:
            return None
        return max(by_subtype, key=lambda s: (len(by_subtype[s]), -_order(self, category, s)))

    def propose(self, text: str, exclude: frozenset[str] = frozenset()) -> Proposal:
        """The category the most listed phrases point to. `exclude` names categories this
        record cannot be (use of force, for someone who is not sworn)."""
        found = {c: s for c, s in self.matches(text).items() if c not in exclude}
        if not found:
            return Proposal(
                NEEDS_REVIEW, None, 0.0, (), (), RULES, "No listed phrase matched the text."
            )
        counts = {c: sum(len(v) for v in s.values()) for c, s in found.items()}
        total = sum(counts.values())
        # Highest count first; a tie goes to the category listed first in the rules file,
        # so the same text always gets the same proposal.
        order = list(self.keywords.phrases)
        best = max(counts, key=lambda c: (counts[c], -order.index(c)))
        if counts.get(NEEDS_REVIEW, 0) >= counts[best]:
            best = NEEDS_REVIEW
        evidence = tuple(p for s in found[best].values() for p in s)
        if best == NEEDS_REVIEW:
            return Proposal(
                NEEDS_REVIEW,
                None,
                round(counts[best] / total, 4),
                evidence,
                self.secondary(text, best),
                RULES,
                "The text reads like theft or an ethics matter, which none of the twelve "
                "categories fits.",
            )
        return Proposal(
            best,
            self.subtype(text, best),
            round(counts[best] / total, 4),
            evidence,
            self.secondary(text, best),
            RULES,
            f"{counts[best]} of the {total} listed phrases found point to this category.",
        )


def _order(rules: KeywordRules, category: str, subtype: str) -> int:
    return list(rules.keywords.phrases[category]).index(subtype)
