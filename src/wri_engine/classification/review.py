"""The review queue: a person approves every proposed code, until a category earns its way out.

**What is decided here.** For each record the classifier proposed a code for:

1. **A code the client's own mapping gives beats the model.** Those records never reach the
   classifier at all (see the intake adapter).
2. **"Needs review" always goes to a person**, who chooses the code.
3. **The categories in `classifier_always_review_categories`** (drug and alcohol, use of
   force, harassment or workplace violence) always go to a person.
4. **Any other category goes to a person until it has met the auto-accept bar for this
   client**: of the codes this same proposer offered for it that a person then reviewed,
   at least `classifier_auto_accept_min_precision` were right, on at least
   `classifier_auto_accept_min_examples` of them. Only reviewed codes count; codes accepted
   without review never count towards the bar. A retrained model starts its record again,
   because the old one's record says nothing about it.
5. Everything else waits in the queue, **lowest confidence first**.

**What is kept, and where.** One file per engagement, in its own folder:

    <data>/engagements/<engagement id>/classification/decisions.jsonl

Each line is one decision: the record, the proposal (its code, score, the words it rested
on and which proposer made it), the code chosen, who chose it and when, and a fingerprint
of the words it was decided on. The proposal's evidence is words from the client's
records, so it is kept with the client's files and never in the database (rule 12), and
shown only to roles that see records. The file is only ever added to: a changed decision is
a new line, and the latest one counts (rule 15). A decision applies only while the words it
was made on are unchanged; new words for the same record send it back to the queue.

**What a decision does.** Only the chosen code enters the discipline record, and so the
cost baseline. Until a record has one, it is set aside from the baseline and reported,
never costed under a guessed code (rule 13). A case with several charges keeps one primary
category for costing, so no dollar is counted twice; the other charges are kept here as
secondary codes.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from wri_engine.classification.rules import NEEDS_REVIEW, Proposal
from wri_engine.model_settings import (
    ALWAYS_REVIEW,
    AUTO_ACCEPT_MIN_EXAMPLES,
    AUTO_ACCEPT_MIN_PRECISION,
    ModelSettings,
)

FILE_NAME = "decisions.jsonl"
APPROVED, CORRECTED, AUTO_ACCEPTED = "approved", "corrected", "auto_accepted"
REVIEWED = (APPROVED, CORRECTED)
AUTO_ACCEPT_BY = "auto-accept"


@dataclass(frozen=True)
class Decision:
    action_id: str
    text_fingerprint: str
    proposal: dict
    category: str
    subtype: str | None
    secondary: tuple[str, ...]
    how: str  # approved, corrected or auto_accepted
    decided_by: str
    decided_at: str
    #: A category the client uses that is not one of the twelve, chosen by the reviewer
    #: (theft, say). It is kept as the client's own category, as an unmapped code is.
    custom: bool = False

    @property
    def proposer(self) -> str:
        return self.proposal.get("proposer", "")

    def as_line(self) -> dict:
        return {
            "action_id": self.action_id,
            "text_fingerprint": self.text_fingerprint,
            "proposal": self.proposal,
            "category": self.category,
            "subtype": self.subtype,
            "secondary": list(self.secondary),
            "how": self.how,
            "decided_by": self.decided_by,
            "decided_at": self.decided_at,
            "custom": self.custom,
        }

    @classmethod
    def from_line(cls, line: dict) -> Decision:
        return cls(
            action_id=str(line["action_id"]),
            text_fingerprint=str(line["text_fingerprint"]),
            proposal=dict(line.get("proposal") or {}),
            category=str(line["category"]),
            subtype=line.get("subtype"),
            secondary=tuple(line.get("secondary") or ()),
            how=str(line["how"]),
            decided_by=str(line["decided_by"]),
            decided_at=str(line["decided_at"]),
            custom=bool(line.get("custom", False)),
        )


class DecisionBook:
    """An engagement's decisions. On disk when given a folder; in memory otherwise, as the
    synthetic walkthrough is."""

    def __init__(self, folder: Path | None = None) -> None:
        self.path = Path(folder) / FILE_NAME if folder else None
        self._memory: list[dict] = []
        self._lock = threading.Lock()

    def _lines(self) -> list[dict]:
        if self.path is None:
            return list(self._memory)
        if not self.path.exists():
            return []
        lines = []
        for raw in self.path.read_text(encoding="utf-8").splitlines():
            try:
                line = json.loads(raw)
            except json.JSONDecodeError:
                continue  # half-written when the machine stopped; it was never confirmed
            if isinstance(line, dict) and "action_id" in line:
                lines.append(line)
        return lines

    def everything(self) -> list[Decision]:
        """Every decision ever made, oldest first."""
        with self._lock:
            return [Decision.from_line(line) for line in self._lines()]

    def latest(self) -> dict[str, Decision]:
        """The decision that counts for each record: its latest."""
        return {d.action_id: d for d in self.everything()}

    def add(self, decisions: list[Decision]) -> None:
        """Add decisions. They are on disk before this returns."""
        with self._lock:
            lines = [d.as_line() for d in decisions]
            if self.path is None:
                self._memory += lines
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as handle:
                for line in lines:
                    handle.write(json.dumps(line, ensure_ascii=False, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())


# ---------------------------------------------------------------------------
# the auto-accept bar
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Standing:
    """How well a proposer's codes for one category have held up under review, for this
    client, and whether that category may now skip review."""

    category: str
    reviewed: int
    correct: int
    auto_accept: bool
    reason: str

    @property
    def precision(self) -> float | None:
        return self.correct / self.reviewed if self.reviewed else None

    def as_dict(self) -> dict:
        return {
            "category": self.category,
            "reviewed": self.reviewed,
            "correct": self.correct,
            "precision": None if self.precision is None else round(self.precision, 4),
            "auto_accept": self.auto_accept,
            "reason": self.reason,
        }


def standings(
    decisions: list[Decision], proposer: str, categories: list[str], settings: ModelSettings
) -> dict[str, Standing]:
    """Each category's record under review, for codes `proposer` offered. Every decision
    ever made counts, not only the latest per record: each was a person checking a code."""
    bar = settings.value(AUTO_ACCEPT_MIN_PRECISION)
    needed = settings.whole(AUTO_ACCEPT_MIN_EXAMPLES)
    always = set(settings.categories(ALWAYS_REVIEW))
    out = {}
    for category in categories:
        checked = [
            d
            for d in decisions
            if d.how in REVIEWED
            and d.proposer == proposer
            and d.proposal.get("category") == category
        ]
        correct = sum(d.category == category for d in checked)
        if category == NEEDS_REVIEW:
            ok, reason = False, "Text that fits no category always goes to a person."
        elif category in always:
            ok, reason = False, (f"This category always goes to a person ({ALWAYS_REVIEW}).")
        elif len(checked) < needed:
            ok, reason = (
                False,
                (
                    f"{len(checked)} of the {needed} reviewed codes needed before this category "
                    f"may skip review ({AUTO_ACCEPT_MIN_EXAMPLES})."
                ),
            )
        elif Decimal(correct) / Decimal(len(checked)) < bar:
            ok, reason = (
                False,
                (
                    f"{correct} of {len(checked)} reviewed codes were right, below the "
                    f"{bar:.0%} needed ({AUTO_ACCEPT_MIN_PRECISION})."
                ),
            )
        else:
            ok, reason = (
                True,
                (
                    f"{correct} of {len(checked)} reviewed codes were right, at least the "
                    f"{bar:.0%} needed on at least {needed}: codes in this category are "
                    f"accepted without review for this client."
                ),
            )
        out[category] = Standing(category, len(checked), correct, ok, reason)
    return out


def auto_decision(
    action_id: str,
    fingerprint: str,
    proposal: Proposal,
    standing: Standing | None,
    decided_at: str,
) -> Decision | None:
    """A decision made without a person, if and only if the category has met the bar."""
    if standing is None or not standing.auto_accept or proposal.category == NEEDS_REVIEW:
        return None
    return Decision(
        action_id=action_id,
        text_fingerprint=fingerprint,
        proposal=proposal.as_dict(),
        category=proposal.category,
        subtype=proposal.subtype,
        secondary=proposal.secondary,
        how=AUTO_ACCEPTED,
        decided_by=AUTO_ACCEPT_BY,
        decided_at=decided_at,
    )
