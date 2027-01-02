"""FastAPI service -- the engine's interface.

This is the only way into the engine. The Streamlit app talks to these endpoints over HTTP
and never imports `wri_engine`, which is what makes the UI replaceable without touching the
cost logic.

Access control
--------------
Every data endpoint receives a `Ctx` (see `wri_engine.api.context`) that says who is calling,
in which engagement, and with what role. In a licensed installation that comes from the
caller's sign-in and their membership of the engagement in the URL
(`/engagements/{engagement_id}/...`). Enforcement happens here -- an `executive` asking for a
record drill-down gets 403 from this layer, not a hidden button.

In demo mode (`WRI_AUTH_MODE=demo`) the same endpoints are also served without the
engagement prefix, the role comes from the `X-WRI-Role` header, and the only data is the
synthetic county.

Every request is written to the append-only audit log before its response is built.
"""

from __future__ import annotations

import dataclasses
import json
import re
import shutil
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import (
    APIRouter,
    Body,
    Depends,
    FastAPI,
    File,
    HTTPException,
    Query,
    Response,
    UploadFile,
)
from pydantic import BaseModel, Field

from wri_engine import __version__
from wri_engine.access.audit import AuditLog
from wri_engine.access.roles import (
    CAPABILITIES,
    AccessDenied,
    Capability,
    allows,
    project_identifier,
    project_named_colleagues,
    pseudonymize,
    require,
)
from wri_engine.adapters.template import (
    SOURCE_ID as TEMPLATE_SOURCE,
)
from wri_engine.adapters.template import (
    MappingError,
    codes_to_translate,
    parse_mapping,
    suggest_mapping,
    template_spec,
    template_zip,
)
from wri_engine.aggregation.rollups import (
    DIMENSIONS,
    build_matrix,
    fte_denominators,
    summarize,
    window_years,
)
from wri_engine.aggregation.suppression import release_together
from wri_engine.api.context import Ctx, Runtime, get_ctx
from wri_engine.api.licensing import require_within_size
from wri_engine.api.state import ADAPTERS, NoDataset, Workspaces, make_adapter, write_marker
from wri_engine.classification.intake import (
    LETTERS_DIR,
    UNCLASSIFIED,
    UNCLASSIFIED_LABEL,
    current_proposer,
    lowest_score_first,
    models_in,
)
from wri_engine.classification.review import APPROVED, CORRECTED, Decision, standings
from wri_engine.classification.rules import NEEDS_REVIEW
from wri_engine.classification.text import READABLE_SUFFIXES
from wri_engine.costing.assumptions import MissingAssumptionError
from wri_engine.costing.rates import DECIDING_OFFICIAL, SUPERVISOR, colleague_phrase
from wri_engine.detection import (
    BY_MISCONDUCT,
    OVERALL,
    DriftReport,
    HotspotReport,
    drift_counts,
    employee_years,
    find_drift,
    find_hotspots,
    halves,
    load_detection_settings,
    unit_counts,
)
from wri_engine.interventions import (
    Appraisal,
    Intervention,
    InvalidIntervention,
    KeptAppraisal,
    appraise,
    clean_text,
    compare,
    finding_problems,
    load_causes,
    unit_baseline,
)
from wri_engine.interventions.appraisal import ASSUMES as APPRAISAL_ASSUMES
from wri_engine.interventions.library import (
    fields_from_library,
    load_library,
    placeholder_note,
)
from wri_engine.orgconfig import default_org_config
from wri_engine.paths import SYNTHETIC_DIR
from wri_engine.reporting import (
    Branding,
    InterventionSection,
    OverrideRow,
    PatternSection,
    ReportContent,
    build_interventions,
    build_patterns,
    build_records,
    build_report,
    render_pdf,
    render_xlsx,
)
from wri_engine.schema import COMPONENT_LABELS, OCCUPATION_GROUP_LABELS, CostComponent
from wri_engine.sectors import get_pack
from wri_engine.settings import Settings
from wri_engine.store import Store

CAPTION = (
    "Synthetic data for a fictional county. Cost figures reflect documented assumptions, "
    "not measured agency costs."
)

router = APIRouter()
ENGAGEMENT_CAPTION = (
    "Cost figures reflect the data supplied for this engagement and its documented "
    "assumptions. Review the assumptions and overrides before relying on a figure."
)
AUDIT = AuditLog()


def _caption(ctx: Ctx) -> str:
    return ENGAGEMENT_CAPTION if ctx.engagement else CAPTION


def _summary(ctx: Ctx, run) -> dict:
    """The headline figures, labelled for what they are: synthetic in the demo, the client's
    own data in an engagement."""
    out = summarize(run, ctx.state.dataset, min_cell_size=ctx.state.min_cell_size)
    out["agency_note"] = _caption(ctx)
    return out


def _agency(ctx: Ctx) -> str:
    return ctx.engagement.client_name if ctx.engagement else ctx.state.agency_name


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _filters(raw: str | None) -> dict[str, list[str]]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise HTTPException(400, f"filters must be a JSON object: {exc}") from None
    if not isinstance(parsed, dict):
        raise HTTPException(400, "filters must be a JSON object of dimension -> values")
    out: dict[str, list[str]] = {}
    for key, value in parsed.items():
        if key not in DIMENSIONS:
            raise HTTPException(
                400, f"{key!r} is not a filter dimension. Available: {sorted(DIMENSIONS)}"
            )
        out[key] = [str(v) for v in (value if isinstance(value, list) else [value])]
    return out


def _audit(ctx: Ctx, endpoint: str, **fields) -> None:
    AUDIT.record(
        role=str(ctx.role),
        user=ctx.user_label,
        engagement=ctx.engagement_id,
        endpoint=endpoint,
        **fields,
    )


def _guard(ctx: Ctx, capability: Capability, endpoint: str, filters: dict | None = None) -> None:
    try:
        require(ctx.role, capability)
    except AccessDenied as exc:
        _audit(
            ctx,
            endpoint,
            outcome="denied",
            filters=filters or {},
            detail={"capability": str(capability)},
        )
        raise HTTPException(403, str(exc)) from None


# ---------------------------------------------------------------------------
# meta
# ---------------------------------------------------------------------------
@router.get("/meta", tags=["meta"])
def meta(ctx: Ctx = Depends(get_ctx)) -> dict:
    role, state = ctx.role, ctx.state
    state.ensure_loaded()
    _audit(ctx, "/meta")
    return {
        "agency": _agency(ctx),
        "synthetic": ctx.engagement is None,
        "engagement": (
            {
                "id": ctx.engagement.id,
                "name": ctx.engagement.name,
                "sector": ctx.engagement.sector,
                "occupation_group": ctx.engagement.occupation_group,
                "license": ctx.license.as_dict() if ctx.license else None,
                "status": ctx.engagement.status,
            }
            if ctx.engagement
            else None
        ),
        "caption": _caption(ctx),
        #: Which cost model priced the figures in this workspace. It comes from the
        #: engagement record, never from the caller.
        "cost_model": state.sector,
        "as_of": state.as_of.isoformat() if state.as_of else None,
        "source_id": state.source_id,
        "min_cell_size": state.min_cell_size,
        "role": str(role),
        "capabilities": sorted(str(c) for c in CAPABILITIES[role]),
        "dimensions": DIMENSIONS,
        "manifest": state.manifest,
    }


# ---------------------------------------------------------------------------
# datasets
# ---------------------------------------------------------------------------
class LoadRequest(BaseModel):
    path: str | None = Field(
        None, description="Demo mode only: a folder inside the synthetic data directory"
    )
    source: str | None = Field(
        None, description="Adapter id. Blank reloads the files the way they were last loaded."
    )


#: Upload names are restricted to plain file names with these extensions.
_UPLOAD_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\.(csv|json)$")


def _demo_path(raw: str | None) -> Path | None:
    """Demo mode may point the loader at a folder, but only inside the synthetic data
    directory. Anything else on the server's disk is off limits."""
    if raw is None:
        return None
    path = Path(raw).expanduser().resolve()
    root = SYNTHETIC_DIR.resolve()
    if path != root and root not in path.parents:
        raise HTTPException(400, "path must be inside the synthetic data directory")
    return path


def _load_response(ctx: Ctx, report) -> dict:
    state = ctx.state
    return {
        "source_id": state.source_id,
        "path": str(state.source_path),
        "as_of": state.as_of.isoformat(),
        "counts": {
            "employees": len(state.dataset.employees),
            "actions": len(state.dataset.actions),
            "admin_leave_periods": len(state.dataset.leave_periods),
            "appeals": len(state.dataset.appeals),
            "separations": len(state.dataset.separations),
            "assignments": len(state.dataset.assignments),
        },
        "validation": report.as_dict(),
    }


@router.post("/datasets/load", tags=["datasets"])
def load_dataset(
    body: LoadRequest = Body(default=LoadRequest()), ctx: Ctx = Depends(get_ctx)
) -> dict:
    """Run the adapter and its validation rules on the files already in this workspace.
    Returns the full validation report."""
    state = ctx.state
    _guard(ctx, Capability.MANAGE_DATA, "/datasets/load")
    _audit(ctx, "/datasets/load", detail=body.model_dump())
    if body.source is not None and body.source not in ADAPTERS:
        raise HTTPException(400, f"unknown source {body.source!r}. Available: {sorted(ADAPTERS)}")
    if ctx.engagement is not None:
        if body.path is not None:
            raise HTTPException(
                400, "an engagement loads its own uploaded files; `path` is not accepted"
            )
        path = None
    else:
        path = _demo_path(body.path)
    try:
        report = state.load(path, body.source)
    except FileNotFoundError as exc:
        raise HTTPException(409, f"source files are missing or incomplete: {exc}") from None
    return _load_response(ctx, report)


async def _read_uploads(ctx: Ctx, files: list[UploadFile]) -> dict[str, bytes]:
    """Read uploaded files into memory after checking their names and sizes."""
    names = [f.filename or "" for f in files]
    bad = [n for n in names if not _UPLOAD_NAME.match(n)]
    if bad or len(set(names)) != len(names):
        raise HTTPException(
            400,
            "file names must be unique plain names ending in .csv or .json; rejected: "
            + ", ".join(repr(n) for n in bad or names),
        )
    payloads: dict[str, bytes] = {}
    for upload in files:
        data = await upload.read(ctx.max_upload_bytes + 1)
        if len(data) > ctx.max_upload_bytes:
            raise HTTPException(413, f"{upload.filename} is larger than the upload limit")
        payloads[upload.filename] = data
    return payloads


def _replace_files(directory: Path, payloads: dict[str, bytes]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for old in directory.iterdir():
        if old.is_file():
            old.unlink()
    for name, data in payloads.items():
        (directory / name).write_bytes(data)


def _dry_run(ctx: Ctx, directory: Path, source: str, mapping: dict | None):
    """Load a folder without touching the engagement's current dataset. Returns the adapter
    and what it read."""
    adapter = make_adapter(
        source,
        mapping=mapping,
        client_name=ctx.state.client_name,
        sector=ctx.state.sector,
        occupation_group=ctx.state.occupation_group,
        decisions=ctx.state.decisions.latest() if source == TEMPLATE_SOURCE else None,
        proposer=current_proposer(ctx.state.classification_dir),
    )
    try:
        return adapter, adapter.load(directory)
    except MappingError:
        raise
    except Exception as exc:  # whatever the adapter could not read
        raise HTTPException(
            422, f"the files could not be read; nothing was changed: {exc}"
        ) from None


def _require_usable(adapter, staged) -> None:
    """The adapters report problems rather than raising, so a load with no usable employee
    or discipline records is refused here, with its reasons."""
    if not staged.employees or not staged.actions:
        raise HTTPException(
            422,
            {
                "message": (
                    "there are no usable employee or discipline records; nothing was changed"
                ),
                "counts_by_rule": adapter.report.as_dict()["counts_by_rule"],
                "first_issues": [i.as_dict() for i in adapter.report.issues[:10]],
            },
        )


def _usage(ctx: Ctx, event: str, **detail) -> None:
    """Note something in the usage log. Counts only; the walkthrough keeps no log."""
    if ctx.store is not None and ctx.engagement is not None:
        ctx.store.record_usage(
            event,
            engagement_id=ctx.engagement.id,
            key_id=ctx.license.key_id if ctx.license else None,
            detail=detail,
        )


def _commit(ctx: Ctx, staging: Path, source: str, mapping: dict | None, staged=None) -> dict:
    """Make the staged files the engagement's dataset, recording how they are read."""
    if staged is not None and ctx.license is not None:
        # Before a single file is replaced: a dataset the key does not cover changes nothing.
        require_within_size(ctx.license, len(staged.employees))
    target = ctx.state.default_source
    for old in target.iterdir():
        if old.is_file():
            old.unlink()
    for new in staging.iterdir():
        if new.is_file():
            shutil.copyfile(new, target / new.name)
    # Decision letters travel with the export they belong to.
    letters_out, letters_in = target / LETTERS_DIR, staging / LETTERS_DIR
    if letters_out.is_dir():
        for old in letters_out.iterdir():
            if old.is_file():
                old.unlink()
    if letters_in.is_dir():
        letters_out.mkdir(exist_ok=True)
        for new in letters_in.iterdir():
            if new.is_file():
                shutil.copyfile(new, letters_out / new.name)
    write_marker(target, source, mapping)
    response = _load_response(ctx, ctx.state.load())
    _usage(
        ctx,
        "dataset_loaded",
        employees=len(ctx.state.dataset.employees),
        actions=len(ctx.state.dataset.actions),
    )
    return response


def _engagement_only(ctx: Ctx, what: str) -> None:
    if ctx.engagement is None:
        raise HTTPException(400, f"{what} belongs to an engagement; demo mode has none")


@router.post("/datasets/upload", tags=["datasets"])
async def upload_dataset(
    files: list[UploadFile] = File(..., description="The source export files"),
    source: str = Query(
        "county_hr_csv",
        description="`wri_template` for files already in the WRI intake template layout",
    ),
    ctx: Ctx = Depends(get_ctx),
) -> dict:
    """Replace this engagement's dataset in one step, for files already in a layout the
    engine knows. A client export in its own layout goes through `/intake/...` instead."""
    _guard(ctx, Capability.MANAGE_DATA, "/datasets/upload")
    _engagement_only(ctx, "an upload")
    if source not in ADAPTERS:
        raise HTTPException(400, f"unknown source {source!r}. Available: {sorted(ADAPTERS)}")
    payloads = await _read_uploads(ctx, files)
    _audit(
        ctx,
        "/datasets/upload",
        detail={"files": {n: len(d) for n, d in payloads.items()}, "source": source},
    )
    # Stage the new files and prove they can be read before the engagement's current files
    # are touched, so a bad upload never destroys a good dataset.
    staging = ctx.state.default_source.parent / "incoming"
    shutil.rmtree(staging, ignore_errors=True)
    try:
        _replace_files(staging, payloads)
        adapter, staged = _dry_run(ctx, staging, source, None)
        _require_usable(adapter, staged)
        return _commit(ctx, staging, source, None, staged)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


# ---------------------------------------------------------------------------
# intake: a client export in its own layout
# ---------------------------------------------------------------------------
@router.get("/intake/template", tags=["intake"])
def intake_template(ctx: Ctx = Depends(get_ctx)) -> dict:
    """The standard intake template: every table and field, what it means, what is required
    and which values are allowed."""
    _guard(ctx, Capability.VIEW_AGGREGATES, "/intake/template")
    return template_spec()


@router.get("/intake/template.zip", tags=["intake"])
def intake_template_zip(ctx: Ctx = Depends(get_ctx)) -> Response:
    """Blank template files and a plain-language field guide, to send to a client."""
    _guard(ctx, Capability.VIEW_AGGREGATES, "/intake/template.zip")
    _audit(ctx, "/intake/template.zip")
    return Response(
        template_zip(),
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="wri_intake_template.zip"'},
    )


def _draft_mapping(ctx: Ctx) -> dict | None:
    path = ctx.workspaces.draft_mapping_file(ctx.engagement.id)
    return json.loads(path.read_text()) if path.exists() else None


def _intake_view(ctx: Ctx) -> dict:
    directory = ctx.workspaces.intake_dir(ctx.engagement.id)
    if not directory.exists() or not any(directory.glob("*.csv")):
        return {"files": {}, "draft_mapping": _draft_mapping(ctx), "suggestion": None}
    suggestion = suggest_mapping(directory)
    return {
        "files": suggestion.pop("files"),
        "draft_mapping": _draft_mapping(ctx),
        "suggestion": suggestion,
    }


@router.get("/intake", tags=["intake"])
def intake_status(ctx: Ctx = Depends(get_ctx)) -> dict:
    """What has been uploaded for mapping, the saved draft mapping, and a suggested one."""
    _guard(ctx, Capability.MANAGE_DATA, "/intake")
    _engagement_only(ctx, "intake")
    _audit(ctx, "/intake")
    return _intake_view(ctx)


@router.post("/intake/files", tags=["intake"])
async def intake_files(
    files: list[UploadFile] = File(..., description="The client's export, as received"),
    ctx: Ctx = Depends(get_ctx),
) -> dict:
    """Upload a client export in whatever layout it arrived in. Nothing is costed and the
    engagement's current dataset is untouched. The reply lists the columns found and a
    suggested mapping onto the template to review."""
    _guard(ctx, Capability.MANAGE_DATA, "/intake/files")
    _engagement_only(ctx, "intake")
    payloads = await _read_uploads(ctx, files)
    if not any(name.lower().endswith(".csv") for name in payloads):
        raise HTTPException(400, "upload at least one .csv file")
    _audit(ctx, "/intake/files", detail={"files": {n: len(d) for n, d in payloads.items()}})
    _replace_files(ctx.workspaces.intake_dir(ctx.engagement.id), payloads)
    ctx.workspaces.draft_mapping_file(ctx.engagement.id).unlink(missing_ok=True)
    return _intake_view(ctx)


class MappingRequest(BaseModel):
    mapping: dict = Field(..., description="See `suggested_mapping` from /intake/files")


def _preview(ctx: Ctx, mapping: dict) -> tuple[dict, bool]:
    directory = ctx.workspaces.intake_dir(ctx.engagement.id)
    if not directory.exists() or not any(directory.glob("*.csv")):
        raise HTTPException(409, "upload the client's files to /intake/files first")
    try:
        adapter, staged = _dry_run(ctx, directory, TEMPLATE_SOURCE, mapping)
    except MappingError as exc:
        raise HTTPException(400, f"the mapping is not valid: {exc}") from None
    report = adapter.report.as_dict()
    usable = bool(staged.employees and staged.actions)
    return (
        {
            "ready_to_commit": usable,
            "counts": {
                "employees": len(staged.employees),
                "actions": len(staged.actions),
                "admin_leave_periods": len(staged.leave_periods),
                "appeals": len(staged.appeals),
                "separations": len(staged.separations),
                "assignments": len(staged.assignments),
            },
            "actions_that_would_be_excluded": report["excluded_actions"],
            "codes_by_classifier": len(getattr(adapter, "coded", [])),
            "codes_to_translate": codes_to_translate(directory, mapping),
            "validation": {**report, "issues": report["issues"][:200]},
        },
        usable,
    )


@router.put("/intake/mapping", tags=["intake"])
def intake_mapping(body: MappingRequest, ctx: Ctx = Depends(get_ctx)) -> dict:
    """Save a draft mapping and see what it would load. Nothing is committed: repeat until
    the preview is right."""
    _guard(ctx, Capability.MANAGE_DATA, "/intake/mapping")
    _engagement_only(ctx, "intake")
    preview, _ = _preview(ctx, body.mapping)
    normalized = parse_mapping(body.mapping).as_dict()
    ctx.workspaces.draft_mapping_file(ctx.engagement.id).write_text(
        json.dumps(normalized, indent=2, sort_keys=True)
    )
    _audit(ctx, "/intake/mapping", detail={"ready_to_commit": preview["ready_to_commit"]})
    return {"mapping": normalized, **preview}


@router.post("/intake/commit", tags=["intake"])
def intake_commit(ctx: Ctx = Depends(get_ctx)) -> dict:
    """Make the uploaded files, read through the saved mapping, this engagement's dataset."""
    _guard(ctx, Capability.MANAGE_DATA, "/intake/commit")
    _engagement_only(ctx, "intake")
    mapping = _draft_mapping(ctx)
    if mapping is None:
        raise HTTPException(409, "save a mapping with PUT /intake/mapping first")
    directory = ctx.workspaces.intake_dir(ctx.engagement.id)
    adapter, staged = _dry_run(ctx, directory, TEMPLATE_SOURCE, mapping)
    _require_usable(adapter, staged)
    _audit(ctx, "/intake/commit", detail={"files": sorted(p.name for p in directory.iterdir())})
    return _commit(ctx, directory, TEMPLATE_SOURCE, mapping, staged)


# ---------------------------------------------------------------------------
# the classifier: letters, the codes it assigned, a person's checks, training
# ---------------------------------------------------------------------------
_LETTER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,100}\.(docx|pdf|txt)$", re.I)
MAX_CUSTOM_LABEL = 80
CLASSIFIER_NOTE = (
    "Where the export gave no standard misconduct code, the classifier coded the record from "
    "its words, and the action is costed under that code. Text that fits none of the twelve "
    "categories is costed as Unclassified. A person may check any code and correct it; a "
    "correction wins from then on. Results on synthetic records show the pipeline works, not "
    "that it is accurate on real records."
)


@router.post("/intake/letters", tags=["intake"])
async def intake_letters(
    files: list[UploadFile] = File(..., description="Decision letters: .docx, .pdf or .txt"),
    ctx: Ctx = Depends(get_ctx),
) -> dict:
    """Upload the decision letters that go with the client's export. Each is matched to its
    action by file name (`A00123.pdf`) or by the one action id its text contains, and read
    when the export is loaded. They replace any letters uploaded before, and are kept with
    the client's files, never in the database."""
    _guard(ctx, Capability.MANAGE_DATA, "/intake/letters")
    _engagement_only(ctx, "intake")
    names = [f.filename or "" for f in files]
    bad = [n for n in names if not _LETTER_NAME.match(n)]
    if bad or len({n.lower() for n in names}) != len(names):
        raise HTTPException(
            400,
            "letter names must be unique plain names ending in "
            + ", ".join(READABLE_SUFFIXES)
            + "; rejected: "
            + ", ".join(repr(n) for n in bad or names),
        )
    payloads: dict[str, bytes] = {}
    for upload in files:
        data = await upload.read(ctx.max_upload_bytes + 1)
        if len(data) > ctx.max_upload_bytes:
            raise HTTPException(413, f"{upload.filename} is larger than the upload limit")
        payloads[upload.filename] = data
    _audit(ctx, "/intake/letters", detail={"letters": len(payloads)})
    _replace_files(ctx.workspaces.intake_dir(ctx.engagement.id) / LETTERS_DIR, payloads)
    return {"letters": sorted(payloads), "count": len(payloads)}


def _masker(ctx: Ctx):
    """Pseudonymize every employee id in a piece of client text, for a role that may not
    see real identifiers. A letter is addressed to a person; the list of codes is not."""
    if allows(ctx.role, Capability.VIEW_REAL_IDENTIFIERS):
        return lambda text: text
    state = ctx.state
    ids = {e.employee_id for e in state.dataset.employees}
    ids |= {c.case.export.get("employee_id", "") for c in state.coded}
    ids.discard("")
    if not ids:
        return lambda text: text
    pattern = re.compile(
        r"(?<![A-Za-z0-9])("
        + "|".join(re.escape(i) for i in sorted(ids, key=len, reverse=True))
        + r")(?![A-Za-z0-9])"
    )
    return lambda text: pattern.sub(lambda m: pseudonymize(m.group(1)), text) if text else text


def _category_labels() -> dict[str, str]:
    labels = {c.id: c.label for c in default_org_config().misconduct_categories.values()}
    return labels | {UNCLASSIFIED: UNCLASSIFIED_LABEL}


def _coded_item(item, mask, labels: dict[str, str]) -> dict:
    case, proposal = item.case, item.proposal
    letters = []
    for letter in case.letters:
        shown = letter.as_dict()
        for fact in (shown["facts"] or {}).values():
            if fact:
                fact["value"], fact["source"] = mask(fact["value"]), mask(fact["source"])
        letters.append(shown)
    return {
        "action_id": case.action_id,
        "client_code": mask(case.raw_code),
        "narrative": mask(case.narrative),
        "export": {k: v for k, v in case.export.items() if k != "employee_id"},
        "letters": letters,
        "category": item.category,
        "category_label": labels.get(item.category, item.category),
        "proposal": {
            **proposal.as_dict(),
            "evidence": [mask(w) for w in proposal.evidence],
        },
    }


def _classifier_settings(ctx: Ctx) -> list[str]:
    return [s for s in ctx.state.model_settings.unreviewed if s.startswith("classifier_")]


@router.get("/classification/codes", tags=["classification"])
def classification_codes(
    limit: int = Query(200, ge=1, le=2000), ctx: Ctx = Depends(get_ctx)
) -> dict:
    """The codes the classifier gave records whose export had no standard code, the least
    certain first, each with the words it rested on and what its letters say. Every one is
    already costed under its code; a person may check and correct any of them."""
    _guard(ctx, Capability.VIEW_RECORDS, "/classification/codes")
    state = ctx.state
    state.ensure_loaded()
    coded = lowest_score_first(state.coded)
    _audit(ctx, "/classification/codes", detail={"coded": len(coded)})
    mask, labels = _masker(ctx), _category_labels()
    return {
        "coded": len(coded),
        "unclassified": sum(c.category == UNCLASSIFIED for c in coded),
        "shown": min(limit, len(coded)),
        "items": [_coded_item(c, mask, labels) for c in coded[:limit]],
        "proposer": state.proposer.describe() if state.proposer else None,
        "categories": [
            {"id": c.id, "label": c.label, "subtypes": list(c.subtypes)}
            for c in default_org_config().misconduct_categories.values()
        ]
        + [{"id": UNCLASSIFIED, "label": UNCLASSIFIED_LABEL, "subtypes": []}],
        "unreviewed_settings": _classifier_settings(ctx),
        "note": CLASSIFIER_NOTE,
    }


class CodeDecision(BaseModel):
    action_id: str
    category: str | None = Field(
        None, description="A standard misconduct category id, or `unclassified`"
    )
    custom_label: str | None = Field(
        None,
        description="Instead of a category: one the client uses that is not among the "
        "standard twelve (theft, say). Kept as the client's own category.",
    )
    subtype: str | None = None
    secondary: list[str] = Field(default_factory=list, max_length=11)


class DecisionsRequest(BaseModel):
    decisions: list[CodeDecision] = Field(..., min_length=1, max_length=500)


def _check_decision(body: CodeDecision, pending: dict) -> tuple[str, str | None, bool]:
    taxonomy = default_org_config().misconduct_categories
    if body.action_id not in pending:
        raise HTTPException(409, f"{body.action_id} was not coded by the classifier")
    if (body.category is None) == (body.custom_label is None):
        raise HTTPException(400, f"{body.action_id}: give a category or a custom label, not both")
    if body.custom_label is not None:
        label = " ".join(body.custom_label.split())
        if not label or len(label) > MAX_CUSTOM_LABEL:
            raise HTTPException(
                400,
                f"{body.action_id}: a custom label is one line of {MAX_CUSTOM_LABEL} characters",
            )
        standard = {c.label.lower(): c.id for c in taxonomy.values()} | {i: i for i in taxonomy}
        if label.lower() in standard:
            raise HTTPException(400, f"{label!r} is a standard category: choose it by id")
        category, custom = label, True
    else:
        if body.category != UNCLASSIFIED and body.category not in taxonomy:
            raise HTTPException(
                400,
                f"{body.category!r} is not a misconduct category; choose one of the twelve, "
                f"or {UNCLASSIFIED!r}",
            )
        category, custom = body.category, False
        if body.subtype is not None and (
            category == UNCLASSIFIED or body.subtype not in taxonomy[category].subtypes
        ):
            raise HTTPException(400, f"{body.subtype!r} is not a subtype of {category}")
    strangers = [c for c in body.secondary if c not in taxonomy or c == category]
    if strangers:
        raise HTTPException(400, f"not a secondary charge here: {', '.join(strangers)}")
    return category, body.subtype, custom


@router.post("/classification/decisions", tags=["classification"])
def classification_decide(body: DecisionsRequest, ctx: Ctx = Depends(get_ctx)) -> dict:
    """A person's check of codes the classifier gave: confirmed, or corrected. Each is kept,
    with who chose it and when; a correction moves the action to the chosen code."""
    _guard(ctx, Capability.VIEW_RECORDS, "/classification/decisions")
    state = ctx.state
    state.ensure_loaded()
    pending = {c.case.action_id: c for c in state.coded}
    if len({d.action_id for d in body.decisions}) != len(body.decisions):
        raise HTTPException(400, "each action may be decided once per request")
    at = datetime.now(UTC).isoformat(timespec="seconds")
    made = []
    for entry in body.decisions:
        category, subtype, custom = _check_decision(entry, pending)
        item = pending[entry.action_id]
        same = not custom and category == item.category
        made.append(
            Decision(
                action_id=entry.action_id,
                text_fingerprint=item.case.fingerprint,
                proposal=item.proposal.as_dict(),
                category=category,
                subtype=subtype,
                secondary=tuple(sorted(set(entry.secondary))),
                how=APPROVED if same else CORRECTED,
                decided_by=_entered_by(ctx),
                decided_at=at,
                custom=custom,
            )
        )
    _audit(
        ctx,
        "/classification/decisions",
        detail={
            "approved": sum(d.how == APPROVED for d in made),
            "corrected": sum(d.how == CORRECTED for d in made),
        },
    )
    state.decide(made)
    return {
        "decided": len(made),
        "approved": sum(d.how == APPROVED for d in made),
        "corrected": sum(d.how == CORRECTED for d in made),
        "still_unchecked": len(state.coded),
    }


class TrainRequest(BaseModel):
    seed: int = Field(0, description="The seed for the held-out draw and the model")


def _models_listed(ctx: Ctx) -> list[dict]:
    listed = []
    for model in models_in(ctx.state.classification_dir):
        test = model.meta.get("test") or {}
        listed.append(
            {
                "proposer": model.proposer_id,
                "trained_on": model.meta.get("trained_on"),
                "engine_version": model.meta.get("engine_version"),
                "examples": model.meta.get("examples"),
                "data_fingerprint": model.meta.get("data_fingerprint"),
                "adopted": bool(model.meta.get("adopted")),
                "held_out_records": test.get("held_out_records"),
                "rules_macro_f1": (test.get("rules") or {}).get("macro_f1"),
                "model_macro_f1": (test.get("model") or {}).get("macro_f1"),
            }
        )
    return listed


@router.post("/classification/train", tags=["classification"])
def classification_train(
    body: TrainRequest = Body(default=TrainRequest()), ctx: Ctx = Depends(get_ctx)
) -> dict:
    """Train a model on this client's coded records, and test it against the keyword rules
    on records it did not see. It is kept either way, with its results; it codes the
    records from then on only if it beat the rules."""
    _guard(ctx, Capability.MANAGE_DATA, "/classification/train")
    state = ctx.state
    try:
        result = state.train_classifier(
            seed=body.seed, trained_on=datetime.now(UTC).date().isoformat()
        )
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from None
    _audit(
        ctx,
        "/classification/train",
        detail={"examples": result.trained.meta["examples"], "adopted": result.model_beats_rules},
    )
    return {
        **result.as_dict(),
        "adopted": result.model_beats_rules,
        "proposer": result.trained.proposer_id if result.model_beats_rules else "keyword_rules",
        "kept": state.classification_dir is not None,
        "unreviewed_settings": _classifier_settings(ctx),
        "note": CLASSIFIER_NOTE,
    }


@router.get("/classification/status", tags=["classification"])
def classification_status(ctx: Ctx = Depends(get_ctx)) -> dict:
    """What codes this client's records, how many it coded, and how its codes have held up
    where a person checked them."""
    _guard(ctx, Capability.VIEW_RECORDS, "/classification/status")
    state = ctx.state
    state.ensure_loaded()
    _audit(ctx, "/classification/status")
    proposer = state.proposer or current_proposer(state.classification_dir)
    everything = state.decisions.everything()
    labels = _category_labels()
    held_up = standings(everything, proposer.id, [*labels, NEEDS_REVIEW])
    return {
        "coded": len(state.coded),
        "unclassified": sum(c.category == UNCLASSIFIED for c in state.coded),
        "checked": len({d.action_id for d in everything}),
        "coded_records_with_words": len(state.labelled),
        "proposer": proposer.describe(),
        "standings": [
            {**s.as_dict(), "label": labels.get(s.category, labels[UNCLASSIFIED])} for s in held_up
        ],
        "models": _models_listed(ctx),
        "unreviewed_settings": _classifier_settings(ctx),
        "note": CLASSIFIER_NOTE,
    }


@router.get("/datasets/validation", tags=["datasets"])
def validation(ctx: Ctx = Depends(get_ctx)) -> dict:
    """The data quality panel: what failed validation and how many actions it excluded."""
    state = ctx.state
    state.ensure_loaded()
    _audit(ctx, "/datasets/validation")
    run = state.run()
    report = state.report.as_dict()
    report["actions_costed"] = len(run.action_costs)
    report["actions_incomplete_cost"] = run.incomplete_count
    if ctx.engagement is None:
        report["injected_issues_note"] = (
            "The synthetic generator deliberately seeds malformed rows so these rules have "
            "something to catch. See src/wri_engine/generator/README.md."
        )
    return report


# ---------------------------------------------------------------------------
# costs
# ---------------------------------------------------------------------------
@router.get("/costs/matrix", tags=["costs"])
def cost_matrix(
    rows: str = Query("role_family"),
    cols: str = Query("misconduct_category"),
    filters: str | None = Query(None, description='JSON object, e.g. {"year": ["2025"]}'),
    mode: str = Query("base", pattern="^(low|base|high)$"),
    ctx: Ctx = Depends(get_ctx),
) -> dict:
    """The cost matrix, with suppression already applied. Suppressed cells carry no money."""
    state = ctx.state
    parsed = _filters(filters)
    _guard(ctx, Capability.VIEW_AGGREGATES, "/costs/matrix", parsed)
    _audit(
        ctx,
        "/costs/matrix",
        filters=parsed,
        detail={"rows": rows, "cols": cols, "mode": mode},
    )
    state.ensure_loaded()
    run = state.run(mode=mode)
    try:
        matrix = build_matrix(
            run,
            rows=rows,
            cols=cols,
            filters=parsed,
            min_cell_size=state.min_cell_size,
            ledger=ctx.ledger(),
            fte_by_row=fte_denominators(state.dataset, rows),
        )
    except KeyError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"caption": _caption(ctx), **matrix.as_dict()}


@router.get("/costs/summary", tags=["costs"])
def cost_summary(
    mode: str = Query("base", pattern="^(low|base|high)$"),
    ctx: Ctx = Depends(get_ctx),
) -> dict:
    """Headline figures for the executive summary page."""
    state = ctx.state
    _guard(ctx, Capability.VIEW_AGGREGATES, "/costs/summary")
    _audit(ctx, "/costs/summary", detail={"mode": mode})
    state.ensure_loaded()
    return {
        "caption": _caption(ctx),
        **_summary(ctx, state.run(mode=mode)),
    }


@router.get("/costs/actions", tags=["costs"])
def list_actions(
    filters: str | None = Query(None),
    mode: str = Query("base", pattern="^(low|base|high)$"),
    limit: int = Query(200, ge=1, le=2000),
    ctx: Ctx = Depends(get_ctx),
) -> dict:
    """Actions matching a filter, for the drill-down list. Role-gated."""
    role, state = ctx.role, ctx.state
    parsed = _filters(filters)
    _guard(ctx, Capability.VIEW_RECORDS, "/costs/actions", parsed)
    _audit(ctx, "/costs/actions", filters=parsed)
    state.ensure_loaded()
    from wri_engine.aggregation.rollups import matches

    run = state.run(mode=mode)
    selected = [ac for ac in run.action_costs if matches(ac, parsed)]
    selected.sort(key=lambda ac: ac.net, reverse=True)
    return {
        "caption": _caption(ctx),
        "count": len(selected),
        "actions": [
            {
                "action_id": ac.action_id,
                "employee": project_identifier(role, ac.employee_id),
                "net": str(ac.net),
                "gross": str(ac.gross),
                "offset": str(ac.offset),
                "cost_incomplete": ac.cost_incomplete,
                **{k: v for k, v in ac.dimensions.items() if k not in {"employee_id"}},
            }
            for ac in selected[:limit]
        ],
    }


def _explainer(ctx: Ctx):
    """A function that returns a piece of a line item's explanation as this caller may read
    it.

    A formula can name the supervisor or the deciding official by employee id. For a role
    that sees masked identifiers those are masked too, with the same code that person has
    everywhere else. Who could be named is read from the record, not guessed from the text.
    """
    role, dataset = ctx.role, ctx.state.dataset
    employees = dataset.employees_by_id()
    officials = {a.action_id: a.deciding_official_id for a in dataset.actions}

    def explain(item, text: str) -> str:
        named = []
        subject = employees.get(item.employee_id)
        if subject and subject.supervisor_id:
            named.append((SUPERVISOR, subject.supervisor_id))
        if officials.get(item.action_id):
            named.append((DECIDING_OFFICIAL, officials[item.action_id]))
        return project_named_colleagues(role, text, named, colleague_phrase)

    return explain


@router.get("/costs/actions/{action_id}", tags=["costs"])
def action_detail(
    action_id: str,
    mode: str = Query("base", pattern="^(low|base|high)$"),
    ctx: Ctx = Depends(get_ctx),
) -> dict:
    """Every line item behind one action, with its formula and the assumptions it used."""
    role, state = ctx.role, ctx.state
    _guard(ctx, Capability.VIEW_RECORDS, f"/costs/actions/{action_id}")
    _audit(
        ctx,
        "/costs/actions/{action_id}",
        detail={"action_id": action_id, "mode": mode},
    )
    state.ensure_loaded()
    action = state.run(mode=mode).by_action().get(action_id)
    if action is None:
        raise HTTPException(404, f"action {action_id!r} was not costed (unknown or excluded)")
    assumptions = state.effective_assumptions.with_mode(mode)
    used = sorted({a for item in action.line_items for a in item.assumption_ids})
    explain = _explainer(ctx)
    return {
        "caption": _caption(ctx),
        "action_id": action.action_id,
        "employee": project_identifier(role, action.employee_id),
        "dimensions": {k: v for k, v in action.dimensions.items() if k != "employee_id"},
        "gross": str(action.gross),
        "offset": str(action.offset),
        "net": str(action.net),
        "cost_incomplete": action.cost_incomplete,
        "line_items": [
            {
                **item.model_dump(mode="json"),
                "employee_id": project_identifier(role, item.employee_id),
                "formula": explain(item, item.formula),
                "inputs": {
                    key: explain(item, value) if isinstance(value, str) else value
                    for key, value in item.model_dump(mode="json")["inputs"].items()
                },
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
                "confidence": assumptions.get(aid).confidence,
                "status": assumptions.get(aid).status,
            }
            for aid in used
        ],
    }


# ---------------------------------------------------------------------------
# detection (Phase 2)
# ---------------------------------------------------------------------------
HOTSPOT_NOTE = (
    "A flag says a unit's discipline rate is higher than the same job's at other locations, "
    "by more than chance and by enough to matter. It does not say why, and it says nothing "
    "about any one person. The cost of the unit's actions comes from the cost baseline. "
    "The estimated excess cost is an estimate and is not part of the cost baseline."
)


@router.get("/detection/hotspots", tags=["detection"])
def detection_hotspots(
    by: str = Query(BY_MISCONDUCT, pattern=f"^({BY_MISCONDUCT}|{OVERALL})$"),
    mode: str = Query("base", pattern="^(low|base|high)$"),
    ctx: Ctx = Depends(get_ctx),
) -> dict:
    """Where discipline clusters: a type of misconduct, in a job, at a work location, whose
    rate stands out from the same job elsewhere, with what those actions cost in the
    baseline and what the difference is estimated to cost. `by=overall` counts every type
    of misconduct together.

    Every role that sees totals sees the flagged units. A role that sees records also gets
    the working: what was assessed and not flagged, and what could not be assessed. A
    totals-only reader's flagged units pass the same small-group rules as a cell of the
    cost matrix, and one that fails is withheld and counted. See
    `wri_engine.detection.hotspots`, "Who sees what".

    This reads the costing run and changes nothing in it.
    """
    state = ctx.state
    _guard(ctx, Capability.VIEW_AGGREGATES, "/detection/hotspots")
    full = allows(ctx.role, Capability.VIEW_RECORDS)
    _audit(
        ctx,
        "/detection/hotspots",
        detail={"by": by, "mode": mode, "detail": "full" if full else "flagged_only"},
    )
    state.ensure_loaded()
    report = _hotspot_report(state, state.run(mode=mode), by)
    body = report.as_dict() if full else report.for_totals_reader(ctx.ledger())
    return {"caption": _caption(ctx), "note": HOTSPOT_NOTE, **body}


def _hotspot_report(state, run, by: str) -> HotspotReport:
    """Detection over one costing run. Reads it; changes nothing in it."""
    decided = sorted(str(ac.dimensions["decision_date"]) for ac in run.action_costs)
    start = date.fromisoformat(decided[0]) if decided else None
    end = date.fromisoformat(decided[-1]) if decided else None
    exposure = employee_years(state.dataset, start, end) if decided else {}
    return find_hotspots(
        unit_counts(run, by),
        exposure,
        load_detection_settings(),
        by=by,
        min_people=state.min_cell_size,
        window_start=start,
        window_end=end,
    )


DRIFT_NOTE = (
    "A flag says a unit's rate went up between the earlier and the later half of the "
    "period, by more than the same type of misconduct went up in the rest of the "
    "organization, by more than chance and by enough to matter. It does not say why, and it "
    "says nothing about any one person. The cost in each half comes from the cost baseline. "
    "The estimated excess cost is an estimate and is not part of the cost baseline."
)


@router.get("/detection/drift", tags=["detection"])
def detection_drift(
    by: str = Query(BY_MISCONDUCT, pattern=f"^({BY_MISCONDUCT}|{OVERALL})$"),
    mode: str = Query("base", pattern="^(low|base|high)$"),
    ctx: Ctx = Depends(get_ctx),
) -> dict:
    """Where a type of misconduct is rising: a job at a work location whose rate in the
    later half of the period is higher than in the earlier half, by more than the same type
    rose in the rest of the organization, with what its actions cost in each half.

    Who sees what is as for `/detection/hotspots`: flagged units for every role that sees
    totals, under the small-group rules; the working for roles that see records. See
    `wri_engine.detection.drift`.

    This reads the costing run and changes nothing in it.
    """
    state = ctx.state
    _guard(ctx, Capability.VIEW_AGGREGATES, "/detection/drift")
    full = allows(ctx.role, Capability.VIEW_RECORDS)
    _audit(
        ctx,
        "/detection/drift",
        detail={"by": by, "mode": mode, "detail": "full" if full else "flagged_only"},
    )
    state.ensure_loaded()
    report = _drift_report(state, state.run(mode=mode), by)
    body = report.as_dict() if full else report.for_totals_reader(ctx.ledger())
    return {"caption": _caption(ctx), "note": DRIFT_NOTE, **body}


def _drift_report(state, run, by: str) -> DriftReport:
    """Drift over one costing run. Reads it; changes nothing in it."""
    decided = sorted(str(ac.dimensions["decision_date"]) for ac in run.action_costs)
    settings = load_detection_settings()
    if not decided:
        return find_drift({}, {}, {}, settings, by=by, min_people=state.min_cell_size)
    start, end = date.fromisoformat(decided[0]), date.fromisoformat(decided[-1])
    earlier_ends, later_starts = halves(start, end)
    return find_drift(
        drift_counts(run, later_starts, by),
        employee_years(state.dataset, start, earlier_ends),
        employee_years(state.dataset, later_starts, end),
        settings,
        by=by,
        min_people=state.min_cell_size,
        earlier=(start, earlier_ends),
        later=(later_starts, end),
    )


# ---------------------------------------------------------------------------
# interventions (Phase 3)
# ---------------------------------------------------------------------------
class AppraisalRequest(BaseModel):
    """A unit, and what the consultant proposes to do there, in the consultant's figures."""

    role_family: str
    work_location: str
    misconduct_category: str = Field("", description="Empty for every type together")
    name: str
    one_time_cost: Decimal = Decimal(0)
    one_time_cost_per_person: Decimal = Decimal(0)
    annual_cost_per_person: Decimal = Decimal(0)
    library_id: str = Field(
        "", description="The library entry the figures were started from, if any"
    )
    targets: list[str] = Field(
        default_factory=list,
        description="Types of misconduct it is aimed at. Empty: every type the unit has",
    )
    people_covered: int = 0
    other_annual_cost: Decimal = Decimal(0)
    years: int = Field(..., description="How many years to look ahead")
    reduction_low: Decimal = Field(..., description="Share of actions prevented: 0.1 is 10%")
    reduction_expected: Decimal
    reduction_high: Decimal
    basis: str = Field(..., description="What the three shares are based on")
    mode: str = Field("base", pattern="^(low|base|high)$")


APPRAISAL_NOTE = (
    "What the discipline costs comes from the cost baseline. What the intervention costs, "
    "and how well it works, are the figures entered here. The saving is a projection and "
    "is not part of the cost baseline. Nothing on this page says why the unit's rate is "
    "what it is: that is for a person to find out on site."
)


@router.post("/interventions/appraise", tags=["interventions"])
def appraise_intervention(body: AppraisalRequest, ctx: Ctx = Depends(get_ctx)) -> dict:
    """Set what an intervention would cost against what a unit's discipline costs: the
    net saving at a low, an expected and a high reading of how well it works, and the share
    of actions it must prevent to pay for itself.

    For roles that see records, because the unit is any job at any location and its cost
    is given whatever its size. Nothing is saved, and the costing run is read and not
    changed. See `wri_engine.interventions.appraisal`.
    """
    state = ctx.state
    _guard(ctx, Capability.VIEW_RECORDS, "/interventions/appraise")
    _audit(ctx, "/interventions/appraise", detail={**_unit_of(body), "mode": body.mode})
    state.ensure_loaded()
    run = state.run(mode=body.mode)
    baseline = unit_baseline(
        run, body.role_family, body.work_location, body.misconduct_category, window_years(run)
    )
    if baseline is None:
        raise HTTPException(404, "the records show no discipline action for that unit")
    proposal = _proposal_of(body)
    problems = proposal.problems() + _aim_problems(state, body.targets)
    if problems:
        raise HTTPException(422, {"problems": problems})
    try:
        result = appraise(baseline, proposal)
    except InvalidIntervention as exc:
        raise HTTPException(422, {"problems": exc.problems}) from None
    return {
        "caption": _caption(ctx),
        "note": APPRAISAL_NOTE,
        "mode": body.mode,
        **_appraisal_view(result),
    }


def _unit_of(body: AppraisalRequest) -> dict:
    return {
        "role_family": body.role_family,
        "work_location": body.work_location,
        "misconduct_category": body.misconduct_category,
    }


def _proposal_of(body: AppraisalRequest) -> Intervention:
    proposal = Intervention(
        name=body.name,
        one_time_cost=body.one_time_cost,
        annual_cost_per_person=body.annual_cost_per_person,
        people_covered=body.people_covered,
        other_annual_cost=body.other_annual_cost,
        years=body.years,
        reduction_low=body.reduction_low,
        reduction_expected=body.reduction_expected,
        reduction_high=body.reduction_high,
        basis=body.basis,
        one_time_cost_per_person=body.one_time_cost_per_person,
        targets=tuple(dict.fromkeys(body.targets)),
    )
    # Which figures still stand as the library gave them is read off the figures, here,
    # and never taken from the caller: changing one to the client's own unmarks it, and
    # nothing a caller sends can unmark a figure that was not changed.
    library = load_library()
    fields = fields_from_library(proposal, body.library_id, library)
    if not fields:
        return proposal
    return dataclasses.replace(proposal, library_id=body.library_id, library_fields=fields)


def _misconduct_types(state) -> list[dict]:
    """The types of misconduct an intervention may be aimed at: the engagement's own list."""
    return [{"id": c.id, "label": c.label} for c in state.org.misconduct_categories.values()]


def _aim_problems(state, targets: list[str]) -> list[str]:
    known = {c["id"] for c in _misconduct_types(state)}
    unknown = sorted(set(targets) - known)
    if unknown:
        return [f"{', '.join(unknown)} is not a type of misconduct in this engagement"]
    return []


def _appraisal_view(result: Appraisal) -> dict:
    """An appraisal as it is shown, with what must be said about any placeholder in it."""
    return {
        **result.as_dict(),
        "placeholder_note": placeholder_note(result.intervention, load_library()),
    }


@router.get("/interventions/library", tags=["interventions"])
def intervention_library(ctx: Ctx = Depends(get_ctx)) -> dict:
    """Starting figures for common interventions, to begin an appraisal from. Each says
    which of its figures the owner has not yet reviewed: until he has, they are
    placeholders. See `wri_engine.interventions.library`."""
    _guard(ctx, Capability.VIEW_RECORDS, "/interventions/library")
    ctx.state.ensure_loaded()
    types = _misconduct_types(ctx.state)
    labels = {t["id"]: t["label"] for t in types}
    entries = [
        {**entry.as_dict(), "aims_at_labels": [labels.get(t, t) for t in entry.aims_at]}
        for entry in load_library().values()
    ]
    return {
        "entries": entries,
        "unreviewed": sum(len(entry["unreviewed"]) for entry in entries),
        "placeholders": sum(len(entry["placeholder_fields"]) for entry in entries),
        # What an intervention may be aimed at: chosen on the form, filled in from an entry.
        "misconduct_types": types,
    }


class KeepRequest(AppraisalRequest):
    """An appraisal to keep with the engagement, with what the investigation found."""

    causes: list[str] = Field(..., description="Ids from GET /interventions/causes")
    other_cause: str = Field("", description='A line of words, only with the cause "other"')


FINDING_NOTE = (
    "A cause is what a person found on site and entered here. The product did not find it "
    "and does not check it. Each one says who entered it. The saving beside it is worked "
    "out afresh from the cost baseline as it stands now, and is a projection."
)


def _entered_by(ctx: Ctx) -> str:
    """Whose finding it is, as the screen will say it."""
    if ctx.user is None:
        return f"Walkthrough user ({ctx.role})"
    return f"{ctx.user.name} ({ctx.user.email})" if ctx.user.name else ctx.user.email


def _aim_label(targets: tuple[str, ...]) -> str:
    """The types an intervention is aimed at, by label. Empty when aimed at every type."""
    labels = {c.id: c.label for c in default_org_config().misconduct_categories.values()}
    names = [labels.get(t, t) for t in targets]
    if not names:
        return ""
    return names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]


def _kept_view(kept: KeptAppraisal, run, with_money: bool = True) -> dict:
    """A kept appraisal as it is shown: the finding as entered, and the saving as the cost
    baseline now gives it. `with_money=False` leaves out everything that rests on what the
    unit's discipline costs."""
    allowed = load_causes()
    view = {
        "id": kept.id,
        "role_family": kept.row,
        "work_location": kept.col,
        "misconduct_category": kept.topic,
        "aimed_at_label": _aim_label(kept.intervention.targets),
        "finding": {
            "causes": [
                {"id": c, "label": allowed.get(c).label if allowed.get(c) else c}
                for c in kept.causes
            ],
            "other_cause": kept.other_cause,
            "entered_by": kept.entered_by,
            "entered_at": kept.entered_at,
        },
    }
    baseline = unit_baseline(run, kept.row, kept.col, kept.topic, window_years(run))
    if baseline is None or not with_money:
        # A corrected file can leave a unit with no actions. The finding stands; there is
        # nothing to set the intervention against.
        return {
            **view,
            "appraisal": None,
            "intervention": kept.intervention.as_dict(),
            "placeholder_note": placeholder_note(kept.intervention, load_library()),
        }
    return {**view, "appraisal": _appraisal_view(appraise(baseline, kept.intervention))}


@router.get("/interventions/causes", tags=["interventions"])
def intervention_causes(ctx: Ctx = Depends(get_ctx)) -> dict:
    """The causes an investigation may record: a short fixed list, and "Other"."""
    _guard(ctx, Capability.VIEW_RECORDS, "/interventions/causes")
    return load_causes().as_dict()


@router.get("/interventions", tags=["interventions"])
def kept_interventions(
    mode: str = Query("base", pattern="^(low|base|high)$"),
    ctx: Ctx = Depends(get_ctx),
) -> dict:
    """The appraisals kept with this engagement: what was found on site, by whom, what was
    proposed, and what it would save as the cost baseline now stands.

    For roles that see records: a kept appraisal gives a unit's cost whatever its size,
    and "Other" carries words about a client's workplace.
    """
    state = ctx.state
    _guard(ctx, Capability.VIEW_RECORDS, "/interventions")
    _audit(ctx, "/interventions", detail={"mode": mode})
    state.ensure_loaded()
    run = state.run(mode=mode)
    everything = state.appraisals.everything()
    current = [k for k in everything if not k.is_withdrawn]
    return {
        "caption": _caption(ctx),
        "note": FINDING_NOTE,
        "mode": mode,
        "kept": [_kept_view(k, run) for k in current],
        "withdrawn": sum(1 for k in everything if k.is_withdrawn),
        # Where two or more are kept for the same unit and type: the same figures, per
        # year, next to each other. See `wri_engine.interventions.comparison`.
        "side_by_side": [c.as_dict() for c in compare(_appraisals_of(current, run))],
    }


def _appraisals_of(kept: list[KeptAppraisal], run) -> list[tuple[str, Appraisal]]:
    """Each kept appraisal worked out against the run, by the id it was kept under. One
    whose unit the records no longer show has nothing to be worked out against."""
    worked = []
    for one in kept:
        baseline = unit_baseline(run, one.row, one.col, one.topic, window_years(run))
        if baseline is not None:
            worked.append((one.id, appraise(baseline, one.intervention)))
    return worked


@router.post("/interventions", tags=["interventions"])
def keep_intervention(body: KeepRequest, ctx: Ctx = Depends(get_ctx)) -> dict:
    """Keep an appraisal with the engagement, as the record of a finding.

    At least one cause must be chosen from the list, by the person asking: the product
    suggests none. Words are kept only with "Other", and only a line of them. Refused with
    every reason when the proposal or the finding cannot stand.
    """
    state = ctx.state
    _guard(ctx, Capability.VIEW_RECORDS, "/interventions")
    state.ensure_loaded()
    run = state.run(mode=body.mode)
    baseline = unit_baseline(
        run, body.role_family, body.work_location, body.misconduct_category, window_years(run)
    )
    if baseline is None:
        raise HTTPException(404, "the records show no discipline action for that unit")
    proposal = _proposal_of(body)
    problems = (
        proposal.problems()
        + _aim_problems(state, body.targets)
        + finding_problems(body.causes, body.other_cause, load_causes())
    )
    if problems:
        _audit(ctx, "/interventions", outcome="refused", detail=_unit_of(body))
        raise HTTPException(422, {"problems": problems})
    kept = KeptAppraisal(
        id=uuid.uuid4().hex[:12],
        row=body.role_family,
        col=body.work_location,
        topic=body.misconduct_category,
        intervention=dataclasses.replace(
            proposal, name=clean_text(proposal.name), basis=clean_text(proposal.basis)
        ),
        causes=tuple(body.causes),
        other_cause=clean_text(body.other_cause),
        entered_by=_entered_by(ctx),
        entered_at=datetime.now(UTC).replace(microsecond=0).isoformat(),
    )
    state.appraisals.keep(kept)
    # The audit log says that a finding was kept and for which unit. The words stay in the
    # engagement's folder.
    _audit(
        ctx,
        "/interventions",
        detail={**_unit_of(body), "id": kept.id, "causes": list(kept.causes), "kept": True},
    )
    return {
        "caption": _caption(ctx),
        "note": FINDING_NOTE,
        "mode": body.mode,
        **_kept_view(kept, run),
    }


@router.delete("/interventions/{appraisal_id}", tags=["interventions"])
def withdraw_intervention(appraisal_id: str, ctx: Ctx = Depends(get_ctx)) -> dict:
    """Withdraw a kept appraisal. It stops being shown; the record that it was kept, and by
    whom it was withdrawn, stays in the engagement's folder."""
    state = ctx.state
    _guard(ctx, Capability.VIEW_RECORDS, "/interventions")
    done = state.appraisals.withdraw(
        appraisal_id,
        by=_entered_by(ctx),
        at=datetime.now(UTC).replace(microsecond=0).isoformat(),
    )
    _audit(
        ctx,
        "/interventions",
        outcome="ok" if done else "not_found",
        detail={"id": appraisal_id, "withdrawn": done},
    )
    if not done:
        raise HTTPException(404, "no kept appraisal with that id")
    return {"id": appraisal_id, "withdrawn": True}


# ---------------------------------------------------------------------------
# assumptions and scenarios
# ---------------------------------------------------------------------------
@router.get("/assumptions", tags=["assumptions"])
def list_assumptions(
    mode: str = Query("base", pattern="^(low|base|high)$"),
    ctx: Ctx = Depends(get_ctx),
) -> dict:
    role, state = ctx.role, ctx.state
    _guard(ctx, Capability.VIEW_AGGREGATES, "/assumptions")
    _audit(ctx, "/assumptions", detail={"mode": mode})
    assumptions = state.effective_assumptions.with_mode(mode)
    records = assumptions.as_records()
    return {
        "mode": mode,
        "count": len(records),
        "placeholder_count": sum(1 for r in records if r["status"] == "TBD-MIKE"),
        "override_count": sum(1 for r in records if r["overridden"]),
        "editable": allows(role, Capability.EDIT_ASSUMPTIONS),
        "assumptions": records,
    }


class OverrideRequest(BaseModel):
    value: Decimal
    reason: str = Field(
        ..., min_length=3, max_length=500, description="Where the figure comes from"
    )


@router.get("/assumptions/overrides", tags=["assumptions"])
def list_overrides(ctx: Ctx = Depends(get_ctx)) -> dict:
    """The client-specific values this engagement uses in place of the defaults."""
    _guard(ctx, Capability.VIEW_AGGREGATES, "/assumptions/overrides")
    _audit(ctx, "/assumptions/overrides")
    store = _engagement_store(ctx)
    defaults = ctx.state.assumptions
    return {
        "overrides": [
            {
                "assumption_id": o.assumption_id,
                "value": str(o.value),
                "default_value": str(defaults.get(o.assumption_id).value),
                "unit": defaults.get(o.assumption_id).unit,
                "reason": o.reason,
                "set_by": o.set_by,
                "set_at": o.set_at.isoformat(),
            }
            for o in store.overrides(ctx.engagement.id)
        ]
    }


@router.put("/assumptions/{assumption_id}/override", tags=["assumptions"])
def set_override(assumption_id: str, body: OverrideRequest, ctx: Ctx = Depends(get_ctx)) -> dict:
    """Use the client's own figure for one assumption in this engagement. The default in the
    registry is untouched, and the change is recorded with who made it and why."""
    _guard(ctx, Capability.EDIT_ASSUMPTIONS, "/assumptions/{assumption_id}/override")
    store = _engagement_store(ctx)
    if assumption_id not in ctx.state.assumptions:
        raise HTTPException(404, f"assumption {assumption_id!r} is not in the registry")
    if not body.value.is_finite() or body.value < 0:
        raise HTTPException(400, "an assumption value must be a non-negative number")
    _audit(
        ctx,
        "/assumptions/{assumption_id}/override",
        detail={"assumption_id": assumption_id, "value": str(body.value), "reason": body.reason},
    )
    store.set_override(
        ctx.engagement.id, assumption_id, body.value, reason=body.reason, set_by=ctx.user.id
    )
    ctx.workspaces.refresh_overrides(ctx.engagement.id)
    return {"assumption_id": assumption_id, "value": str(body.value), "overridden": True}


@router.delete("/assumptions/{assumption_id}/override", tags=["assumptions"])
def clear_override(assumption_id: str, ctx: Ctx = Depends(get_ctx)) -> dict:
    """Go back to the default value for one assumption."""
    _guard(ctx, Capability.EDIT_ASSUMPTIONS, "/assumptions/{assumption_id}/override")
    store = _engagement_store(ctx)
    _audit(
        ctx,
        "/assumptions/{assumption_id}/override",
        detail={"assumption_id": assumption_id, "cleared": True},
    )
    if not store.clear_override(ctx.engagement.id, assumption_id):
        raise HTTPException(404, f"no override is set for {assumption_id!r}")
    ctx.workspaces.refresh_overrides(ctx.engagement.id)
    return {"assumption_id": assumption_id, "overridden": False}


def _engagement_store(ctx: Ctx):
    if ctx.engagement is None or ctx.store is None:
        raise HTTPException(400, "overrides belong to an engagement; demo mode has none")
    return ctx.store


class ScenarioRequest(BaseModel):
    overrides: dict[str, float] = Field(
        default_factory=dict, description="assumption id -> value, for this run only"
    )
    mode: str = Field("base", pattern="^(low|base|high)$")
    rows: str = "role_family"
    cols: str = "misconduct_category"


@router.post("/scenarios/run", tags=["assumptions"])
def run_scenario(body: ScenarioRequest, ctx: Ctx = Depends(get_ctx)) -> dict:
    """Re-run the engine with overridden assumptions. Nothing on disk changes."""
    state = ctx.state
    _guard(ctx, Capability.RUN_SCENARIOS, "/scenarios/run")
    _audit(ctx, "/scenarios/run", detail=body.model_dump())
    state.ensure_loaded()
    try:
        scenario = state.run(mode=body.mode, overrides=body.overrides)
    except MissingAssumptionError as exc:
        raise HTTPException(400, str(exc)) from None
    baseline = state.run(mode=body.mode)
    delta = scenario.net - baseline.net
    return {
        "caption": _caption(ctx),
        "mode": body.mode,
        "overrides": body.overrides,
        "baseline_net": str(baseline.net),
        "scenario_net": str(scenario.net),
        "delta": str(delta),
        "delta_pct": (
            str((delta / baseline.net * Decimal(100)).quantize(Decimal("0.01")))
            if baseline.net
            else None
        ),
        "summary": _summary(ctx, scenario),
    }


# ---------------------------------------------------------------------------
# exports
# ---------------------------------------------------------------------------
@router.get("/exports/matrix.csv", tags=["exports"])
def export_matrix(
    rows: str = Query("role_family"),
    cols: str = Query("misconduct_category"),
    filters: str | None = Query(None),
    mode: str = Query("base", pattern="^(low|base|high)$"),
    ctx: Ctx = Depends(get_ctx),
) -> Response:
    state = ctx.state
    parsed = _filters(filters)
    _guard(ctx, Capability.VIEW_AGGREGATES, "/exports/matrix.csv", parsed)
    _audit(ctx, "/exports/matrix.csv", filters=parsed)
    state.ensure_loaded()
    matrix = build_matrix(
        state.run(mode=mode),
        rows=rows,
        cols=cols,
        filters=parsed,
        min_cell_size=state.min_cell_size,
        ledger=ctx.ledger(),
        fte_by_row=fte_denominators(state.dataset, rows),
    )
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([f"# {_caption(ctx)}"])
    writer.writerow([f"# mode={mode} min_cell_size={matrix.min_cell_size}"])
    writer.writerow(
        [
            DIMENSIONS[rows],
            DIMENSIONS[cols],
            "actions",
            "employees",
            "gross",
            "offset",
            "net",
            "cost_per_action",
            "cost_per_100_fte",
            "incomplete_records",
            "suppressed",
        ]
    )
    for cell in matrix.cells.values():
        if cell.suppressed:
            writer.writerow(
                [
                    cell.row_label,
                    cell.col_label,
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    "",
                    cell.suppression_reason,
                ]
            )
        else:
            writer.writerow(
                [
                    cell.row_label,
                    cell.col_label,
                    cell.action_count,
                    cell.employee_count,
                    cell.gross,
                    cell.offset,
                    cell.net,
                    cell.cost_per_action.quantize(Decimal("0.01")),
                    cell.cost_per_100_fte.quantize(Decimal("0.01"))
                    if cell.cost_per_100_fte is not None
                    else "",
                    cell.incomplete_count,
                    "",
                ]
            )
    if matrix.selection_withheld:
        # Nothing about this selection may be released: not the bucket, not the total.
        writer.writerow(["# selection withheld: too few people, or would give a small group away"])
        return Response(
            buffer.getvalue(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="wri_cost_matrix.csv"'},
        )
    writer.writerow(
        [
            "Other (suppressed)",
            "",
            "",
            "",
            matrix.suppressed_gross,
            "",
            matrix.suppressed_net,
            "",
            "",
            "",
            "",
        ]
    )
    writer.writerow(
        [
            "TOTAL",
            "",
            matrix.total_actions,
            "",
            matrix.total_gross,
            matrix.total_offset,
            matrix.total_net,
            "",
            "",
            matrix.total_incomplete,
            "",
        ]
    )
    return Response(
        buffer.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="wri_cost_matrix.csv"'},
    )


@router.get("/exports/summary.md", tags=["exports"])
def export_summary(
    mode: str = Query("base", pattern="^(low|base|high)$"),
    ctx: Ctx = Depends(get_ctx),
) -> Response:
    state = ctx.state
    _guard(ctx, Capability.VIEW_AGGREGATES, "/exports/summary.md")
    _audit(ctx, "/exports/summary.md")
    state.ensure_loaded()
    s = _summary(ctx, state.run(mode=mode))
    standing = _assumption_standing(state.effective_assumptions)
    return Response(
        _summary_markdown(s, _agency(ctx), _caption(ctx), standing),
        media_type="text/markdown",
    )


REPORT_ROWS, REPORT_COLS = "role_family", "misconduct_category"


def _report_patterns(ctx: Ctx, run, records: bool) -> PatternSection | None:
    """The patterns section of a deliverable, decided for the copy being made.

    The client's copy leaves the building, so whoever asks for it, it carries what a reader
    of totals may see: the flagged units, each released under the small-group rules against
    the asker's own disclosure ledger, exactly as the matrix beside it is. The working
    papers are for a role that sees every record, and carry everything.
    """
    views, rising = [], []
    for by in (BY_MISCONDUCT, OVERALL):
        report = _hotspot_report(ctx.state, run, by)
        views.append(report.as_dict() if records else report.for_totals_reader(ctx.ledger()))
    # Rising units, under the same rule: the client's copy gets the flagged ones, each
    # released against the asker's ledger; the working papers get everything.
    for by in (BY_MISCONDUCT, OVERALL):
        drift = _drift_report(ctx.state, run, by)
        rising.append(drift.as_dict() if records else drift.for_totals_reader(ctx.ledger()))
    return build_patterns(views, rising)


def _report_interventions(ctx: Ctx, run, records: bool) -> InterventionSection | None:
    """The interventions section of a deliverable, decided for the copy being made.

    The working papers carry every appraisal ever kept, in full. The client's copy is
    decided entry by entry, whoever asks for it:

    * about fewer people than the minimum group, or about a unit the records no longer
      show: left out, and counted. A cause said of two or three people is said of them;
    * the unit's cost may not be released beside what this asker has already been shown
      (the same rule as a matrix cell, against their disclosure ledger): the finding and
      the proposal stay, and the money is withheld;
    * otherwise in full.

    The words typed for "Other" are dropped from the client's copy in
    `reporting.content.build_interventions`, not here, so no caller can forget to.
    """
    state = ctx.state
    minimum = state.min_cell_size
    entries, not_shown = [], 0
    #: Those this copy shows with their money. Only these are set side by side: a
    #: comparison gives each one's cost against the unit's, so it may carry no more.
    with_money: list[KeptAppraisal] = []
    for kept in state.appraisals.everything():
        baseline = unit_baseline(run, kept.row, kept.col, kept.topic, window_years(run))
        topic = f"{kept.topic} among " if kept.topic else ""
        name = baseline.name if baseline else f"{topic}{kept.row} at {kept.col}"
        extra = {
            "unit_name": name,
            "withdrawn_by": kept.withdrawn_by,
            "withdrawn_at": kept.withdrawn_at,
        }
        if records:
            entries.append({**_kept_view(kept, run), **extra})
            if not kept.is_withdrawn:
                with_money.append(kept)
        elif kept.is_withdrawn:
            continue
        elif baseline is None or baseline.people < minimum:
            not_shown += 1
        else:
            # The unit's cost, and the cost of the part of it the intervention is aimed at:
            # both are figures about groups of people, and both must pass.
            groups = [baseline.cohort]
            if kept.intervention.targets:
                groups.append(baseline.aimed(kept.intervention.targets)[2])
            releasable = release_together(ctx.ledger(), groups, minimum)
            entries.append({**_kept_view(kept, run, with_money=releasable), **extra})
            if releasable:
                with_money.append(kept)
    return build_interventions(
        entries,
        not_shown=not_shown,
        min_people=minimum,
        assumes=APPRAISAL_ASSUMES,
        working=records,
        side_by_side=[c.as_dict() for c in compare(_appraisals_of(with_money, run))],
    )


def _report_content(
    ctx: Ctx,
    mode: str,
    records: bool = False,
    patterns: bool = True,
    interventions: bool = True,
) -> ReportContent:
    """Assemble a deliverable for this caller.

    Everything in it is something the caller could already see on screen: the matrix is
    built with their own disclosure ledger and suppressed before it gets here, and the
    data-quality section carries counts, never an employee or an action id.

    `records` adds the working papers: every action and line item, which the caller could
    already open one at a time in the drill-down. The endpoint must have checked
    `VIEW_RECORDS` before asking for them; identifiers are masked here exactly as the
    drill-down masks them.
    """
    state = ctx.state
    state.ensure_loaded()
    runs = {name: state.run(mode=name) for name in ("low", "base", "high")}
    record_section = None
    if records:
        require(ctx.role, Capability.VIEW_RECORDS)  # belt and braces; the endpoint guards
        explain = _explainer(ctx)
        record_section = build_records(
            runs[mode],
            identifiers="real" if allows(ctx.role, Capability.VIEW_REAL_IDENTIFIERS) else "masked",
            identify=lambda employee_id: project_identifier(ctx.role, employee_id),
            explain=lambda item: explain(item, item.formula),
        )
    matrix = build_matrix(
        runs[mode],
        rows=REPORT_ROWS,
        cols=REPORT_COLS,
        filters={},
        min_cell_size=state.min_cell_size,
        ledger=ctx.ledger(),
        fte_by_row=fte_denominators(state.dataset, REPORT_ROWS),
    )
    defaults = state.assumptions.with_mode(mode)
    overrides = []
    if ctx.engagement and ctx.store:
        for o in ctx.store.overrides(ctx.engagement.id):
            record = state.assumptions.get(o.assumption_id)
            overrides.append(
                OverrideRow(
                    assumption_id=o.assumption_id,
                    value=o.value,
                    default_value=record.value,
                    unit=record.unit,
                    reason=o.reason,
                    set_by=o.set_by,
                    set_on=o.set_at.date(),
                )
            )
    firm = ctx.store.firm() if ctx.store else None
    occupation = ctx.engagement.occupation_group if ctx.engagement else None
    return build_report(
        runs=runs,
        mode=mode,
        dataset=state.dataset,
        matrix=matrix,
        row_dimension=DIMENSIONS[REPORT_ROWS],
        col_dimension=DIMENSIONS[REPORT_COLS],
        min_cell_size=state.min_cell_size,
        quality_counts=state.report.counts_by_rule() if state.report else {},
        quality_blocking=len(state.report.blocking) if state.report else 0,
        quality_warnings=len(state.report.warnings) if state.report else 0,
        effective_assumptions=state.effective_assumptions.with_mode(mode),
        default_assumptions=defaults,
        overrides=overrides,
        branding=Branding(firm.name, firm.logo, firm.logo_mime) if firm else Branding(),
        client_name=_agency(ctx),
        engagement_name=ctx.engagement.name if ctx.engagement else "",
        cost_model=get_pack(state.sector).label,
        occupation_group=OCCUPATION_GROUP_LABELS.get(occupation, ""),
        caption=_caption(ctx),
        standing=_assumption_standing(state.effective_assumptions),
        generated_on=date.today(),
        records=record_section,
        patterns=_report_patterns(ctx, runs[mode], records) if patterns else None,
        interventions=(_report_interventions(ctx, runs[mode], records) if interventions else None),
    )


def _download(data: bytes, media_type: str, filename: str) -> Response:
    return Response(
        data,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


INTERVENTIONS_IN_REPORT = (
    "Include the appraisals kept with the engagement: what was found on site, what is "
    "proposed, and what it would cost and save. The client's copy names a cause by its "
    "label only."
)
PATTERNS_IN_REPORT = (
    "Include where a type of misconduct clusters and where it is rising, and what it costs "
    "there. The client's copy carries the flagged units only; the working papers carry what "
    "was assessed."
)


@router.get("/exports/report.pdf", tags=["exports"])
def export_report_pdf(
    mode: str = Query("base", pattern="^(low|base|high)$"),
    patterns: bool = Query(True, description=PATTERNS_IN_REPORT),
    interventions: bool = Query(True, description=INTERVENTIONS_IN_REPORT),
    ctx: Ctx = Depends(get_ctx),
) -> Response:
    """The report a consultant hands a client, carrying the firm's name and logo."""
    _guard(ctx, Capability.VIEW_AGGREGATES, "/exports/report.pdf")
    _audit(
        ctx,
        "/exports/report.pdf",
        detail={"mode": mode, "patterns": patterns, "interventions": interventions},
    )
    content = _report_content(ctx, mode, patterns=patterns, interventions=interventions)
    _usage(ctx, "report_generated", format="pdf", mode=mode)
    return _download(render_pdf(content), "application/pdf", f"{content.file_stem}.pdf")


@router.get("/exports/report.xlsx", tags=["exports"])
def export_report_xlsx(
    mode: str = Query("base", pattern="^(low|base|high)$"),
    records: bool = Query(
        False,
        description="Add the working papers: every action and line item. Needs a role that "
        "may see record-level detail; the client's copy is the one without them.",
    ),
    patterns: bool = Query(True, description=PATTERNS_IN_REPORT),
    interventions: bool = Query(True, description=INTERVENTIONS_IN_REPORT),
    ctx: Ctx = Depends(get_ctx),
) -> Response:
    """The workbook that goes with the report: the same figures, plus every matrix cell and
    every assumption with its bounds. With `records=true`, the working papers."""
    _guard(ctx, Capability.VIEW_AGGREGATES, "/exports/report.xlsx")
    detail = {"mode": mode, "patterns": patterns, "interventions": interventions}
    usage = {"format": "xlsx", "mode": mode}
    if records:
        _guard(ctx, Capability.VIEW_RECORDS, "/exports/report.xlsx")
        detail["records"] = True
        usage["records"] = True
    _audit(ctx, "/exports/report.xlsx", detail=detail)
    content = _report_content(
        ctx, mode, records=records, patterns=patterns, interventions=interventions
    )
    _usage(ctx, "report_generated", **usage)
    return _download(
        render_xlsx(content),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        f"{content.file_stem}.xlsx",
    )


def _assumption_standing(assumptions) -> str:
    """One sentence on where the registry stands, read from the registry itself.

    Written this way so an export can never claim a blanket sign-off that has since been
    reopened by new work, or by an engagement's own overrides.
    """
    records = assumptions.as_records()
    pending = sum(1 for r in records if r["status"] == "TBD-MIKE")
    if not pending:
        return "The owner has signed off on every assumption in the registry."
    return (
        f"The owner has signed off on {len(records) - pending} of {len(records)} "
        f"assumptions; {pending} are newer values awaiting his review."
    )


def _summary_markdown(s: dict[str, Any], agency: str, caption: str, standing: str) -> str:
    def money(text: str | None) -> str:
        return f"${Decimal(text):,.0f}" if text else "n/a"

    lines = [
        f"# {agency} - Cost of Discipline",
        "",
        f"*{caption}*",
        "",
        f"Window: {s['window_years']} years of decided actions, as of {s['as_of']}. "
        f"Sensitivity mode: **{s['mode']}**.",
        "",
        "## Headline",
        "",
        f"- **{money(s['annual_net'])} per year**, net of unpaid-suspension savings",
        f"- **{money(s['net_per_fte_per_year'])} per employee per year** across "
        f"{s['active_fte']:,} active employees",
        f"- **{Decimal(s['turnover_share']) * 100:.0f}% of gross cost is turnover after "
        f"removals** (C5)",
        f"- {s['actions_costed']:,} actions costed; {s['actions_excluded']} excluded for "
        f"data quality; {s['incomplete_actions']} still accruing cost",
        "",
        "## Where the money goes",
        "",
        "| Component | Total |",
        "|---|---:|",
    ]
    # Every component with money against it, labelled from the one place the labels live,
    # so a private engagement's separation and insurance costs are not left off the page.
    for component in CostComponent:
        if str(component) in s["component_totals"]:
            lines.append(
                f"| {component} {COMPONENT_LABELS[component]} | "
                f"{money(s['component_totals'][str(component)])} |"
            )
    lines += [
        f"| **Net** | **{money(s['total_net'])}** |",
        "",
        "## Most expensive cells",
        "",
        "| Employee type | Misconduct type | Actions | Net | Per action |",
        "|---|---|---:|---:|---:|",
    ]
    for cell in s["top_cells"]:
        lines.append(
            f"| {cell['row_label']} | {cell['col_label']} | {cell['action_count']} | "
            f"{money(cell['net'])} | {money(cell['cost_per_action'])} |"
        )
    lines += [
        "",
        "## Cost per employee per year, by department",
        "",
        "| Department | Active FTE | Net per FTE per year |",
        "|---|---:|---:|",
    ]
    for dept in s["department_cost_per_fte_per_year"]:
        lines.append(
            f"| {dept['department']} | {dept['active_fte']:,} | "
            f"{money(dept['net_per_fte_per_year'])} |"
        )
    lines += [
        "",
        "---",
        "",
        "Every figure above decomposes into line items that name their formula, their inputs "
        "and the assumptions they used. " + standing + " Sign-off is not verification "
        "either way: most values are professional estimates carrying low or medium "
        "confidence, and the Assumptions view shows the source and confidence behind each "
        "one.",
        "",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# application
# ---------------------------------------------------------------------------
def _installation_salt(settings: Settings) -> str:
    """Pseudonyms must not be guessable from the source code, so each installation gets its
    own salt the first time it starts. `WRI_PSEUDONYM_SALT` overrides it."""
    import os
    import secrets

    if os.environ.get("WRI_PSEUDONYM_SALT"):
        return os.environ["WRI_PSEUDONYM_SALT"]
    path = Path(settings.data_dir) / "pseudonym.salt"
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
    return path.read_text().strip()


def create_app(settings: Settings | None = None) -> FastAPI:
    global AUDIT
    settings = settings or Settings.from_env()
    demo = settings.auth_mode == "demo"
    runtime = Runtime(settings=settings)
    # Written where `wri-admin audit` and the backup look for it: with this installation's
    # data, unless WRI_AUDIT_LOG names somewhere else.
    AUDIT = AuditLog(settings.audit_log_path)

    @asynccontextmanager
    async def lifespan(_app):
        yield
        if runtime.store is not None:
            runtime.store.close()

    app = FastAPI(
        lifespan=lifespan,
        title="WRI Engine - Discipline Cost Baseline",
        version=__version__,
        description=(
            "Phase 1 of the Workforce Risk Intelligence engine: the fully loaded cost of "
            "discipline. Every figure is traceable to the line items and assumptions that "
            "produced it." + ("\n\n" + CAPTION if demo else "")
        ),
    )
    app.state.runtime = runtime

    @app.get("/health", tags=["meta"])
    def health() -> dict:
        return {"status": "ok", "auth_mode": settings.auth_mode, "version": __version__}

    @app.exception_handler(NoDataset)
    def no_dataset(_request, exc: NoDataset):
        from fastapi.responses import JSONResponse

        return JSONResponse({"detail": str(exc)}, status_code=409)

    if demo:
        # The synthetic walkthrough: header-chosen roles, one built-in dataset, old paths.
        app.include_router(router)
        return app

    from wri_engine.access.roles import set_pseudonym_salt
    from wri_engine.api.accounts import router as accounts_router

    if settings.licensing_enforced:
        from wri_engine.licensing.keys import load_public_key

        # Read once, and loudly: an installation given a verification key that cannot be
        # read must not start up quietly unlicensed.
        runtime.license_public_key = load_public_key(settings.license_public_key)
    if settings.sso is not None:
        from wri_engine.sso import OidcClient

        # The provider is not contacted here: an installation must still start, and its
        # password accounts still work, while the identity provider is unreachable.
        runtime.sso = OidcClient(settings.sso)
    set_pseudonym_salt(_installation_salt(settings))
    runtime.store = Store(settings.database_url)
    runtime.workspaces = Workspaces(settings.engagements_dir, runtime.store)
    app.include_router(accounts_router)
    app.include_router(router, prefix="/engagements/{engagement_id}")
    return app


app = create_app()
