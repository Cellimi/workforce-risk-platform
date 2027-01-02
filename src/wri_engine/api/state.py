"""Server-side state: one `EngineState` per engagement, and the registry that hands them out.

An `EngineState` holds a loaded dataset, the engagement's assumption overrides and a cache
of costing runs. Nothing in it is the system of record: the dataset is re-read from the
engagement's folder and the overrides from the database, so a restart loses no work.

A costing run is deterministic in (dataset, sector, mode, overrides), so runs are memoized on
that key. Scenario runs with overrides get their own cache entry and never disturb the base run.

Disclosure ledgers are held per person, because the differencing guard only works if it
remembers what that person has already been shown. In a licensed installation each one is
also kept on disk in the engagement's folder, so a restart does not wipe it; see
`wri_engine.aggregation.ledger_file`.
"""

from __future__ import annotations

import json
import threading
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

from wri_engine.adapters.base import SourceAdapter, ValidationReport
from wri_engine.adapters.county_hr_csv import CountyHrCsvAdapter
from wri_engine.adapters.template import SOURCE_ID as TEMPLATE_SOURCE
from wri_engine.adapters.template import TemplateAdapter
from wri_engine.aggregation.ledger_file import LedgerFile, basis_of
from wri_engine.aggregation.suppression import DEFAULT_MIN_CELL_SIZE, DisclosureLedger
from wri_engine.classification.intake import (
    Proposals,
    current_proposer,
    keep_model,
    propose,
    train_for_client,
)
from wri_engine.classification.review import Decision, DecisionBook
from wri_engine.costing.assumptions import AssumptionSet, Mode, load_assumptions
from wri_engine.costing.engine import CostRun, run_costing
from wri_engine.interventions.findings import AppraisalBook
from wri_engine.model_settings import ModelSettings, load_model_settings
from wri_engine.orgconfig import OrgConfig, default_org_config, load_org_config
from wri_engine.paths import SYNTHETIC_DIR
from wri_engine.schema import CanonicalDataset
from wri_engine.sectors import DEFAULT_SECTOR
from wri_engine.store import Store


class NoDataset(RuntimeError):
    """The engagement has no source files yet. The API turns this into a 409."""


ADAPTERS: dict[str, type[SourceAdapter]] = {
    "county_hr_csv": CountyHrCsvAdapter,
    TEMPLATE_SOURCE: TemplateAdapter,
}
#: Written beside an engagement's source files: which adapter reads them, and with what
#: mapping. The leading underscore keeps it out of reach of uploads, whose names must start
#: with a letter or digit.
SOURCE_MARKER = "_wri_source.json"


def make_adapter(
    source: str,
    *,
    mapping: dict | None = None,
    client_name: str = "Client",
    sector: str | None = None,
    occupation_group: str | None = None,
    decisions: dict | None = None,
):
    """Build the adapter for a source. The county adapter always describes Harlow County;
    the template adapter builds the organization from the client's own data, under the
    engagement's own sector."""
    if source == TEMPLATE_SOURCE:
        return TemplateAdapter(
            mapping=mapping,
            agency_name=client_name,
            sector=sector,
            occupation_group=occupation_group,
            decisions=decisions,
        )
    if source == "county_hr_csv":
        return CountyHrCsvAdapter(org=default_org_config())
    raise KeyError(source)


def read_marker(directory: Path) -> dict:
    marker = Path(directory) / SOURCE_MARKER
    if marker.exists():
        return json.loads(marker.read_text())
    return {}


def write_marker(directory: Path, source: str, mapping: dict | None) -> None:
    (Path(directory) / SOURCE_MARKER).write_text(
        json.dumps({"source": source, "mapping": mapping}, indent=2, sort_keys=True)
    )


@dataclass
class EngineState:
    org: OrgConfig = field(default_factory=load_org_config)
    assumptions: AssumptionSet = field(default_factory=load_assumptions)
    min_cell_size: int = DEFAULT_MIN_CELL_SIZE
    dataset: CanonicalDataset | None = None
    report: ValidationReport | None = None
    source_id: str | None = None
    source_path: Path | None = None
    as_of: date | None = None
    manifest: dict = field(default_factory=dict)
    #: Where this engagement's source files live. None means the built-in synthetic demo.
    default_source: Path | None = None
    #: The client's name, used to label an organization built from template data.
    client_name: str = "Client"
    #: Which cost model this engagement runs under. It comes from the engagement record and
    #: never from anything the caller sends, so a client cannot price their own actions
    #: under another sector's components or benefits multiplier.
    sector: str = DEFAULT_SECTOR
    #: The occupation group selected for this engagement, if any. It decides the benefits
    #: multiplier for every employee whose own row does not name a group.
    occupation_group: str | None = None
    #: Engagement-level assumption values (the client's own figures). They apply to every
    #: run, including the baseline a scenario is compared against.
    engagement_overrides: dict = field(default_factory=dict)
    #: Where each person's disclosure ledger is kept for this engagement. None keeps them
    #: in memory only, as the synthetic walkthrough does.
    ledger_dir: Path | None = None
    #: Where this engagement's kept appraisals and findings are written (Phase 3). None
    #: keeps them in memory only, as the synthetic walkthrough does.
    interventions_dir: Path | None = None
    #: Where this engagement's classifier decisions and trained models are kept. None
    #: keeps decisions in memory only, as the synthetic walkthrough does.
    classification_dir: Path | None = None
    #: What the classifier proposed for the records still waiting for a person, as of the
    #: last load. None where no record needed one.
    proposals: Proposals | None = None
    #: The coded records with words, that this client's model may learn from.
    labelled: list = field(default_factory=list)
    _decisions: DecisionBook | None = field(default=None, repr=False)
    _dataset: CanonicalDataset | None = field(default=None, repr=False)
    _model_settings: ModelSettings | None = field(default=None, repr=False)
    _appraisals: AppraisalBook | None = field(default=None, repr=False)
    _runs: dict[tuple, CostRun] = field(default_factory=dict)
    _ledgers: dict[str, DisclosureLedger] = field(default_factory=dict)
    _ledger_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # -- loading -----------------------------------------------------------
    def load(
        self,
        path: Path | str | None = None,
        source: str | None = None,
        mapping: dict | None = None,
    ) -> ValidationReport:
        """Read source files into this workspace. With no `source`, the choice recorded
        beside the files is used, so a restart reloads them the way they were loaded."""
        path = Path(path or self.default_source or SYNTHETIC_DIR)
        if source is None:
            marker = read_marker(path)
            source = marker.get("source", "county_hr_csv")
            mapping = marker.get("mapping")
        adapter = self._read(path, source, mapping)
        if getattr(adapter, "awaiting", None):
            proposals = self._propose(adapter)
            if proposals.auto:
                # Codes in categories that have met the bar for this client: kept as
                # decisions, then the files are read again with them.
                self.decisions.add(list(proposals.auto))
                adapter = self._read(path, source, mapping)
                proposals = self._propose(adapter)
            self.proposals = proposals
        else:
            self.proposals = None
        self.labelled = list(getattr(adapter, "labelled", []))
        self.dataset = self._dataset
        self.org = adapter.org
        self.report = adapter.report
        self.source_id = source
        self.source_path = path
        self.manifest = self._read_manifest(path)
        self.as_of = self._resolve_as_of()
        self._runs.clear()
        self._ledgers.clear()
        return self.report

    def _read(self, path: Path, source: str, mapping: dict | None):
        adapter = make_adapter(
            source,
            mapping=mapping,
            client_name=self.client_name,
            sector=self.sector,
            occupation_group=self.occupation_group,
            decisions=self.decisions.latest() if source == TEMPLATE_SOURCE else None,
        )
        self._dataset = adapter.load(path)
        return adapter

    def _propose(self, adapter) -> Proposals:
        return propose(
            adapter.awaiting,
            current_proposer(self.classification_dir),
            self.decisions,
            self.model_settings,
            sorted(self.org.misconduct_categories),
            _now(),
        )

    # -- the classifier ----------------------------------------------------------
    @property
    def decisions(self) -> DecisionBook:
        with self._ledger_lock:
            if self._decisions is None:
                self._decisions = DecisionBook(self.classification_dir)
            return self._decisions

    @property
    def model_settings(self) -> ModelSettings:
        if self._model_settings is None:
            self._model_settings = load_model_settings()
        return self._model_settings

    def decide(self, decisions: list[Decision]) -> ValidationReport:
        """Keep a person's decisions, then read the files again so each chosen code enters
        its action and the action is costed."""
        self.decisions.add(decisions)
        self.dataset = None
        return self.load()

    def train_classifier(self, *, seed: int, trained_on: str):
        """Train a model on this client's coded records, test it against the keyword rules
        on records it did not see, and keep it (with its results) in the engagement's
        folder. It proposes from then on only if it beat the rules."""
        self.ensure_loaded()
        result = train_for_client(
            self.labelled, self.model_settings, seed=seed, trained_on=trained_on
        )
        if self.classification_dir is not None:  # the walkthrough keeps no model
            keep_model(self.classification_dir, result.trained)
        if self.proposals is not None:
            self.dataset = None
            self.load()
        return result

    def ensure_loaded(self) -> None:
        if self.dataset is not None:
            return
        if self.default_source is not None and not any(self.default_source.glob("*.csv")):
            raise NoDataset("no dataset has been uploaded to this engagement yet")
        self.load()

    def set_occupation_group(self, occupation_group: str | None) -> None:
        """Apply a new selection. The benefits group is assigned when the files are read, so
        the dataset is dropped and re-read from the engagement's folder on the next request;
        nothing a caller has been shown under the old selection is carried over."""
        self.occupation_group = occupation_group
        self.dataset = None
        self.report = None
        self._runs.clear()
        self._ledgers.clear()

    def set_engagement_overrides(self, overrides: dict) -> None:
        """New client-specific values. The figures are worked out again; what each person
        has already been shown is NOT forgotten, because a value that moves some figures
        leaves the rest comparable with what came before."""
        self.engagement_overrides = dict(overrides)
        self._runs.clear()

    @property
    def effective_assumptions(self) -> AssumptionSet:
        """The registry with this engagement's overrides applied."""
        if not self.engagement_overrides:
            return self.assumptions
        return self.assumptions.with_overrides(self.engagement_overrides)

    @staticmethod
    def _read_manifest(path: Path) -> dict:
        manifest = path / "manifest.json"
        if manifest.exists():
            return json.loads(manifest.read_text())
        return {}

    def _resolve_as_of(self) -> date:
        raw = self.manifest.get("as_of_date")
        if raw:
            return date.fromisoformat(raw)
        dates = [a.decision_date for a in self.dataset.actions] if self.dataset else []
        return max(dates) if dates else date.today()

    # -- runs --------------------------------------------------------------
    def run(self, mode: Mode = "base", overrides: dict | None = None) -> CostRun:
        self.ensure_loaded()
        overrides = {**self.engagement_overrides, **(overrides or {})}
        key = (self.sector, mode, tuple(sorted((k, str(v)) for k, v in overrides.items())))
        if key not in self._runs:
            self._runs[key] = run_costing(
                self.dataset,
                as_of=self.as_of,
                org=self.org,
                assumptions=self.assumptions,
                mode=mode,
                overrides=overrides,
                excluded_action_ids=self.report.blocked_action_ids if self.report else (),
                sector=self.sector,
            )
        return self._runs[key]

    def ledger(self, session_key: str) -> DisclosureLedger:
        """This person's ledger for the figures as they stand now.

        Where the engagement keeps ledgers on disk, it starts from every group this person
        has been released in this engagement: before a restart, under an earlier client
        file, under earlier client-specific values.
        """
        with self._ledger_lock:
            if session_key not in self._ledgers:
                stored = self._ledger_file(session_key)
                self._ledgers[session_key] = DisclosureLedger(
                    min_cell_size=self.min_cell_size,
                    released=stored.load() if stored else [],
                    keep=stored.append if stored else None,
                )
            return self._ledgers[session_key]

    @property
    def appraisals(self) -> AppraisalBook:
        """The appraisals kept with this engagement, and what was found on site."""
        with self._ledger_lock:
            if self._appraisals is None:
                self._appraisals = AppraisalBook(self.interventions_dir)
            return self._appraisals

    def _ledger_file(self, session_key: str) -> LedgerFile | None:
        if self.ledger_dir is None:
            return None
        basis = basis_of(sector=self.sector, min_cell_size=self.min_cell_size)
        return LedgerFile(self.ledger_dir, session_key, basis)

    @property
    def agency_name(self) -> str:
        return self.org.agency_name


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


#: The single built-in workspace used in demo mode.
STATE = EngineState()


class Workspaces:
    """Hands out one `EngineState` per engagement and keeps their files apart.

    Each engagement's source files live in `<data>/engagements/<id>/source/`. Engagement ids
    are generated by the store (hex only), and the path is checked anyway, so a caller can
    never steer a read or a write into another engagement's folder.
    """

    def __init__(self, root: Path, store: Store):
        self.root = Path(root)
        self.store = store
        self._states: dict[str, EngineState] = {}
        self._lock = threading.Lock()

    def source_dir(self, engagement_id: str) -> Path:
        if not engagement_id.isalnum():
            raise ValueError("invalid engagement id")
        path = (self.root / engagement_id / "source").resolve()
        if self.root.resolve() not in path.parents:
            raise ValueError("invalid engagement id")
        return path

    def intake_dir(self, engagement_id: str) -> Path:
        """Files a consultant has uploaded but not yet committed as the dataset."""
        return self.source_dir(engagement_id).parent / "intake"

    def draft_mapping_file(self, engagement_id: str) -> Path:
        return self.source_dir(engagement_id).parent / "mapping_draft.json"

    def get(self, engagement_id: str) -> EngineState:
        with self._lock:
            state = self._states.get(engagement_id)
            if state is None:
                source = self.source_dir(engagement_id)
                source.mkdir(parents=True, exist_ok=True)
                engagement = self.store.get_engagement(engagement_id)
                state = EngineState(
                    default_source=source,
                    ledger_dir=source.parent / "disclosure",
                    interventions_dir=source.parent / "interventions",
                    classification_dir=source.parent / "classification",
                    client_name=engagement.client_name if engagement else "Client",
                    sector=engagement.sector if engagement else DEFAULT_SECTOR,
                    occupation_group=engagement.occupation_group if engagement else None,
                )
                state.engagement_overrides = {
                    o.assumption_id: o.value for o in self.store.overrides(engagement_id)
                }
                self._states[engagement_id] = state
            return state

    def refresh_overrides(self, engagement_id: str) -> None:
        self.get(engagement_id).set_engagement_overrides(
            {o.assumption_id: o.value for o in self.store.overrides(engagement_id)}
        )

    def refresh_occupation_group(self, engagement_id: str) -> None:
        engagement = self.store.get_engagement(engagement_id)
        self.get(engagement_id).set_occupation_group(
            engagement.occupation_group if engagement else None
        )

    def forget(self) -> None:
        """Drop every cached state. Used by tests to prove nothing is lost on restart."""
        with self._lock:
            self._states.clear()
