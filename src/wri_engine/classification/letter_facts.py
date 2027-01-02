"""What a decision letter says: the charge, the dates, the penalty and the days.

A letter carries what the export may not: the words of the charge, when it happened, when
it was decided, the penalty and how many days of suspension. This module pulls each one out
and keeps, beside it, **the words it came from**, so the person reviewing the code sees
exactly where a figure was read and can check it against the export. Nothing here decides
anything: a fact the letter does not state plainly is left out, not guessed.

Letters come in many layouts. Three are read here, because they are the common ones: a
memorandum ("DATE: December 19, 2024 ... The incident occurred on ..."), a form with
labelled boxes ("Date of incident 04/10/2024"), and a formal letter ("On the 4th day of
February, 2025, the following occurred"). A letter in another layout still has its text
read for the classifier; only the facts it states in an unfamiliar way are missing.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date

from wri_engine.schema import ActionType

_MONTHS = {
    m: i + 1
    for i, m in enumerate(
        [
            "january",
            "february",
            "march",
            "april",
            "may",
            "june",
            "july",
            "august",
            "september",
            "october",
            "november",
            "december",
        ]
    )
}
_MONTH = "(january|february|march|april|may|june|july|august|september|october|november|december)"
_LONG = re.compile(rf"\b{_MONTH}\s+(\d{{1,2}}),?\s+(\d{{4}})\b", re.I)
_SLASH = re.compile(r"\b(\d{1,2})/(\d{1,2})/(\d{4}|\d{2})\b")
_DAY_OF = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)\s+day\s+of\s+{_MONTH},?\s+(\d{{4}})\b", re.I)

_INCIDENT_CUE = re.compile(r"incident|occurred|happened", re.I)
_DECISION_CUE = re.compile(r"decision|decided|^date\b|\bdate:", re.I)

_CHARGE_CUES = (
    re.compile(r"charge sustained is as follows\.?\s*(.+?)(?:\.(?:\s|$)|\n\n|$)", re.I | re.S),
    re.compile(r"^charge[ \t]*\n?[ \t]*(\S.*)$", re.I | re.M),
    re.compile(r"the following occurred\.?\s*(.+?)(?:\.(?:\s|$)|\n\n|$)", re.I | re.S),
)
_DAYS = re.compile(r"\((\d{1,3})\)\s*(?:work)?days?", re.I)
_DAYS_BOX = re.compile(r"days of suspension\s*(\d{1,3})\b", re.I)
_INCIDENT_AFTER = re.compile(r"^\W{0,3}(?:the following )?(?:occurred|happened)", re.I)


@dataclass(frozen=True)
class Fact:
    """One thing the letter says, and the words it was read from."""

    value: str
    source: str

    def as_dict(self) -> dict:
        return {"value": self.value, "source": self.source}


@dataclass(frozen=True)
class LetterFacts:
    charge: Fact | None = None
    incident_date: Fact | None = None
    decision_date: Fact | None = None
    penalty: Fact | None = None
    suspension_days: Fact | None = None

    def as_dict(self) -> dict:
        return {
            name: (fact.as_dict() if fact else None)
            for name, fact in (
                ("charge", self.charge),
                ("incident_date", self.incident_date),
                ("decision_date", self.decision_date),
                ("penalty", self.penalty),
                ("suspension_days", self.suspension_days),
            )
        }


#: A line this long that ends without a full stop is prose a PDF wrapped, not a label.
_WRAPPED = 40


def _is_wrapped(line: str) -> bool:
    line = line.rstrip()
    return len(line) >= _WRAPPED and not line.endswith((".", ":"))


def _paragraph(text: str, start: int, end: int) -> tuple[int, int]:
    """Where the lines a match spans begin and end, joined to any line a PDF wrapped into
    them."""
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    line_end = len(text) if line_end == -1 else line_end
    if line_start > 0:
        previous = text.rfind("\n", 0, line_start - 1) + 1
        if _is_wrapped(text[previous : line_start - 1]):
            line_start = previous
    if line_end < len(text) and _is_wrapped(text[line_start:line_end].split("\n")[-1]):
        following = text.find("\n", line_end + 1)
        line_end = len(text) if following == -1 else following
    return line_start, line_end


def _source(text: str, start: int, end: int) -> str:
    """The words a fact was read from: the sentence around it, on the lines it spans. A bare
    value in a labelled box is shown with its label."""
    line_start, line_end = _paragraph(text, start, end)
    span = text[line_start:line_end].replace("\n", " ")
    at, to = start - line_start, end - line_start
    left, right = span.rfind(". ", 0, at), span.find(". ", to)
    piece = span[left + 2 if left != -1 else 0 : right + 1 if right != -1 else len(span)]
    piece = re.sub(r"\s+", " ", piece).strip()
    if len(piece) <= 12 and line_start > 0:
        previous = text.rfind("\n", 0, line_start - 1) + 1
        piece = text[previous : line_start - 1].strip() + ": " + piece
    return piece


def _dates(text: str) -> list[tuple[date, int, int]]:
    found = []
    for match in _LONG.finditer(text):
        month, day, year = match.groups()
        found.append((_make(int(year), _MONTHS[month.lower()], int(day)), match))
    for match in _DAY_OF.finditer(text):
        day, month, year = match.groups()
        found.append((_make(int(year), _MONTHS[month.lower()], int(day)), match))
    for match in _SLASH.finditer(text):
        month, day, year = (int(g) for g in match.groups())
        found.append((_make(year + 2000 if year < 100 else year, month, day), match))
    return sorted(((d, m.start(), m.end()) for d, m in found if d is not None), key=lambda x: x[1])


def _make(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _cue_before(text: str, start: int, cue: re.Pattern) -> bool:
    line_start = text.rfind("\n", 0, start) + 1
    joined_start, _ = _paragraph(text, start, start)
    window = text[max(joined_start, start - 80) : start].replace("\n", " ")
    if cue.search(window):
        return True
    # A labelled box: the label is the line above the value.
    if not text[line_start:start].strip() and line_start > 0:
        above = text[text.rfind("\n", 0, line_start - 1) + 1 : line_start - 1]
        return bool(cue.search(above))
    return False


def _penalty(text: str) -> tuple[ActionType, int | None, str] | None:
    days_match = _DAYS.search(text) or _DAYS_BOX.search(text)
    days = int(days_match.group(1)) if days_match else None
    for phrase, kind in (
        ("removal from", ActionType.REMOVAL),
        ("termination of employment", ActionType.REMOVAL),
        ("dismissal", ActionType.REMOVAL),
        ("demotion", ActionType.DEMOTION),
        ("suspension without pay", None),
        ("written reprimand", ActionType.WRITTEN_REPRIMAND),
        ("documented counseling", ActionType.DOCUMENTED_COUNSELING),
    ):
        # A PDF breaks lines wherever the page ends: a phrase may run across one.
        found = re.search(r"\s+".join(phrase.split()), text, re.I)
        if found is None:
            continue
        if kind is None:
            if not days:
                return None  # a suspension whose length the letter does not state
            kind = (
                ActionType.SUSPENSION_1_3
                if days <= 3
                else ActionType.SUSPENSION_4_14
                if days <= 14
                else ActionType.SUSPENSION_15_PLUS
            )
        return kind, days, _source(text, found.start(), found.end())
    return None


def read_letter(text: str) -> LetterFacts:
    """The facts a letter states plainly, each with the words it came from."""
    charge = None
    for cue in _CHARGE_CUES:
        match = cue.search(text)
        if match and match.group(1).strip():
            value = re.sub(r"\s+", " ", match.group(1)).strip().rstrip(".")
            charge = Fact(value, _source(text, match.start(1), match.end(1)))
            break

    incident = decision = None
    dates = _dates(text)
    for found, start, end in dates:
        if incident is None and (
            _cue_before(text, start, _INCIDENT_CUE) or _INCIDENT_AFTER.match(text[end : end + 30])
        ):
            incident = Fact(found.isoformat(), _source(text, start, end))
        elif decision is None and _cue_before(text, start, _DECISION_CUE):
            decision = Fact(found.isoformat(), _source(text, start, end))
    if decision is None and dates:
        # A formal letter is dated at the top: that is the day it was decided and sent.
        found, start, end = dates[0]
        if text[:start].count("\n") <= 4 and (incident is None or incident.value != str(found)):
            decision = Fact(found.isoformat(), _source(text, start, end))

    penalty = days = None
    read = _penalty(text)
    if read is not None:
        kind, n, source = read
        penalty = Fact(str(kind), source)
        if n is not None:
            match = _DAYS.search(text) or _DAYS_BOX.search(text)
            own = _source(text, match.start(), match.end())
            # "a suspension without pay of two (2) workdays": one sentence says both.
            days = Fact(str(n), source if f"({n})" in source else own)
    return LetterFacts(charge, incident, decision, penalty, days)
