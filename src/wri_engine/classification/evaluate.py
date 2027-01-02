"""Whether a trained model is better than the keyword rules, measured per category.

**The test.** Records are split, by a seeded draw, into those the model learns from and a
held-out share it never sees (`classifier_holdout_share` in `config/models.yaml`). Both the
rules and the model then propose a code for every held-out record, and each is scored
against the code the record really has.

**Per category, not overall.** Attendance and tardiness make up most discipline records,
so a proposer could look accurate overall while missing every rare category. Each category
gets its own **precision** (of the codes proposed for it, the share that were right) and
**recall** (of the records that have it, the share it was proposed for). They are combined
as the average over categories of their F1 (the harmonic mean of the two), with every
category counting the same however rare. "Needs review" is scored like a category, because
sending a theft case there is the right answer.

**Beating the rules** means a higher average F1 than the rules on the same held-out
records. A model that does not is kept, with its results, but not used.

What this proves on synthetic records is that the pipeline works, not that it is accurate
on a real client's records: generated notes are phrased by templates, and both proposers
find them easier than real ones. The owner's spec asks for about 200 examples he writes or
edits to be held out; `python -m wri_engine.classification.evaluate --held-out FILE` scores
against such a file, once there is one.
"""

from __future__ import annotations

import argparse
import csv
import random
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from wri_engine.classification.model import Example, TrainedModel, train
from wri_engine.classification.rules import NEEDS_REVIEW, KeywordRules


@dataclass(frozen=True)
class CategoryScore:
    category: str
    support: int  # held-out records that have it
    proposed: int  # held-out records it was proposed for
    correct: int

    @property
    def precision(self) -> float:
        return self.correct / self.proposed if self.proposed else 0.0

    @property
    def recall(self) -> float:
        return self.correct / self.support if self.support else 0.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if p + r else 0.0

    def as_dict(self) -> dict:
        return {
            "category": self.category,
            "support": self.support,
            "proposed": self.proposed,
            "correct": self.correct,
            "precision": round(self.precision, 4),
            "recall": round(self.recall, 4),
            "f1": round(self.f1, 4),
        }


@dataclass(frozen=True)
class Scores:
    by_category: tuple[CategoryScore, ...]
    records: int
    correct: int

    @property
    def macro_f1(self) -> float:
        present = [c for c in self.by_category if c.support]
        return sum(c.f1 for c in present) / len(present) if present else 0.0

    @property
    def accuracy(self) -> float:
        return self.correct / self.records if self.records else 0.0

    def as_dict(self) -> dict:
        return {
            "records": self.records,
            "accuracy": round(self.accuracy, 4),
            "macro_f1": round(self.macro_f1, 4),
            "by_category": [c.as_dict() for c in self.by_category],
        }


def score(truth: list[str], proposed: list[str]) -> Scores:
    categories = sorted(set(truth) | set(proposed))
    return Scores(
        tuple(
            CategoryScore(
                c,
                sum(t == c for t in truth),
                sum(p == c for p in proposed),
                sum(t == p == c for t, p in zip(truth, proposed, strict=True)),
            )
            for c in categories
        ),
        len(truth),
        sum(t == p for t, p in zip(truth, proposed, strict=True)),
    )


def split(examples: list[Example], share: float, seed: int) -> tuple[list, list]:
    """A seeded split, category by category, so a rare category is held out too. A category
    with a single example stays in training."""
    rng = random.Random(seed)
    by_category: dict[str, list[Example]] = {}
    for example in sorted(examples, key=lambda e: (e.category, e.text)):
        by_category.setdefault(example.category, []).append(example)
    learn, held = [], []
    for category in sorted(by_category):
        group = by_category[category]
        rng.shuffle(group)
        n = round(len(group) * share) if len(group) > 1 else 0
        n = max(n, 1) if len(group) > 1 else 0
        held += group[:n]
        learn += group[n:]
    return learn, held


@dataclass(frozen=True)
class Comparison:
    rules: Scores
    model: Scores
    trained: TrainedModel
    held_out: int

    @property
    def model_beats_rules(self) -> bool:
        return self.model.macro_f1 > self.rules.macro_f1

    def as_dict(self) -> dict:
        return {
            "held_out_records": self.held_out,
            "rules": self.rules.as_dict(),
            "model": self.model.as_dict(),
            "model_beats_rules": self.model_beats_rules,
        }


def compare(
    learn: list[Example],
    held_out: list[Example],
    *,
    seed: int,
    trained_on: str,
    rules: KeywordRules | None = None,
) -> Comparison:
    """Train on `learn`, then score the rules and the model on `held_out`."""
    rules = rules or KeywordRules()
    model = train(learn, seed=seed, trained_on=trained_on, rules=rules)
    truth = [e.category for e in held_out]
    result = Comparison(
        rules=score(truth, [rules.propose(e.text).category for e in held_out]),
        model=score(truth, [model.propose(e.text, rules).category for e in held_out]),
        trained=model,
        held_out=len(held_out),
    )
    model.meta["test"] = result.as_dict()
    model.meta["adopted"] = result.model_beats_rules
    return result


# ---------------------------------------------------------------------------
# synthetic records and the command line
# ---------------------------------------------------------------------------
def synthetic_examples(directory: Path) -> list[Example]:
    """The generator's case notes (`--narratives`) and the answer for each."""
    directory = Path(directory)
    with open(directory / "hr_disc_actn.csv", newline="") as fh:
        notes = {r["ACTN_NBR"]: r["CHRG_NARR"] for r in csv.DictReader(fh)}
    with open(directory / "truth" / "narratives.csv", newline="") as fh:
        answers = {r["ACTN_NBR"]: r["expected_category"] for r in csv.DictReader(fh)}
    return [Example(notes[a], answers[a], "synthetic") for a in sorted(notes) if notes[a]]


def read_examples(path: Path) -> list[Example]:
    """A held-out file: a CSV with `text` and `category` columns. A category that is not in
    the taxonomy is kept as written; "needs_review" marks text that fits none."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        return [
            Example(r["text"], r["category"].strip() or NEEDS_REVIEW, "held_out")
            for r in csv.DictReader(fh)
            if r.get("text", "").strip()
        ]


def _table(comparison: Comparison) -> str:
    rules = {c.category: c for c in comparison.rules.by_category}
    model = {c.category: c for c in comparison.model.by_category}
    lines = [
        f"{'category':<22}{'records':>8}  {'rules P':>8}{'rules R':>8}  "
        f"{'model P':>8}{'model R':>8}"
    ]
    for category in sorted(set(rules) | set(model)):
        r, m = rules.get(category), model.get(category)
        support = (r or m).support
        lines.append(
            f"{category:<22}{support:>8}  {r.precision if r else 0:>8.2f}"
            f"{r.recall if r else 0:>8.2f}  {m.precision if m else 0:>8.2f}"
            f"{m.recall if m else 0:>8.2f}"
        )
    lines.append(
        f"{'average F1 over categories':<40}rules {comparison.rules.macro_f1:.3f}   "
        f"model {comparison.model.macro_f1:.3f}"
    )
    lines.append(
        "The trained model beats the rules."
        if comparison.model_beats_rules
        else "The trained model does NOT beat the rules: it would not be used."
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Train the classifier on one synthetic dataset's case notes and score it, beside "
            "the keyword rules, on records it never saw. Synthetic results show the pipeline "
            "works, not that it is accurate on real records."
        )
    )
    parser.add_argument(
        "--train-seeds",
        default="20260917,101,202",
        help="the synthetic datasets to learn from (default: three, about 1,560 notes)",
    )
    parser.add_argument("--test-seed", type=int, default=7)
    parser.add_argument("--held-out", type=Path, help="score on this CSV (text, category) instead")
    args = parser.parse_args(argv)

    from wri_engine.generator.generate import generate

    seeds = [int(s) for s in args.train_seeds.split(",")]
    with tempfile.TemporaryDirectory() as tmp:
        learn = []
        for seed in seeds:
            generate(seed=seed, narratives=True).write(Path(tmp) / f"learn{seed}")
            learn += synthetic_examples(Path(tmp) / f"learn{seed}")
        if args.held_out:
            held = read_examples(args.held_out)
            source = str(args.held_out)
        else:
            test_dir = Path(tmp) / "test"
            generate(seed=args.test_seed, narratives=True).write(test_dir)
            held = synthetic_examples(test_dir)
            source = f"the synthetic dataset for seed {args.test_seed}"
    result = compare(learn, held, seed=seeds[0], trained_on="synthetic")
    print(
        f"Trained on {len(learn)} case notes (seeds {args.train_seeds}); "
        f"scored on {len(held)} from {source}.\n"
    )
    print(_table(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
