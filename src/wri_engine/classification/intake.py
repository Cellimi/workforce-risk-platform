"""The classifier between upload and commit: which records it reads, and what it proposes.

**Which records.** A discipline record goes to the classifier only when the client's
export says what happened in words (a mapped `narrative` column, or a decision letter in
the engagement's `letters/` folder) **and** its misconduct code does not already translate
to one of the twelve categories. A code the mapping gives always wins (the owner's spec).
An export with no words mapped loads exactly as it did before the classifier existed.

**What it proposes with.** The keyword rules, until a model trained on this client's own
coded records has beaten them on records it did not see (`evaluate.py`). The latest model
that did is used; one that did not is kept with its results and never used.

**What each record shows the reviewer.** The proposed category and subtype, its score, the
words it rested on, any secondary charges, the export's own dates and penalty, and what
each letter states (charge, dates, penalty, days), each beside the words it was read from.
A letter that could not be read (a scan) is listed with the reason, and the record goes to
a person to read.

Letters are matched to a record by file name (the action id, as in `A00123.pdf`) or, where
the name says nothing, by the one action id the letter's text contains. A letter that
matches no record, or several, is reported and not used.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from wri_engine.classification.evaluate import Comparison, compare, split
from wri_engine.classification.letter_facts import LetterFacts, read_letter
from wri_engine.classification.model import Example, TrainedModel
from wri_engine.classification.review import (
    Decision,
    DecisionBook,
    Standing,
    auto_decision,
    standings,
)
from wri_engine.classification.rules import NEEDS_REVIEW, KeywordRules, Proposal
from wri_engine.classification.text import READABLE_SUFFIXES, Extracted, extract
from wri_engine.model_settings import HOLDOUT_SHARE, MIN_TRAINING_EXAMPLES, ModelSettings

LETTERS_DIR = "letters"
MODELS_DIR = "models"
MAX_LETTERS = 5000


@dataclass(frozen=True)
class Letter:
    name: str
    extracted: Extracted
    facts: LetterFacts | None

    def as_dict(self) -> dict:
        return {
            "file": self.name,
            "readable": self.extracted.readable,
            "reason": self.extracted.reason,
            "facts": self.facts.as_dict() if self.facts else None,
        }


@dataclass(frozen=True)
class CaseText:
    """What one record says in words, from the export and its letters."""

    action_id: str
    raw_code: str
    narrative: str
    letters: tuple[Letter, ...] = ()
    #: The export's own incident date, decision date, penalty and days, to set beside
    #: what the letter says.
    export: dict = field(default_factory=dict)

    @property
    def text(self) -> str:
        parts = [self.narrative] + [
            lt.extracted.text for lt in self.letters if lt.extracted.readable
        ]
        return "\n".join(p for p in parts if p.strip())

    @property
    def fingerprint(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()

    @property
    def unreadable(self) -> list[str]:
        return [
            f"{lt.name}: {lt.extracted.reason}" for lt in self.letters if not lt.extracted.readable
        ]


@dataclass(frozen=True)
class LetterIntake:
    by_action: dict[str, tuple[Letter, ...]]
    unmatched: tuple[str, ...]
    ambiguous: tuple[str, ...]


def read_letters(folder: Path, action_ids: set[str]) -> LetterIntake:
    """Read every letter in `folder` and match it to a record."""
    folder = Path(folder)
    if not folder.is_dir():
        return LetterIntake({}, (), ())
    by_lower = {a.lower(): a for a in action_ids}
    found: dict[str, list[Letter]] = {}
    unmatched, ambiguous = [], []
    files = sorted(
        p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in READABLE_SUFFIXES
    )[:MAX_LETTERS]
    for path in files:
        extracted = extract(path.name, path.read_bytes())
        owner = by_lower.get(path.stem.lower())
        if owner is None and extracted.readable:
            named = {
                by_lower[m.lower()]
                for m in re.findall(r"[A-Za-z0-9][A-Za-z0-9_-]*", extracted.text)
                if m.lower() in by_lower
            }
            if len(named) > 1:
                ambiguous.append(path.name)
                continue
            owner = next(iter(named), None)
        if owner is None:
            unmatched.append(path.name)
            continue
        facts = read_letter(extracted.text) if extracted.readable else None
        found.setdefault(owner, []).append(Letter(path.name, extracted, facts))
    return LetterIntake({a: tuple(v) for a, v in found.items()}, tuple(unmatched), tuple(ambiguous))


# ---------------------------------------------------------------------------
# the proposer in use
# ---------------------------------------------------------------------------
class Proposer:
    """The keyword rules, or a trained model that beat them, behind one interface."""

    def __init__(self, rules: KeywordRules, model: TrainedModel | None = None):
        self.rules = rules
        self.model = model

    @property
    def id(self) -> str:
        return self.model.proposer_id if self.model else self.rules.proposer_id

    def propose(self, case: CaseText) -> Proposal:
        text = case.text
        if not text.strip():
            return Proposal(
                NEEDS_REVIEW,
                None,
                0.0,
                (),
                (),
                self.id,
                "There are no words to read: " + "; ".join(case.unreadable)
                if case.unreadable
                else "There are no words to read.",
            )
        if self.model is not None:
            return self.model.propose(text, self.rules)
        return self.rules.propose(text)

    def describe(self) -> dict:
        if self.model is None:
            return {
                "proposer": self.id,
                "kind": "keyword rules",
                "note": "The keyword rules propose until a model trained on this client's "
                "own coded records beats them on records it did not see.",
            }
        meta = self.model.meta
        return {
            "proposer": self.id,
            "kind": "trained model (TF-IDF with logistic regression)",
            "trained_on": meta.get("trained_on"),
            "examples": meta.get("examples"),
            "data_fingerprint": meta.get("data_fingerprint"),
            "engine_version": meta.get("engine_version"),
            "test": meta.get("test"),
        }


def models_in(folder: Path | None) -> list[TrainedModel]:
    if folder is None or not (Path(folder) / MODELS_DIR).is_dir():
        return []
    out = []
    for path in sorted((Path(folder) / MODELS_DIR).glob("*.json")):
        try:
            out.append(TrainedModel.from_json(path.read_text()))
        except (ValueError, KeyError):
            continue  # not a model this version reads; it is left where it is
    return out


def current_proposer(folder: Path | None, rules: KeywordRules | None = None) -> Proposer:
    rules = rules or KeywordRules()
    adopted = [m for m in models_in(folder) if m.meta.get("adopted")]
    return Proposer(rules, adopted[-1] if adopted else None)


def keep_model(folder: Path, model: TrainedModel) -> Path:
    """Save a trained model beside the client's files. A new file each time; none is ever
    replaced, so the engagement keeps every model it trained and how each one tested."""
    directory = Path(folder) / MODELS_DIR
    directory.mkdir(parents=True, exist_ok=True)
    stem = f"{model.meta['trained_on']}-{model.meta['data_fingerprint'][:12]}"
    path, n = directory / f"{stem}.json", 1
    while path.exists():
        n += 1
        path = directory / f"{stem}-{n}.json"
    path.write_text(model.to_json())
    return path


def train_for_client(
    examples: list[Example],
    settings: ModelSettings,
    *,
    seed: int,
    trained_on: str,
    rules: KeywordRules | None = None,
) -> Comparison:
    """Train on this client's coded records and test against the rules on a held-out
    share. Refused below the minimum number of examples."""
    needed = settings.whole(MIN_TRAINING_EXAMPLES)
    if len(examples) < needed:
        raise ValueError(
            f"{len(examples)} coded records with words to learn from; at least {needed} are "
            f"needed before a model is trained ({MIN_TRAINING_EXAMPLES}). The keyword rules "
            f"go on proposing."
        )
    learn, held = split(examples, float(settings.value(HOLDOUT_SHARE)), seed)
    result = compare(learn, held, seed=seed, trained_on=trained_on, rules=rules)
    result.trained.meta["holdout_share"] = str(settings.value(HOLDOUT_SHARE))
    result.trained.meta["unreviewed_settings"] = [
        s for s in settings.unreviewed if s.startswith("classifier_")
    ]
    return result


# ---------------------------------------------------------------------------
# proposals and the queue
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class QueueItem:
    case: CaseText
    proposal: Proposal
    why: str


@dataclass(frozen=True)
class Proposals:
    queue: tuple[QueueItem, ...]
    auto: tuple[Decision, ...]
    standings: dict[str, Standing]
    proposer: dict


def propose(
    cases: list[CaseText],
    proposer: Proposer,
    book: DecisionBook,
    settings: ModelSettings,
    categories: list[str],
    decided_at: str,
) -> Proposals:
    """Propose a code for each record still waiting. Records whose category has met the
    auto-accept bar come back as decisions; every other record goes to the queue."""
    everything = book.everything()
    table = standings(everything, proposer.id, [*categories, NEEDS_REVIEW], settings)
    queue, auto = [], []
    for case in cases:
        proposal = proposer.propose(case)
        decision = (
            None
            if case.unreadable
            else auto_decision(
                case.action_id, case.fingerprint, proposal, table.get(proposal.category), decided_at
            )
        )
        if decision is not None:
            auto.append(decision)
            continue
        standing = table.get(proposal.category)
        why = (
            "A letter for this record could not be read, so a person reads it."
            if case.unreadable
            else standing.reason
            if standing
            else "This category has no record under review yet."
        )
        queue.append(QueueItem(case, proposal, why))
    queue.sort(key=lambda q: (q.proposal.score, q.case.action_id))
    return Proposals(tuple(queue), tuple(auto), table, proposer.describe())
