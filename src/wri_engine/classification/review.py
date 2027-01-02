"""A person's check of a code the classifier assigned: optional, and kept.

**No code waits for a person** (the owner's decision of 2027-01-02). The classifier codes
every record whose export gives no standard code, from the record's own words, and the
action is costed under that code at once. A person may open any of those codes on the
Check codes page and confirm or correct it; nothing requires it.

**What a person's check does.** A correction replaces the machine's code for that record
from then on, and the corrected record becomes a training example for this client's model
only. A confirmation changes nothing in the figures; it is counted, so the engagement can
see how the machine's codes held up, category by category, when someone looked.

**What is kept, and where.** One file per engagement, in its own folder:

    <data>/engagements/<engagement id>/classification/decisions.jsonl

Each line is one check: the record, what the classifier had assigned (its code, score, the
words it rested on and which proposer made it), the code the person chose, who and when,
and a fingerprint of the words it was decided on. The words are the client's, so they are
kept with the client's files and never in the database (rule 12), and shown only to roles
that see records. The file is only ever added to: a changed decision is a new line, and
the latest one counts (rule 15). A decision applies only while the words it was made on are
unchanged; new words for the same record are coded by the classifier again.

The machine's own codes are not kept here. They are worked out afresh each time the files
are read, so a model adopted later re-codes every record no person has checked.

A case with several charges keeps one primary category for costing, so no dollar is
counted twice; the other charges are kept as secondary codes.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path

FILE_NAME = "decisions.jsonl"
APPROVED, CORRECTED = "approved", "corrected"
REVIEWED = (APPROVED, CORRECTED)


@dataclass(frozen=True)
class Decision:
    action_id: str
    text_fingerprint: str
    proposal: dict
    category: str
    subtype: str | None
    secondary: tuple[str, ...]
    how: str  # approved (the machine's code confirmed) or corrected
    decided_by: str
    decided_at: str
    #: A category the client uses that is not one of the twelve, chosen by the person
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
# how the machine's codes held up when checked
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Standing:
    """Of the codes one proposer assigned in a category that a person then checked for this
    client, how many the person kept. Information only: it gates nothing."""

    category: str
    checked: int
    kept: int

    @property
    def precision(self) -> float | None:
        return self.kept / self.checked if self.checked else None

    def as_dict(self) -> dict:
        return {
            "category": self.category,
            "checked": self.checked,
            "kept": self.kept,
            "precision": None if self.precision is None else round(self.precision, 4),
        }


def standings(decisions: list[Decision], proposer: str, categories: list[str]) -> list[Standing]:
    """Each category's record under checking, for codes `proposer` assigned. Every check
    ever made counts, not only the latest per record: each was a person looking at a code.
    A retrained model starts its record again, because the old one's says nothing about it."""
    out = []
    for category in categories:
        checked = [
            d
            for d in decisions
            if d.how in REVIEWED
            and d.proposer == proposer
            and d.proposal.get("category") == category
        ]
        if checked:
            out.append(
                Standing(category, len(checked), sum(d.category == category for d in checked))
            )
    return out
