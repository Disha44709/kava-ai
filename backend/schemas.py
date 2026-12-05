"""Shared JSON contracts for every ProcureX agent.

All agents return an AgentResult. Every Finding carries its evidence (document,
page or sheet/row, the exact text and, for PDFs, the bounding box), a
confidence in [0, 1] and an explicit human-review flag.
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field, field_validator

Severity = Literal["INFO", "LOW", "MEDIUM", "HIGH", "CRITICAL"]
FindingStatus = Literal["VERIFIED", "POSSIBLE", "REVIEW"]
SpecStatus = Literal["COMPLIANT", "NON_COMPLIANT", "MISSING", "REVIEW"]
RedTeamVerdict = Literal["ACCEPTED", "CHALLENGED", "NEEDS_HUMAN_REVIEW"]
AgentStatus = Literal["CLEAR", "ISSUES_FOUND", "REQUIRES_REVIEW", "ERROR", "SKIPPED"]


class Evidence(BaseModel):
    document: str
    location: str = Field(description="Human-readable location, e.g. 'page 1, table 1, row 4' or 'sheet AP Register, row 3'")
    extracted_text: str = Field(description="Exact text as it appears in the source")
    page: Optional[int] = None
    sheet: Optional[str] = None
    row: Optional[int] = None
    bbox: Optional[list[float]] = Field(default=None, description="PDF bounding box [x0, y0, x1, y1] in points")
    verified: Optional[bool] = Field(default=None, description="Set by the Red Team verifier after re-reading the source")
    verified_by: Optional[str] = Field(default=None, description="How it was confirmed: text layer, ocr (scanned page) or sheet row")
    read_by: str = Field(default="rules", description="Who extracted the value: rules or ai")


class Calculation(BaseModel):
    expression: str = Field(description="Arithmetic expression using only numbers and + - * / ( )")
    result: float
    recomputed: Optional[float] = None
    matches: Optional[bool] = None


class RedTeamReview(BaseModel):
    verdict: RedTeamVerdict
    notes: list[str] = []


class Finding(BaseModel):
    id: str
    agent: str
    issue_type: str
    summary: str
    severity: Severity
    status: FindingStatus = "VERIFIED"
    values: dict[str, Any] = {}
    evidence: list[Evidence] = []
    calculation: Optional[Calculation] = None
    potential_discrepancy: Optional[float] = Field(default=None, description="Amount in currency, pre-tax, if the finding has a money impact")
    currency: Optional[str] = None
    confidence: float
    evidence_complete: bool = True
    human_review_required: bool = True
    recommended_action: str = ""
    red_team: Optional[RedTeamReview] = None

    @field_validator("confidence")
    @classmethod
    def _conf_range(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError("confidence must be within [0, 1]")
        return round(v, 3)


class SpecParameterResult(BaseModel):
    parameter: str
    requirement_text: str
    supplier_parameter: Optional[str] = None
    supplier_value_text: Optional[str] = None
    status: SpecStatus
    reason: str
    comparison: Optional[str] = None
    confidence: float
    evidence: list[Evidence] = []


class AgentResult(BaseModel):
    agent: str
    status: AgentStatus
    findings: list[Finding] = []
    details: dict[str, Any] = {}
    model: str = "deterministic rules (no LLM)"
    runtime_ms: float = 0.0
    errors: list[str] = []


class ActionLogEntry(BaseModel):
    ts: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="milliseconds"))
    actor: str
    action: str
    detail: str = ""
    duration_ms: Optional[float] = None


class CaseReport(BaseModel):
    case_id: str
    generated_at: str = Field(default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds"))
    overall_status: AgentStatus
    headline: str
    documents: list[dict[str, Any]]
    agents: list[AgentResult]
    money: dict[str, Any] = {}
    security_alerts: list[Finding] = []
    supplier_query_draft: Optional[str] = None
    limitations: list[str] = []
    action_log: list[ActionLogEntry] = []
    model: str = ""
    mode: str = "rules"
    ai_usage: dict[str, Any] = {}
    rejected_ai_proposals: list[Finding] = []
    runtime_ms: float = 0.0

    def all_findings(self) -> list[Finding]:
        out: list[Finding] = []
        for a in self.agents:
            out.extend(a.findings)
        return out
