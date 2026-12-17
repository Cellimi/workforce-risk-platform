"""The in-browser demo's stand-in for the API.

The shareable demo (see `demo/README.md`) runs the engine itself in the visitor's browser,
under Pyodide, so that anyone with the link can load the synthetic county or their own
export, change assumptions and see the figures recomputed, with nothing sent to a server.
There is no FastAPI there, so this module does what the API's handlers do, by calling the
same engine functions they call:

* the same `EngineState` the API keeps per engagement (`wri_engine.api.state`);
* the same role capabilities (`wri_engine.access.roles`): a leadership reader gets totals
  and flagged units only, under the same small-group rules (`release_together`, the
  disclosure ledger); the record-level views need `view_records`;
* the same intake path for a client's own export: a suggested mapping onto the template,
  a dry run, then the load (`wri_engine.adapters.template`).

What it leaves out: accounts, licensing, the audit log, the PDF and workbook, and kept
appraisals. Nothing persists: a reload of the page starts again.

`tests/test_demo_bridge.py` holds each view to what the API returns for the same request,
so the two cannot drift apart unnoticed. Every function takes and returns JSON text, which
is what crosses between JavaScript and Python.
"""

from __future__ import annotations

import json
import shutil
from dataclasses import replace
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path

from wri_engine.access.roles import (
    CAPABILITIES,
    AccessDenied,
    Capability,
    Role,
    allows,
    project_identifier,
    project_named_colleagues,
    require,
)
from wri_engine.adapters.template import SOURCE_ID as TEMPLATE_SOURCE
from wri_engine.adapters.template import (
    MappingError,
    codes_to_translate,
    parse_mapping,
    suggest_mapping,
    template_spec,
)
from wri_engine.aggregation.rollups import (
    DIMENSIONS,
    build_matrix,
    fte_denominators,
    matches,
    summarize,
    window_years,
)
from wri_engine.api.state import EngineState, make_adapter
from wri_engine.costing.rates import DECIDING_OFFICIAL, SUPERVISOR, colleague_phrase
from wri_engine.detection import (
    BY_MISCONDUCT,
    OVERALL,
    drift_counts,
    employee_years,
    find_drift,
    find_hotspots,
    halves,
    load_detection_settings,
    unit_counts,
)
from wri_engine.interventions import Intervention, InvalidIntervention, appraise, unit_baseline
from wri_engine.interventions.library import fields_from_library, load_library, placeholder_note
from wri_engine.paths import SYNTHETIC_DIR
from wri_engine.sectors import sector_ids

SYNTHETIC_CAPTION = (
    "Synthetic data for a fictional county. Cost figures reflect documented assumptions, "
    "not measured agency costs."
)
OWN_DATA_CAPTION = (
    "Cost figures reflect the files loaded in this browser and the documented assumptions. "
    "Nothing was sent anywhere: the engine runs on this computer."
)
#: The API's notes, word for word, so the demo says what the product says.
HOTSPOT_NOTE = (
    "A flag says a unit's discipline rate is higher than the same job's at other locations, "
    "by more than chance and by enough to matter. It does not say why, and it says nothing "
    "about any one person. The cost of the unit's actions comes from the cost baseline. "
    "The estimated excess cost is an estimate and is not part of the cost baseline."
)
DRIFT_NOTE = (
    "A flag says a unit's rate went up between the earlier and the later half of the "
    "period, by more than the same type of misconduct went up in the rest of the "
    "organization, by more than chance and by enough to matter. It does not say why, and it "
    "says nothing about any one person. The cost in each half comes from the cost baseline. "
    "The estimated excess cost is an estimate and is not part of the cost baseline."
)
APPRAISAL_NOTE = (
    "What the discipline costs comes from the cost baseline. What the intervention costs, "
    "and how well it works, are the figures entered here. The saving is a projection and "
    "is not part of the cost baseline. Nothing on this page says why the unit's rate is "
    "what it is: that is for a person to find out on site."
)

#: The roles a visitor can view as. Leadership sees totals only; the consultant everything.
ROLES = {"leadership": Role.EXECUTIVE, "consultant": Role.ADMIN}
INTAKE_DIR = Path("/tmp/wri-intake")


class DemoError(Exception):
    """Something the visitor asked for that cannot be done, said in words for the screen."""


def _json(value) -> str:
    def default(obj):
        if isinstance(obj, Decimal | date):
            return str(obj) if isinstance(obj, Decimal) else obj.isoformat()
        if isinstance(obj, set | tuple | frozenset):
            return list(obj)
        return str(obj)

    return json.dumps(value, default=default)


class Demo:
    """One visitor's workspace: the loaded data, their own assumption values, and the
    groups each role has been shown."""

    def __init__(self, source: Path = SYNTHETIC_DIR) -> None:
        self.source = Path(source)
        self.state = EngineState()
        self.state.load(self.source)
        self.synthetic = True

    # -- plumbing ------------------------------------------------------------
    def call(self, name: str, args_json: str = "{}") -> str:
        """Run one view by name. Errors come back as {"error": ...}, never as a crash."""
        method = getattr(self, f"view_{name}", None)
        if method is None:
            return _json({"error": f"unknown view {name!r}"})
        try:
            return _json(method(**json.loads(args_json or "{}")))
        except (DemoError, AccessDenied, MappingError, InvalidIntervention) as exc:
            problems = getattr(exc, "problems", None)
            return _json({"error": str(exc), "problems": problems})

    def _role(self, role: str) -> Role:
        if role not in ROLES:
            raise DemoError(f"{role!r} is not a role in this demo")
        return ROLES[role]

    def _caption(self) -> str:
        return SYNTHETIC_CAPTION if self.synthetic else OWN_DATA_CAPTION

    def _ledger(self, role: Role):
        return self.state.ledger(str(role))

    # -- what is loaded ------------------------------------------------------
    def view_meta(self, role: str = "leadership") -> dict:
        r = self._role(role)
        state = self.state
        report = state.report.as_dict() if state.report else {}
        run = state.run()
        return {
            "agency": state.agency_name,
            "synthetic": self.synthetic,
            "caption": self._caption(),
            "cost_model": state.sector,
            "as_of": state.as_of,
            "min_cell_size": state.min_cell_size,
            "role": role,
            "capabilities": sorted(str(c) for c in CAPABILITIES[r]),
            "dimensions": DIMENSIONS,
            "counts": {
                "employees": len(state.dataset.employees),
                "actions": len(state.dataset.actions),
                "actions_costed": len(run.action_costs),
                "actions_incomplete_cost": run.incomplete_count,
            },
            "validation": {
                "excluded_actions": report.get("excluded_actions"),
                "counts_by_rule": report.get("counts_by_rule", {}),
            },
            "overrides": {k: str(v) for k, v in state.engagement_overrides.items()},
            "sectors": list(sector_ids()),
        }

    # -- costs ---------------------------------------------------------------
    def view_summary(self, role: str = "leadership", mode: str = "base") -> dict:
        require(self._role(role), Capability.VIEW_AGGREGATES)
        run = self.state.run(mode=mode)
        out = summarize(run, self.state.dataset, min_cell_size=self.state.min_cell_size)
        out["agency_note"] = self._caption()
        return {"caption": self._caption(), **out}

    def view_matrix(
        self,
        role: str = "leadership",
        rows: str = "role_family",
        cols: str = "misconduct_category",
        filters: dict | None = None,
        mode: str = "base",
    ) -> dict:
        r = self._role(role)
        require(r, Capability.VIEW_AGGREGATES)
        if rows not in DIMENSIONS or cols not in DIMENSIONS:
            raise DemoError("rows and cols must each be one of the dimensions")
        run = self.state.run(mode=mode)
        matrix = build_matrix(
            run,
            rows=rows,
            cols=cols,
            filters=filters or {},
            min_cell_size=self.state.min_cell_size,
            ledger=self._ledger(r),
            fte_by_row=fte_denominators(self.state.dataset, rows),
        )
        return {"caption": self._caption(), **matrix.as_dict()}

    def view_actions(
        self, role: str = "leadership", filters: dict | None = None, mode: str = "base"
    ) -> dict:
        r = self._role(role)
        require(r, Capability.VIEW_RECORDS)
        run = self.state.run(mode=mode)
        selected = [ac for ac in run.action_costs if matches(ac, filters or {})]
        selected.sort(key=lambda ac: ac.net, reverse=True)
        return {
            "count": len(selected),
            "actions": [
                {
                    "action_id": ac.action_id,
                    "employee": project_identifier(r, ac.employee_id),
                    "net": str(ac.net),
                    "gross": str(ac.gross),
                    "offset": str(ac.offset),
                    "cost_incomplete": ac.cost_incomplete,
                    **{k: v for k, v in ac.dimensions.items() if k != "employee_id"},
                }
                for ac in selected[:200]
            ],
        }

    def view_action(self, role: str = "leadership", action_id: str = "", mode: str = "base"):
        """Every line item behind one action, with its formula and the figures it used."""
        r = self._role(role)
        require(r, Capability.VIEW_RECORDS)
        action = self.state.run(mode=mode).by_action().get(action_id)
        if action is None:
            raise DemoError(f"action {action_id!r} was not costed (unknown or excluded)")
        assumptions = self.state.effective_assumptions.with_mode(mode)
        used = sorted({a for item in action.line_items for a in item.assumption_ids})
        employees = self.state.dataset.employees_by_id()
        officials = {a.action_id: a.deciding_official_id for a in self.state.dataset.actions}

        def explain(item, text: str) -> str:
            named = []
            subject = employees.get(item.employee_id)
            if subject and subject.supervisor_id:
                named.append((SUPERVISOR, subject.supervisor_id))
            if officials.get(item.action_id):
                named.append((DECIDING_OFFICIAL, officials[item.action_id]))
            return project_named_colleagues(r, text, named, colleague_phrase)

        return {
            "action_id": action.action_id,
            "employee": project_identifier(r, action.employee_id),
            "dimensions": {k: v for k, v in action.dimensions.items() if k != "employee_id"},
            "gross": str(action.gross),
            "offset": str(action.offset),
            "net": str(action.net),
            "cost_incomplete": action.cost_incomplete,
            "line_items": [
                {
                    **item.model_dump(mode="json"),
                    "employee_id": project_identifier(r, item.employee_id),
                    "formula": explain(item, item.formula),
                    "component_label": str(item.component),
                }
                for item in action.line_items
            ],
            "assumptions_used": [
                {
                    "id": aid,
                    "effective_value": str(assumptions.value(aid)),
                    "unit": assumptions.get(aid).unit,
                    "source": assumptions.get(aid).source,
                    "status": assumptions.get(aid).status,
                }
                for aid in used
            ],
        }

    # -- assumptions: the visitor's own figures --------------------------------
    def view_assumptions(self, role: str = "leadership", mode: str = "base") -> dict:
        r = self._role(role)
        require(r, Capability.VIEW_AGGREGATES)
        records = self.state.effective_assumptions.with_mode(mode).as_records()
        return {
            "mode": mode,
            "count": len(records),
            "override_count": sum(1 for x in records if x["overridden"]),
            "editable": allows(r, Capability.EDIT_ASSUMPTIONS),
            "assumptions": records,
        }

    def view_set_overrides(self, role: str = "leadership", overrides: dict | None = None):
        """Use the visitor's own values in place of the defaults, for every view, until the
        page is reloaded. The registry is untouched."""
        require(self._role(role), Capability.EDIT_ASSUMPTIONS)
        clean: dict[str, Decimal] = {}
        for key, raw in (overrides or {}).items():
            if key not in self.state.assumptions:
                raise DemoError(f"{key!r} is not in the registry")
            try:
                value = Decimal(str(raw))
            except InvalidOperation:
                raise DemoError(f"{key}: {raw!r} is not a number") from None
            if not value.is_finite() or value < 0:
                raise DemoError(f"{key}: an assumption value must be a non-negative number")
            clean[key] = value
        before = self.state.run().net
        self.state.set_engagement_overrides(clean)
        after = self.state.run().net
        return {"overrides": clean, "net_before": before, "net_after": after}

    # -- patterns (Phase 2) --------------------------------------------------
    def _window(self, run):
        decided = sorted(str(ac.dimensions["decision_date"]) for ac in run.action_costs)
        if not decided:
            return None, None
        return date.fromisoformat(decided[0]), date.fromisoformat(decided[-1])

    def view_hotspots(self, role: str = "leadership", by: str = BY_MISCONDUCT, mode="base"):
        r = self._role(role)
        require(r, Capability.VIEW_AGGREGATES)
        if by not in (BY_MISCONDUCT, OVERALL):
            raise DemoError(f"by must be {BY_MISCONDUCT} or {OVERALL}")
        run = self.state.run(mode=mode)
        start, end = self._window(run)
        exposure = employee_years(self.state.dataset, start, end) if start else {}
        report = find_hotspots(
            unit_counts(run, by),
            exposure,
            load_detection_settings(),
            by=by,
            min_people=self.state.min_cell_size,
            window_start=start,
            window_end=end,
        )
        full = allows(r, Capability.VIEW_RECORDS)
        body = report.as_dict() if full else report.for_totals_reader(self._ledger(r))
        return {"caption": self._caption(), "note": HOTSPOT_NOTE, **body}

    def view_drift(self, role: str = "leadership", by: str = BY_MISCONDUCT, mode="base"):
        r = self._role(role)
        require(r, Capability.VIEW_AGGREGATES)
        if by not in (BY_MISCONDUCT, OVERALL):
            raise DemoError(f"by must be {BY_MISCONDUCT} or {OVERALL}")
        run = self.state.run(mode=mode)
        settings = load_detection_settings()
        start, end = self._window(run)
        if start is None:
            report = find_drift({}, {}, {}, settings, by=by, min_people=self.state.min_cell_size)
        else:
            earlier_ends, later_starts = halves(start, end)
            report = find_drift(
                drift_counts(run, later_starts, by),
                employee_years(self.state.dataset, start, earlier_ends),
                employee_years(self.state.dataset, later_starts, end),
                settings,
                by=by,
                min_people=self.state.min_cell_size,
                earlier=(start, earlier_ends),
                later=(later_starts, end),
            )
        full = allows(r, Capability.VIEW_RECORDS)
        body = report.as_dict() if full else report.for_totals_reader(self._ledger(r))
        return {"caption": self._caption(), "note": DRIFT_NOTE, **body}

    # -- interventions (Phase 3) ---------------------------------------------
    def _types(self) -> list[dict]:
        return [
            {"id": c.id, "label": c.label} for c in self.state.org.misconduct_categories.values()
        ]

    def view_library(self, role: str = "leadership") -> dict:
        require(self._role(role), Capability.VIEW_RECORDS)
        types = self._types()
        labels = {t["id"]: t["label"] for t in types}
        entries = [
            {**entry.as_dict(), "aims_at_labels": [labels.get(t, t) for t in entry.aims_at]}
            for entry in load_library().values()
        ]
        return {"entries": entries, "misconduct_types": types}

    def view_appraise(self, role: str = "leadership", mode: str = "base", **body) -> dict:
        """As POST /interventions/appraise: the same fields, the same checks, the same
        sentence about any figure still standing as the library gave it."""
        require(self._role(role), Capability.VIEW_RECORDS)
        run = self.state.run(mode=mode)
        baseline = unit_baseline(
            run,
            body["role_family"],
            body["work_location"],
            body.get("misconduct_category", ""),
            window_years(run),
        )
        if baseline is None:
            raise DemoError("the records show no discipline action for that unit")
        dec = lambda key: Decimal(str(body.get(key, 0) or 0))  # noqa: E731
        targets = tuple(dict.fromkeys(body.get("targets", [])))
        proposal = Intervention(
            name=body.get("name", ""),
            one_time_cost=dec("one_time_cost"),
            annual_cost_per_person=dec("annual_cost_per_person"),
            people_covered=int(body.get("people_covered", 0) or 0),
            other_annual_cost=dec("other_annual_cost"),
            years=int(body.get("years", 0) or 0),
            reduction_low=dec("reduction_low"),
            reduction_expected=dec("reduction_expected"),
            reduction_high=dec("reduction_high"),
            basis=body.get("basis", ""),
            one_time_cost_per_person=dec("one_time_cost_per_person"),
            targets=targets,
        )
        library = load_library()
        fields = fields_from_library(proposal, body.get("library_id", ""), library)
        if fields:
            proposal = replace(proposal, library_id=body["library_id"], library_fields=fields)
        known = {t["id"] for t in self._types()}
        problems = proposal.problems() + [
            f"{t} is not a type of misconduct in this data" for t in targets if t not in known
        ]
        if problems:
            raise DemoError("; ".join(problems))
        result = appraise(baseline, proposal)
        return {
            "caption": self._caption(),
            "note": APPRAISAL_NOTE,
            "mode": mode,
            **result.as_dict(),
            "placeholder_note": placeholder_note(result.intervention, library),
        }

    # -- the visitor's own export ----------------------------------------------
    def view_template(self) -> dict:
        return template_spec()

    def view_intake_sample(self) -> dict:
        """Put the synthetic county's own export in the intake folder, as if uploaded, so a
        visitor without a file can try the mapping step."""
        if INTAKE_DIR.exists():
            shutil.rmtree(INTAKE_DIR)
        INTAKE_DIR.mkdir(parents=True)
        for path in self.source.glob("*.csv"):
            shutil.copyfile(path, INTAKE_DIR / path.name)
        return self.view_intake_files()

    def view_intake_clear(self) -> dict:
        """Empty the intake folder, before the page writes a visitor's uploaded files into it."""
        if INTAKE_DIR.exists():
            shutil.rmtree(INTAKE_DIR)
        INTAKE_DIR.mkdir(parents=True)
        return {"folder": str(INTAKE_DIR)}

    def view_intake_files(self) -> dict:
        """What was uploaded (the page writes the files into INTAKE_DIR first) and a
        suggested mapping onto the template, for the visitor to check."""
        if not INTAKE_DIR.exists() or not any(INTAKE_DIR.glob("*.csv")):
            raise DemoError("upload at least one .csv file")
        suggestion = suggest_mapping(INTAKE_DIR)
        return {"files": suggestion.pop("files"), "suggestion": suggestion}

    def _dry_run(self, mapping: dict, sector: str, client_name: str):
        if sector not in sector_ids():
            raise DemoError(f"{sector!r} is not a sector")
        adapter = make_adapter(
            TEMPLATE_SOURCE, mapping=mapping, client_name=client_name, sector=sector
        )
        try:
            return adapter, adapter.load(INTAKE_DIR)
        except MappingError:
            raise
        except Exception as exc:  # whatever the adapter could not read
            raise DemoError(f"the files could not be read; nothing was changed: {exc}") from None

    def view_intake_preview(
        self, mapping: dict, sector: str = "public_sector", client_name: str = "Your organization"
    ) -> dict:
        """What the mapping would load, without loading it. As PUT /intake/mapping."""
        adapter, staged = self._dry_run(mapping, sector, client_name)
        report = adapter.report.as_dict()
        return {
            "mapping": parse_mapping(mapping).as_dict(),
            "ready_to_commit": bool(staged.employees and staged.actions),
            "counts": {
                "employees": len(staged.employees),
                "actions": len(staged.actions),
                "admin_leave_periods": len(staged.leave_periods),
                "appeals": len(staged.appeals),
                "separations": len(staged.separations),
            },
            "actions_that_would_be_excluded": report["excluded_actions"],
            "codes_to_translate": codes_to_translate(INTAKE_DIR, mapping),
            "validation": {**report, "issues": report["issues"][:200]},
        }

    def view_intake_commit(
        self, mapping: dict, sector: str = "public_sector", client_name: str = "Your organization"
    ) -> dict:
        """Make the uploaded files, read through the mapping, the data every view uses."""
        adapter, staged = self._dry_run(mapping, sector, client_name)
        if not staged.employees or not staged.actions:
            raise DemoError("there are no usable employee or discipline records; nothing changed")
        state = EngineState(client_name=client_name, sector=sector)
        state.load(INTAKE_DIR, source=TEMPLATE_SOURCE, mapping=mapping)
        self.state, self.synthetic = state, False
        return self.view_meta()

    def view_reset(self) -> dict:
        """Back to the synthetic county, with the default figures."""
        self.__init__(self.source)
        return self.view_meta()
