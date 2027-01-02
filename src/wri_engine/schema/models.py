"""Canonical data models.

Every source system (a county HR CSV export today, NFC or Oracle HCM later) is translated
into these models by an adapter. The cost engine reads nothing else.

Money is `Decimal`. Dates are timezone-naive `datetime.date`.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from wri_engine.schema.enums import (
    OFFSET_COMPONENTS,
    ActionType,
    AppealForum,
    AppealOutcome,
    CostComponent,
    CoverageMethod,
    DecidingOfficialLevel,
    FLSAStatus,
    InvestigationType,
    SeparationReason,
    Shift,
)

_DEFAULT_ANNUAL_PAID_HOURS = 2080


class CanonicalModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class Employee(CanonicalModel):
    employee_id: str
    department: str
    role_family: str
    job_title: str
    job_class_code: str
    pay_grade: str
    pay_step: int = Field(ge=1, le=20)
    annual_base_salary: Decimal = Field(gt=0)
    hourly_base_rate: Decimal = Field(gt=0)
    flsa_status: FLSAStatus
    bargaining_unit: str
    is_sworn: bool
    minimum_staffing_role: bool
    #: How a post is covered when this employee is away. Defaults to overtime, which is what
    #: every public-sector minimum-staffing post does, so existing data is unaffected.
    coverage_method: CoverageMethod = CoverageMethod.OVERTIME
    standard_shift_hours: Decimal = Field(gt=0, le=24)
    annual_paid_hours: int = Field(default=_DEFAULT_ANNUAL_PAID_HOURS, gt=0)
    schedule_id: str = "civilian_5x8"
    benefits_group: str = "civilian"
    turnover_profile: str = "civilian_standard"
    work_location: str
    supervisor_id: str | None = None
    hire_date: date
    separation_date: date | None = None
    separation_reason: SeparationReason | None = None

    @model_validator(mode="after")
    def _separation_consistency(self) -> Employee:
        if self.separation_date is not None and self.separation_date < self.hire_date:
            raise ValueError("separation_date precedes hire_date")
        return self

    def is_active_on(self, when: date) -> bool:
        if when < self.hire_date:
            return False
        return self.separation_date is None or when <= self.separation_date


class DisciplineAction(CanonicalModel):
    action_id: str
    employee_id: str
    incident_date: date
    proposal_date: date | None = None
    decision_date: date
    misconduct_category: str
    misconduct_subtype: str
    #: Who gave the misconduct code when the export did not: "classifier" (coded from the
    #: record's words) or "person" (a person's check of the classifier's code). None when
    #: the export's own code was used. Never costed.
    misconduct_coded_by: str | None = None
    action_type: ActionType
    suspension_days: int = Field(default=0, ge=0)
    suspension_start_date: date | None = None
    was_investigated: bool = False
    investigation_type: InvestigationType | None = None
    deciding_official_level: DecidingOfficialLevel
    deciding_official_id: str | None = None
    position_abolished: bool = False
    #: Hours billed by an outside investigator. Private employers often retain a law firm or
    #: a specialist firm rather than use an internal investigator; public records normally
    #: leave this at zero, in which case no line item is produced.
    outside_investigator_hours: Decimal = Field(default=Decimal("0"), ge=0)
    #: Whether the employer has a written workplace conduct policy applying to all employees.
    #: 29 CFR 541.602(b)(5) allows an unpaid disciplinary suspension of an exempt employee
    #: only when one exists, so the C3-offset turns on this.
    #:
    #: Defaults to True: nearly every employer has one, it is the lighter assumption under
    #: rule 13 (it allows the saving, so it lowers net cost rather than inflating it), and it
    #: leaves data loaded before this field existed costing exactly as it did. The private
    #: intake template asks for it rather than relying on the default.
    written_conduct_policy: bool = True
    #: The shift the incident happened on, which may not be the one the person works now.
    #: Never costed; used only to place the action in a group for the outlook. Unknown
    #: unless the record says.
    incident_shift: Shift = Shift.UNKNOWN
    #: Where the incident happened, when the record says. For someone who has since moved,
    #: this is not the location on today's roster. Never costed.
    incident_location: str | None = None

    @model_validator(mode="after")
    def _investigation_consistency(self) -> DisciplineAction:
        if self.was_investigated and self.investigation_type is None:
            raise ValueError("was_investigated is true but investigation_type is missing")
        return self


class AdminLeavePeriod(CanonicalModel):
    leave_id: str
    employee_id: str
    action_id: str | None = None
    start_date: date
    end_date: date
    paid: bool = True

    @model_validator(mode="after")
    def _dates_ordered(self) -> AdminLeavePeriod:
        if self.end_date < self.start_date:
            raise ValueError("end_date precedes start_date")
        return self

    @property
    def calendar_days(self) -> int:
        return (self.end_date - self.start_date).days + 1


class Assignment(CanonicalModel):
    """Where someone worked, and on which shift, for a stretch of time.

    The roster says where a person works today. An assignment history says where they were
    on each day, so a group's staffing time is counted where it was actually spent. Never
    costed: it changes no dollar, only which group a day of work belongs to.
    """

    employee_id: str
    start_date: date
    #: Blank means the assignment is current.
    end_date: date | None = None
    #: Blank means the location on the roster.
    work_location: str | None = None
    shift: Shift = Shift.UNKNOWN

    @model_validator(mode="after")
    def _dates_ordered(self) -> Assignment:
        if self.end_date is not None and self.end_date < self.start_date:
            raise ValueError("end_date precedes start_date")
        return self

    def covers(self, day: date) -> bool:
        return self.start_date <= day and (self.end_date is None or day <= self.end_date)


class AppealOrGrievance(CanonicalModel):
    appeal_id: str
    action_id: str
    forum: AppealForum
    filed_date: date
    resolution_date: date | None = None
    outcome: AppealOutcome
    back_pay_awarded: Decimal = Decimal("0")
    settlement_amount: Decimal = Decimal("0")
    outside_counsel_hours: Decimal = Decimal("0")
    #: The part of the award, settlement and defence cost an insurer paid. Recorded so the
    #: employer's own burden can be separated from the total exposure; credited back as a
    #: C7-offset rather than quietly netted off.
    insurer_paid_amount: Decimal = Field(default=Decimal("0"), ge=0)
    #: The retention or deductible the employer bore under a liability policy before the
    #: insurer paid anything.
    insurance_retention_paid: Decimal = Field(default=Decimal("0"), ge=0)

    @model_validator(mode="after")
    def _pending_has_no_resolution(self) -> AppealOrGrievance:
        if self.outcome == AppealOutcome.PENDING and self.resolution_date is not None:
            raise ValueError("a pending appeal cannot carry a resolution_date")
        return self

    @property
    def is_open(self) -> bool:
        return self.outcome == AppealOutcome.PENDING or self.resolution_date is None


class Separation(CanonicalModel):
    """Modeled explicitly (though derivable from Employee) so C5 has one clear input."""

    employee_id: str
    separation_date: date
    separation_reason: SeparationReason
    linked_action_id: str | None = None
    position_refilled: bool = False
    refill_date: date | None = None
    position_abolished: bool = False
    #: Whether a separation or severance agreement was signed.
    separation_agreement: bool = False
    #: What the employer actually paid under it. Counted only when present: an agreement
    #: with no amount recorded is reported as a cost that cannot be counted, never estimated.
    severance_amount: Decimal = Field(default=Decimal("0"), ge=0)
    #: Whether the separated employee filed an unemployment claim.
    unemployment_claim_filed: bool = False
    #: Benefits actually charged to the employer's unemployment account.
    unemployment_benefits_charged: Decimal = Field(default=Decimal("0"), ge=0)

    @model_validator(mode="after")
    def _refill_consistency(self) -> Separation:
        if self.position_refilled and self.refill_date is None:
            raise ValueError("position_refilled is true but refill_date is missing")
        if self.position_abolished and self.position_refilled:
            raise ValueError("a position cannot be both abolished and refilled")
        return self


class CostLineItem(BaseModel):
    """One explainable dollar amount.

    `formula` is written for a person to read; `inputs` carries the actual values used;
    `assumption_ids` lists every assumption consumed. Together they make the number
    reproducible by hand.
    """

    model_config = ConfigDict(extra="forbid")

    action_id: str
    employee_id: str
    component: CostComponent
    subcomponent: str
    amount: Decimal
    formula: str
    inputs: dict = Field(default_factory=dict)
    assumption_ids: list[str] = Field(default_factory=list)
    cost_incomplete: bool = False

    @field_validator("amount")
    @classmethod
    def _quantize(cls, v: Decimal) -> Decimal:
        return Decimal(v)

    @model_validator(mode="after")
    def _sign_convention(self) -> CostLineItem:
        if self.component in OFFSET_COMPONENTS:
            if self.amount > 0:
                raise ValueError(f"{self.component} line items must be zero or negative")
        elif self.amount < 0:
            raise ValueError(f"{self.component} line items must not be negative")
        return self


class CanonicalDataset(BaseModel):
    """Everything the engine needs, already translated out of the source format."""

    model_config = ConfigDict(extra="forbid")

    employees: list[Employee] = Field(default_factory=list)
    actions: list[DisciplineAction] = Field(default_factory=list)
    leave_periods: list[AdminLeavePeriod] = Field(default_factory=list)
    appeals: list[AppealOrGrievance] = Field(default_factory=list)
    separations: list[Separation] = Field(default_factory=list)
    #: Optional. Without it, a person's time is counted where the roster puts them now.
    assignments: list[Assignment] = Field(default_factory=list)

    def employees_by_id(self) -> dict[str, Employee]:
        return {e.employee_id: e for e in self.employees}

    def leave_by_action(self) -> dict[str, list[AdminLeavePeriod]]:
        out: dict[str, list[AdminLeavePeriod]] = {}
        for leave in self.leave_periods:
            if leave.action_id:
                out.setdefault(leave.action_id, []).append(leave)
        return out

    def appeals_by_action(self) -> dict[str, list[AppealOrGrievance]]:
        out: dict[str, list[AppealOrGrievance]] = {}
        for appeal in self.appeals:
            out.setdefault(appeal.action_id, []).append(appeal)
        return out

    def separations_by_action(self) -> dict[str, Separation]:
        return {s.linked_action_id: s for s in self.separations if s.linked_action_id}

    def assignments_by_employee(self) -> dict[str, list[Assignment]]:
        """Each person's assignments, earliest first."""
        out: dict[str, list[Assignment]] = {}
        for assignment in sorted(self.assignments, key=lambda a: (a.employee_id, a.start_date)):
            out.setdefault(assignment.employee_id, []).append(assignment)
        return out
