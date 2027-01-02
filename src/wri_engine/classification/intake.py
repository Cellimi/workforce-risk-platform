"""The classifier at intake: which records it reads, and the code it gives each.

**Which records.** A discipline record goes to the classifier only when the client's
export says what happened in words (a mapped `narrative` column, or a decision letter in
the engagement's `letters/` folder) **and** its misconduct code does not already translate
to one of the twelve categories. A code the mapping gives always wins (the owner's spec).
An export with no words mapped loads exactly as it did before the classifier existed.

**What codes it, and what the code does.** The keyword rules, until a model trained on this
client's own coded records has beaten them on records it did not see (`evaluate.py`); the
latest model that did is used, and one that did not is kept with its results and never
used. **Its code is the record's code, and the action is costed under it at once** (the
owner's decision of 2027-01-02): no person has to approve it. A person may check and
correct any of them (`review.py`), and a correction wins from then on.

**Text that fits none of the twelve** (theft, say) is costed under **Unclassified**, a
category of its own, never forced into one of the twelve. So is a record whose only words
were in a letter that could not be read. Nothing is left out of the figures for want of a
code, and the intake report says how many actions were coded each way.

**What each record shows whoever checks it.** The code, its subtype and score, the words it
rested on, any secondary charges, the export's own dates and penalty, and what each letter
states (charge, dates, penalty, days), each beside the words it was read from.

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
from wri_engine.classification.rules import NEEDS_REVIEW, KeywordRules, Proposal
from wri_engine.classification.text import READABLE_SUFFIXES, Extracted, extract
from wri_engine.model_settings import HOLDOUT_SHARE, MIN_TRAINING_EXAMPLES, ModelSettings

LETTERS_DIR = "letters"
#: Where a record goes when its words fit none of the twelve categories: a category of its
#: own, costed and counted like any other, so no cost is dropped for want of a code.
UNCLASSIFIED = "unclassified"
UNCLASSIFIED_LABEL = "Unclassified"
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

    def propose(self, case: CaseText, exclude: frozenset[str] = frozenset()) -> Proposal:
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
            return self.model.propose(text, self.rules, exclude)
        return self.rules.propose(text, exclude)

    def describe(self) -> dict:
        if self.model is None:
            return {
                "proposer": self.id,
                "kind": "keyword rules",
                "note": "The keyword rules code the records until a model trained on this "
                "client's own coded records beats them on records it did not see.",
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
            f"go on coding the records."
        )
    learn, held = split(examples, float(settings.value(HOLDOUT_SHARE)), seed)
    result = compare(learn, held, seed=seed, trained_on=trained_on, rules=rules)
    result.trained.meta["holdout_share"] = str(settings.value(HOLDOUT_SHARE))
    result.trained.meta["unreviewed_settings"] = [
        s for s in settings.unreviewed if s.startswith("classifier_")
    ]
    return result


# ---------------------------------------------------------------------------
# what the machine coded
# ---------------------------------------------------------------------------
def assigned(proposal: Proposal) -> str:
    """The category an action is costed under: the proposal's, or Unclassified."""
    return UNCLASSIFIED if proposal.category == NEEDS_REVIEW else proposal.category


@dataclass(frozen=True)
class Coded:
    """One record the classifier coded, with what it rested on."""

    case: CaseText
    proposal: Proposal

    @property
    def category(self) -> str:
        return assigned(self.proposal)


def lowest_score_first(coded: list[Coded]) -> list[Coded]:
    """The order to check them in: the codes the classifier was least sure of first."""
    return sorted(coded, key=lambda c: (c.proposal.score, c.case.action_id))
