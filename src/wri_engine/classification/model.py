"""The trained classifier: word weights learned from a client's own coded records.

**What it is.** The text is turned into its words and pairs of words (after the same
clean-up the keyword rules use), each weighted by how telling it is across the client's
records (TF-IDF). A logistic regression learns, for each category, how much each word
counts for or against it. The category with the highest probability is proposed, and the
words that pushed it highest are shown as the evidence, so anyone checking can see why.

**What it learns from.** Only that client's records: rows whose code the client's own
mapping gives, and codes a person has confirmed or corrected. Never its own codes, which
would only teach it what it already thinks. One client's corrections never train another's
model.

**When it is used.** Only once it has beaten the keyword rules on that client's records it
did not see in training (`evaluate.py`). Until then the keyword rules code the records.

**How it is kept.** As plain data (the vocabulary, the word weights and the category
weights) in a JSON file in the engagement's folder, with its version, the day it was
trained, a fingerprint of the records it learned from and its test results. Reading it back
runs no code from the file, and the same records and seed give the same file.

Its settings below are part of the model's definition, recorded in every saved model; the
thresholds that decide whether a model is used or a code skips review are in
`config/models.yaml`.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter
from dataclasses import dataclass, field

from wri_engine import __version__
from wri_engine.classification.rules import NEEDS_REVIEW, KeywordRules, Proposal
from wri_engine.classification.text import words

MODEL_FORMAT = 1
KIND = "tfidf_logistic_regression"
#: Recorded in every saved model. Words and pairs of words; words seen once are kept (a
#: client's rare category may have few examples); sublinear term weights; every category
#: weighted equally however rare, so the rare categories are not drowned by attendance and
#: tardiness. The regularization strength was chosen on synthetic datasets (seeds 11 and
#: 2027) that the acceptance test never uses; character fragments were tried and gave
#: no reliable gain, at the cost of evidence a reader cannot follow.
HYPERPARAMETERS = {
    "ngram_range": [1, 2],
    "min_df": 1,
    "sublinear_tf": True,
    "alpha": 0.1,
    "class_weight": "balanced",
    "max_iter": 5000,
    "solver": "lbfgs",
}
EVIDENCE_WORDS = 5


@dataclass(frozen=True)
class Example:
    """One record to learn from or test on: its words and the code it should get."""

    text: str
    category: str
    source: str = ""  # "client_code", "review" or "synthetic"


def fingerprint(examples: list[Example]) -> str:
    """The same records, in any order, give the same fingerprint."""
    lines = sorted(f"{e.category}\t{e.text}" for e in examples)
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def _terms(tokens: list[str]) -> list[str]:
    low, high = HYPERPARAMETERS["ngram_range"]
    out = []
    for n in range(low, high + 1):
        out += [" ".join(tokens[i : i + n]) for i in range(len(tokens) - n + 1)]
    return out


@dataclass
class TrainedModel:
    classes: list[str]
    vocabulary: list[str]
    idf: list[float]
    coef: list[list[float]]
    intercept: list[float]
    abbreviations: dict[str, str]
    meta: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._index = {term: i for i, term in enumerate(self.vocabulary)}

    @property
    def proposer_id(self) -> str:
        return f"model:{self.meta.get('data_fingerprint', '')[:12]}"

    # -- reading ---------------------------------------------------------------
    def _vector(self, text: str) -> dict[int, float]:
        counts = Counter(t for t in _terms(words(text, self.abbreviations)) if t in self._index)
        weights = {
            self._index[t]: (1 + math.log(n)) * self.idf[self._index[t]] for t, n in counts.items()
        }
        norm = math.sqrt(sum(v * v for v in weights.values()))
        return {i: v / norm for i, v in weights.items()} if norm else {}

    def probabilities(self, text: str) -> dict[str, float]:
        vector = self._vector(text)
        scores = [
            b + sum(row[i] * v for i, v in vector.items())
            for row, b in zip(self.coef, self.intercept, strict=True)
        ]
        top = max(scores)
        exp = [math.exp(s - top) for s in scores]
        total = sum(exp)
        return {c: e / total for c, e in zip(self.classes, exp, strict=True)}

    def propose(
        self, text: str, rules: KeywordRules | None = None, exclude: frozenset[str] = frozenset()
    ) -> Proposal:
        """The most probable category, leaving out any in `exclude` (categories this record
        cannot be: use of force, for someone who is not sworn)."""
        vector = self._vector(text)
        if not vector:
            return Proposal(
                NEEDS_REVIEW,
                None,
                0.0,
                (),
                (),
                self.proposer_id,
                "None of the words in the text were seen in training.",
            )
        probabilities = self.probabilities(text)
        allowed = [c for c in self.classes if c not in exclude]
        if not allowed:
            return Proposal(NEEDS_REVIEW, None, 0.0, (), (), self.proposer_id, "No category fits.")
        best = max(allowed, key=lambda c: (probabilities[c], -self.classes.index(c)))
        row = self.coef[self.classes.index(best)]
        pushing = sorted(
            ((v * row[i], self.vocabulary[i]) for i, v in vector.items() if v * row[i] > 0),
            key=lambda x: (-x[0], x[1]),
        )
        evidence = tuple(term for _, term in pushing[:EVIDENCE_WORDS])
        rules = rules or KeywordRules()
        score = round(probabilities[best], 4)
        if best == NEEDS_REVIEW:
            reason = "The model reads it as a case none of the twelve categories fits."
        else:
            reason = f"The model gives this category a {score:.0%} probability."
        return Proposal(
            best,
            None if best == NEEDS_REVIEW else rules.subtype(text, best),
            score,
            evidence,
            rules.secondary(text, best),
            self.proposer_id,
            reason,
        )

    # -- keeping ---------------------------------------------------------------
    def to_json(self) -> str:
        return json.dumps(
            {
                "format": MODEL_FORMAT,
                "kind": KIND,
                **self.meta,
                "classes": self.classes,
                "vocabulary": self.vocabulary,
                "idf": self.idf,
                "coef": self.coef,
                "intercept": self.intercept,
                "abbreviations": self.abbreviations,
            },
            sort_keys=True,
            indent=1,
        )

    @classmethod
    def from_json(cls, raw: str) -> TrainedModel:
        data = json.loads(raw)
        if data.get("format") != MODEL_FORMAT or data.get("kind") != KIND:
            raise ValueError("not a classifier model this version can read")
        parts = ("classes", "vocabulary", "idf", "coef", "intercept", "abbreviations")
        meta = {k: v for k, v in data.items() if k not in parts + ("format", "kind")}
        return cls(*(data[p] for p in parts), meta=meta)


def _strength(regression) -> dict:
    """scikit-learn 1.10 takes the regularization as `alpha`; earlier versions (those that
    still run on Python 3.11) as `C`, which is 1 / alpha and gives the same model."""
    import inspect

    if "alpha" in inspect.signature(regression).parameters:
        return {"alpha": HYPERPARAMETERS["alpha"]}
    return {"C": 1 / HYPERPARAMETERS["alpha"]}


def train(
    examples: list[Example],
    *,
    seed: int,
    trained_on: str,
    rules: KeywordRules | None = None,
) -> TrainedModel:
    """Learn word weights from `examples`. Deterministic in (examples, seed)."""
    import numpy as np
    from sklearn.feature_extraction.text import TfidfVectorizer
    from sklearn.linear_model import LogisticRegression

    rules = rules or KeywordRules()
    abbreviations = rules.keywords.abbreviations
    ordered = sorted(examples, key=lambda e: (e.category, e.text))
    classes = sorted({e.category for e in ordered})
    if len(classes) < 2:
        raise ValueError("a model needs examples of at least two categories to learn from")
    vectorizer = TfidfVectorizer(
        analyzer=lambda text: _terms(words(text, abbreviations)),
        min_df=HYPERPARAMETERS["min_df"],
        sublinear_tf=HYPERPARAMETERS["sublinear_tf"],
    )
    matrix = vectorizer.fit_transform([e.text for e in ordered])
    regression = LogisticRegression(
        **_strength(LogisticRegression),
        class_weight=HYPERPARAMETERS["class_weight"],
        max_iter=HYPERPARAMETERS["max_iter"],
        solver=HYPERPARAMETERS["solver"],
        random_state=seed,
    )
    regression.fit(matrix, [e.category for e in ordered])
    vocabulary = [""] * len(vectorizer.vocabulary_)
    for term, index in vectorizer.vocabulary_.items():
        vocabulary[index] = term
    coef = np.asarray(regression.coef_)
    intercept = np.asarray(regression.intercept_)
    if len(regression.classes_) == 2:  # two categories: one row, for the second
        coef = np.vstack([np.zeros_like(coef[0]), coef[0]])
        intercept = np.array([0.0, intercept[0]])
    return TrainedModel(
        classes=[str(c) for c in regression.classes_],
        vocabulary=vocabulary,
        idf=[float(x) for x in vectorizer.idf_],
        coef=[[float(x) for x in row] for row in coef],
        intercept=[float(x) for x in intercept],
        abbreviations=dict(abbreviations),
        meta={
            "engine_version": __version__,
            "trained_on": trained_on,
            "seed": seed,
            "data_fingerprint": fingerprint(examples),
            "examples": len(examples),
            "examples_by_category": dict(sorted(Counter(e.category for e in examples).items())),
            "hyperparameters": HYPERPARAMETERS,
        },
    )
