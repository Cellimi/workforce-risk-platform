"""Case notes and legacy charge codes on each synthetic action, for the classifier.

A real discipline file says what happened in words, typed in a hurry: misspelt, abbreviated,
without punctuation, sometimes naming two charges at once, and filed under whichever code the
clerk reached for, or none. The classifier has to work from that. So each action gets:

* `CHRG_NARR`, a short note describing the conduct, made untidy on purpose (typos,
  abbreviations, missing punctuation, odd capitals), and sometimes naming a second charge;
* `CHRG_CD`, the legacy charge code: one of several codes in use for the same conduct
  (`AWOL`, `ATT-02`, `No call/no show`, ...), or blank.

The county's own `MISCND_CD` stays the code its HR office assigned, so the cost baseline of
this dataset is unchanged by the notes. A small share of the notes the county filed under
conduct unbecoming or policy violation describe theft or an ethics breach instead. Those have
no clear home among the twelve categories, so the right answer for them is "Needs review".

What each note should be classified as is written to `truth/narratives.csv`. No note names a
person or carries an employee id.
"""

from __future__ import annotations

import re
from datetime import date

from wri_engine.generator.generate import _parse

NEEDS_REVIEW = "needs_review"
KEY_COLUMNS = [
    "ACTN_NBR",
    "expected_category",
    "county_category",
    "secondary_categories",
    "raw_code",
]
_SHIFT_WORD = {"D": "day", "E": "evening", "N": "night", "R": "rotating"}


def _date_text(rng, day: date) -> str:
    style = rng.randrange(5)
    if style == 0:
        return day.strftime("%m/%d/%Y")
    if style == 1:
        return day.strftime("%m/%d/%y")
    if style == 2:
        return f"{day.month}/{day.day}"
    if style == 3:
        return day.strftime("%b %d").lower()
    return day.strftime("%B %d, %Y")


def _fill(rng, template: str, row: dict, place: str, titles: list[str]) -> str:
    shift = _SHIFT_WORD.get(row.get("INCDT_SHIFT_CD", ""), "") or rng.choice(
        ["day", "night", "evening", "0700", "1900", "graveyard"]
    )
    return template.format(
        date=_date_text(rng, _parse(row["INCDT_DT"])),
        time=shift,
        place=place,
        minutes=rng.randint(5, 95),
        hours=rng.randint(2, 40),
        title=rng.choice(titles),
    )


def _typo(rng, word: str) -> str:
    if len(word) < 4 or not word.isalpha():
        return word
    i = rng.randrange(1, len(word) - 1)
    if rng.random() < 0.5:
        return word[:i] + word[i + 1] + word[i] + word[i + 2 :]
    return word[:i] + word[i + 1 :]


def untidy(rng, text: str, spec: dict) -> str:
    """Make a clean sentence look like a hurried case note."""
    abbreviations = spec["abbreviations"]
    words = []
    for token in text.split(" "):
        core = token.rstrip(",.;")
        tail = token[len(core) :]
        lower = core.lower()
        if lower in abbreviations and rng.random() < float(spec["abbreviation_rate"]):
            core = str(abbreviations[lower])
        elif rng.random() < float(spec["typo_rate"]):
            core = _typo(rng, core)
        words.append(core + tail)
    text = " ".join(words)
    if rng.random() < float(spec["drop_punctuation_share"]):
        text = re.sub(r"[.,;]", "", text)
    else:
        text = text[:1].upper() + text[1:] + "."
    case = rng.random()
    if case < float(spec["lowercase_share"]):
        text = text.lower()
    elif case < float(spec["lowercase_share"]) + float(spec["uppercase_share"]):
        text = text.upper()
    return text


def write_narratives(layers) -> dict[str, str]:
    """Add `CHRG_CD` and `CHRG_NARR` to every action; write the answer key. Returns each
    action's note before it was made untidy, for the decision letters."""
    gen, rng = layers.gen, layers.rng
    spec = layers.s["narratives"]
    templates = spec["templates"]
    titles = list(spec["titles"])
    sworn_only = {c.id for c in gen.org.misconduct_categories.values() if c.sworn_only}
    key_rows: list[dict] = []
    clean: dict[str, str] = {}
    for row in gen.actions:
        category = layers.category_of[row["MISCND_CD"]]
        emp = gen.by_id.get(row["EMP_NBR"])
        place = row.get("INCDT_LOC") or (emp.location if emp else "the facility")
        expected, secondary = category, []
        if category in spec["needs_review_from"] and rng.random() < float(
            spec["needs_review_share"]
        ):
            text = _fill(rng, rng.choice(spec["needs_review_templates"]), row, place, titles)
            expected = NEEDS_REVIEW
        else:
            by_subtype = templates[category]
            options = (
                by_subtype.get(row["MISCND_SUB"]) or by_subtype[rng.choice(sorted(by_subtype))]
            )
            text = _fill(rng, rng.choice(options), row, place, titles)
            if rng.random() < float(spec["multi_charge_share"]):
                allowed = [
                    c
                    for c in sorted(templates)
                    if c != category and (c not in sworn_only or (emp and emp.role.is_sworn))
                ]
                other = rng.choice(allowed)
                subtype = rng.choice(sorted(templates[other]))
                text += rng.choice(["; also ", ", and ", ". In addition "]) + _fill(
                    rng, rng.choice(templates[other][subtype]), row, place, titles
                )
                secondary = [other]
        variants = spec["raw_codes"][category]
        raw = "" if rng.random() < float(spec["raw_code_blank_share"]) else rng.choice(variants)
        clean[row["ACTN_NBR"]] = text
        row["CHRG_CD"] = raw
        row["CHRG_NARR"] = untidy(rng, text, spec)
        key_rows.append(
            {
                "ACTN_NBR": row["ACTN_NBR"],
                "expected_category": expected,
                "county_category": category,
                "secondary_categories": ";".join(secondary),
                "raw_code": raw,
            }
        )
    from wri_engine.generator.ml_layers import csv_bytes

    layers.extra_columns += ["CHRG_CD", "CHRG_NARR"]
    layers.extra_files["truth/narratives.csv"] = csv_bytes(KEY_COLUMNS, key_rows)
    layers.truth_notes["narratives.csv"] = (
        "What each action's note should be classified as. Theft and ethics notes are "
        "needs_review; the county's own code for them is county_category. For tests only."
    )
    layers.expected = {r["ACTN_NBR"]: r for r in key_rows}
    return clean
