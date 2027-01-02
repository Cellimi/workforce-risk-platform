"""Optional layers of the synthetic generator, for the machine learning components.

The owner's machine learning spec (2027-01-01) needs test data the default export does not
have: which shift people work and where they moved, a case note on each action, decision
letters, and known patterns for the outlook to find. This module adds them to a finished
export, only when asked (`generate(shifts=..., narratives=..., effects=...)`).

**The default export cannot change.** These layers run after every draw of the default
export has been made, so a default file is byte-for-byte what it always was. Their settings
live in `config/generator_ml.yaml`, which the default export does not read.

What each layer adds:

* **Shifts** (`shifts=True`): an assignment history (`hr_asgn_hist.csv`: who worked where,
  on which shift, from when), and on each action the shift and place of the incident, some
  left blank. One job family is left mostly unrecorded, so that its shift views are hidden.
* **Planted effects** (with shifts, unless `effects=False`): one job at one location on
  nights has a higher rate of one type of misconduct; one job at one location has a rate
  that rises over the three years. The added actions are listed in `truth/` and the
  manifest, with groups that have no effect to set them against.
* **No effects** (`effects=False`): the embedded Phase 2 pattern is switched off and
  nothing is planted, so the outlook should find nothing unusual.
* **Narratives** (`narratives=True`): see `narratives.py` and `letters.py`.

The answer keys go in `truth/`. They are for the tests, never client data, and no adapter
reads them.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

import yaml

from wri_engine.generator.generate import (
    ASSIGNMENT_FILE,
    NO_PATTERN,
    _Emp,
    _file_digest,
    _fmt,
    _Generator,
    _invert,
    _parse,
)
from wri_engine.generator.profile import GeneratorProfile
from wri_engine.paths import CONFIG_DIR

ML_PROFILE_FILE = CONFIG_DIR / "generator_ml.yaml"
SHIFT_MAPPING_FILE = CONFIG_DIR / "mapping_county_hr_csv_shifts.yaml"
SHIFT_COLUMNS = ["INCDT_SHIFT_CD", "INCDT_LOC"]
DAYS_PER_YEAR = 365.25


@dataclass(frozen=True)
class Stint:
    start: date
    end: date | None
    location: str
    shift: str

    def covers(self, day: date) -> bool:
        return self.start <= day and (self.end is None or day <= self.end)


def csv_bytes(columns: list[str], rows: list[dict]) -> bytes:
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=columns, lineterminator="\r\n")
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue().encode()


class MlLayers:
    def __init__(
        self,
        gen: _Generator,
        *,
        shifts: bool,
        narratives: bool,
        effects: bool,
        settings_path: Path | None = None,
    ):
        self.gen = gen
        # The default export's draws are finished, so carrying on with its generator keeps
        # a single seed in charge of everything.
        self.rng = gen.rng
        self.shifts = shifts
        self.narratives = narratives
        self.effects = effects
        self.settings_path = Path(settings_path or ML_PROFILE_FILE)
        with open(self.settings_path) as fh:
            self.s = yaml.safe_load(fh)
        with open(SHIFT_MAPPING_FILE) as fh:
            self.shift_mapping = yaml.safe_load(fh)
        self.shift_code = {
            shift: code
            for code, shift in self.shift_mapping["codes"]["shift"].items()
            if code and shift != "unknown"
        }
        self.category_of = gen.mapping["codes"]["misconduct"]
        self.code_of = _invert(self.category_of)
        self.history: dict[str, list[Stint]] = {}
        self.planted: list[dict] = []
        self.planted_rows: list[dict] = []
        self.extra_columns: list[str] = []
        self.extra_files: dict[str, bytes] = {}
        self.truth_notes: dict[str, str] = {}

    # ------------------------------------------------------------------ run
    def run(self) -> None:
        if self.shifts:
            self._assign_history()
            if self.effects:
                self._plant_night_shift()
                self._plant_rising()
            self._record_incident_places()
            self.extra_columns += SHIFT_COLUMNS
        if self.narratives:
            from wri_engine.generator.letters import write_letters
            from wri_engine.generator.narratives import write_narratives

            clean = write_narratives(self)
            write_letters(self, clean)

    def finish(self, export) -> None:
        """Attach what the layers made to the export, and say in the manifest what it is."""
        export.action_extra_columns = list(self.extra_columns)
        if self.shifts:
            unrecorded = set(self.s["shifts"]["history_without_shift"])
            unknown = next(
                c for c, v in self.shift_mapping["codes"]["shift"].items() if c and v == "unknown"
            )
            export.assignments = [
                {
                    "EMP_NBR": emp_id,
                    "BEG_DT": _fmt(stint.start),
                    "END_DT": _fmt(stint.end),
                    "WORK_LOC": stint.location,
                    "SHIFT_CD": (
                        unknown
                        if self.gen.by_id[emp_id].role.id in unrecorded
                        else self.shift_code[stint.shift]
                    ),
                }
                for emp_id, stints in self.history.items()
                for stint in stints
            ]
            export.manifest["counts"]["assignments"] = len(export.assignments)
        if self.planted_rows:
            self.extra_files["truth/planted_actions.csv"] = csv_bytes(
                ["ACTN_NBR", "effect"], self.planted_rows
            )
        export.extra_files = dict(self.extra_files)
        manifest = export.manifest
        manifest["options"] = {
            "shifts": self.shifts,
            "narratives": self.narratives,
            "effects": self.effects,
        }
        manifest["config_digests"]["generator_ml.yaml"] = _file_digest(self.settings_path)
        if self.shifts:
            manifest["config_digests"]["mapping_county_hr_csv_shifts.yaml"] = _file_digest(
                SHIFT_MAPPING_FILE
            )
        embedded = dict(self.gen.p["embedded_pattern"])
        manifest["effects"] = {
            "embedded_pattern": embedded if embedded["role_family"] else None,
            "planted": self.planted,
            "no_effect_groups": (
                self.s["planted_effects"]["no_effect_groups"] if self.shifts else []
            ),
            "note": (
                "Planted for testing. Synthetic results prove the pipeline works, not that "
                "it is accurate on real data."
                if self.effects
                else "No effects of any kind: the outlook should report nothing unusual."
            ),
        }
        if self.truth_notes:
            manifest["truth"] = dict(sorted(self.truth_notes.items()))

    # ------------------------------------------------------------------ shifts
    def _assign_history(self) -> None:
        spec = self.s["shifts"]
        gen = self.gen
        for emp in gen.employees:
            weights = spec["by_schedule"][emp.role.schedule_id]
            shift = GeneratorProfile.weighted_choice(self.rng, weights)
            stints = [Stint(emp.hire_date, emp.separation_date, emp.location, shift)]
            if self.rng.random() < float(spec["move_probability"]):
                lo = max(emp.hire_date + timedelta(days=30), gen.window_start)
                hi = min(emp.separation_date or gen.as_of, gen.as_of)
                if lo < hi:
                    move = gen._rand_date(lo + timedelta(days=1), hi)
                    stints = self._move(emp, shift, weights, move) or stints
            self.history[emp.employee_id] = stints

    def _move(self, emp: _Emp, shift: str, weights: dict, move: date) -> list[Stint] | None:
        """One move, on `move`: to the roster's location from another, or to a new shift.
        The last stint always matches the roster."""
        elsewhere = [loc for loc in emp.role.locations if loc != emp.location]
        other_shifts = {k: v for k, v in weights.items() if k != shift}
        to_location = self.rng.random() < float(self.s["shifts"]["location_move_share"])
        before = move - timedelta(days=1)
        if (to_location or not other_shifts) and elsewhere:
            earlier = self.rng.choice(elsewhere)
            return [
                Stint(emp.hire_date, before, earlier, shift),
                Stint(move, emp.separation_date, emp.location, shift),
            ]
        if other_shifts:
            new_shift = GeneratorProfile.weighted_choice(self.rng, other_shifts)
            return [
                Stint(emp.hire_date, before, emp.location, shift),
                Stint(move, emp.separation_date, emp.location, new_shift),
            ]
        return None

    def on(self, employee_id: str, day: date) -> Stint | None:
        for stint in self.history.get(employee_id, []):
            if stint.covers(day):
                return stint
        return None

    def _segments(self, role: str, location: str, shift: str | None, lo: date, hi: date):
        """(employee, first, last) for every stretch a person of `role` spent at `location`
        (on `shift`, if given) while employed, between `lo` and `hi`."""
        out = []
        for emp in self.gen.employees:
            if emp.role.id != role:
                continue
            for stint in self.history[emp.employee_id]:
                if stint.location != location or (shift and stint.shift != shift):
                    continue
                first = max(stint.start, lo, emp.hire_date)
                last = min(stint.end or hi, hi, emp.separation_date or hi)
                if first <= last:
                    out.append((emp, first, last))
        return out

    def _role_rate(self, role: str, category: str | None) -> float:
        """The job's actions per employee-year in the window, of one type or all."""
        gen = self.gen
        people = [e for e in gen.employees if e.role.id == role]
        ids = {e.employee_id for e in people}
        code = self.code_of[category] if category else None
        actions = sum(
            1
            for r in gen.actions
            if r["EMP_NBR"] in ids and (code is None or r["MISCND_CD"] == code)
        )
        years = 0.0
        for emp in people:
            span = emp.active_between(gen.window_start, gen.as_of)
            if span:
                years += ((span[1] - span[0]).days + 1) / DAYS_PER_YEAR
        return actions / years if years else 0.0

    def _add_actions(self, segments, wanted: int, category: str | None, effect: str) -> int:
        made = 0
        attempts = 0
        weights = [(last - first).days + 1 for _, first, last in segments]
        while segments and made < wanted and attempts < 20 * wanted + 20:
            attempts += 1
            emp, first, last = self.rng.choices(segments, weights=weights, k=1)[0]
            day = self.gen._rand_date(first, last)
            action_id = self.gen._make_action(
                emp, NO_PATTERN, category=category, incident=day, allow_removal=False
            )
            if action_id:
                made += 1
                self.planted_rows.append({"ACTN_NBR": action_id, "effect": effect})
        return made

    def _plant_night_shift(self) -> None:
        spec = self.s["planted_effects"]["night_shift"]
        gen = self.gen
        segments = self._segments(
            spec["role_family"], spec["work_location"], spec["shift"], gen.window_start, gen.as_of
        )
        years = sum((last - first).days + 1 for _, first, last in segments) / DAYS_PER_YEAR
        rate = self._role_rate(spec["role_family"], spec["category"])
        wanted = round((float(spec["rate_multiplier"]) - 1) * rate * years)
        made = self._add_actions(segments, wanted, spec["category"], "night_shift")
        self.planted.append({"kind": "night_shift", **spec, "added_actions": made})

    def _plant_rising(self) -> None:
        spec = self.s["planted_effects"]["rising"]
        gen = self.gen
        rate = self._role_rate(spec["role_family"], None)
        extra = float(spec["final_period_multiplier"]) - 1
        span = (gen.as_of - gen.window_start).days + 1
        added = []
        for k in range(3):
            lo = gen.window_start + timedelta(days=span * k // 3)
            hi = gen.window_start + timedelta(days=span * (k + 1) // 3 - 1)
            segments = self._segments(spec["role_family"], spec["work_location"], None, lo, hi)
            years = sum((last - first).days + 1 for _, first, last in segments) / DAYS_PER_YEAR
            wanted = round(extra * k / 2 * rate * years)
            added.append(self._add_actions(segments, wanted, None, "rising"))
        self.planted.append({"kind": "rising", **spec, "added_actions_by_period": added})

    def _record_incident_places(self) -> None:
        spec = self.s["shifts"]
        by_role = spec["incident_shift_blank_share_by_role"]
        for row in self.gen.actions:
            emp = self.gen.by_id.get(row["EMP_NBR"])
            stint = self.on(row["EMP_NBR"], _parse(row["INCDT_DT"])) if emp else None
            share = (
                float(by_role.get(emp.role.id, spec["incident_shift_blank_share"])) if emp else 1
            )
            blank_shift = self.rng.random() < share
            blank_place = self.rng.random() < float(spec["incident_location_blank_share"])
            row["INCDT_SHIFT_CD"] = "" if blank_shift or not stint else self.shift_code[stint.shift]
            row["INCDT_LOC"] = "" if blank_place or not stint else stint.location


__all__ = ["ASSIGNMENT_FILE", "MlLayers", "Stint", "csv_bytes"]
