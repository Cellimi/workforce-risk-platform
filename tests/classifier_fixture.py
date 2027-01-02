"""Template files whose actions carry words, for the classifier's tests.

The generator's case notes (`--narratives`) are written into the template's `narrative`
column. Most actions keep the standard code the county assigned, so the mapping gives it;
a seeded share instead keep the county's legacy charge code (AWOL, ATT-02, a blank...),
which is not a standard category, so those go to the classifier and wait for a person.
"""

from __future__ import annotations

import csv
import random
from pathlib import Path

from template_fixture import write_template
from wri_engine.adapters.county_hr_csv import CountyHrCsvAdapter
from wri_engine.adapters.template import SOURCE_ID
from wri_engine.api.state import write_marker
from wri_engine.generator.generate import generate
from wri_engine.orgconfig import default_org_config

LEGACY_SHARE = 0.3


def narrated_template(directory: Path, *, seed: int = 20260917, legacy_share=LEGACY_SHARE):
    """Write the files; return {action_id: the answer key's category} for the actions
    left with a legacy code."""
    directory = Path(directory)
    county = directory.parent / f"county_{seed}"
    generate(seed=seed, narratives=True).write(county)
    org = default_org_config()
    write_template(CountyHrCsvAdapter(org=org).load(county), org, directory)
    with open(county / "hr_disc_actn.csv", newline="") as fh:
        notes = {r["ACTN_NBR"]: (r["CHRG_NARR"], r["CHRG_CD"]) for r in csv.DictReader(fh)}
    with open(county / "truth" / "narratives.csv", newline="") as fh:
        answers = {r["ACTN_NBR"]: r["expected_category"] for r in csv.DictReader(fh)}
    with open(directory / "actions.csv", newline="") as fh:
        rows = list(csv.DictReader(fh))
    rng = random.Random(seed)
    legacy = {}
    for row in rows:
        note, code = notes[row["action_id"]]
        row["narrative"] = note
        if rng.random() < legacy_share:
            row["misconduct_category"] = code
            legacy[row["action_id"]] = answers[row["action_id"]]
    with open(directory / "actions.csv", "w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    write_marker(directory, SOURCE_ID, None)
    return legacy


def template_files(directory: Path) -> list[tuple[str, bytes]]:
    return [(p.name, p.read_bytes()) for p in sorted(Path(directory).glob("*.csv"))]
