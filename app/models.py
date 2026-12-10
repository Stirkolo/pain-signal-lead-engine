"""Pydantic data contracts for the Pain-Signal Lead Engine."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

FitTier = Literal["hot", "warm", "skip"]
PainCategory = Literal[
    "ops_manual_work",
    "data_reporting",
    "crm_sales_ops",
    "support_triage",
    "finance_backoffice",
    "other",
]
LeadStatus = Literal["new", "approved", "rejected"]


class RawJob(BaseModel):
    """Normalized job posting fetched from an external job board."""

    source: str
    external_id: str
    source_url: str
    company_name: str
    title: str
    description_text: str
    location: str = ""
    remote: bool = False
    tags: list[str] = Field(default_factory=list)
    posted_at: str = ""
    company_url: str = ""


class EnrichmentData(BaseModel):
    """Lightweight company website enrichment result."""

    domain: str | None = None
    website_url: str | None = None
    page_title: str = ""
    meta_description: str = ""
    tech_stack: list[str] = Field(default_factory=list)
    reachable: bool = False
    error: str | None = None


class LeadQualification(BaseModel):
    """Structured qualification output from LLM or deterministic heuristic."""

    icp_score: int = Field(ge=0, le=100)
    fit_tier: FitTier
    pain_category: PainCategory
    signal_quote: str
    pain_summary: str
    automation_angle: str
    target_decision_maker: str
    outreach_subject: str
    outreach_message: str


class DeliveryRecord(BaseModel):
    """Audit log entry for a hot-lead delivery attempt."""

    id: int
    lead_id: int
    run_id: str
    channel: str
    status: str
    response_code: int | None = None
    error: str | None = None
    delivered_at: str


class LeadRecord(BaseModel):
    """Persisted lead returned by list/status endpoints and RunSummary.hot_leads."""

    id: int
    fingerprint: str
    run_id: str
    source: str
    source_url: str
    company_name: str
    company_domain: str | None = None
    role_title: str
    location: str = ""
    remote: bool = False
    posted_at: str = ""
    pre_score: int = 0
    matched_signals: list[str] = Field(default_factory=list)
    icp_score: int = Field(ge=0, le=100)
    fit_tier: FitTier
    pain_category: PainCategory
    signal_quote: str
    quote_verified: bool = False
    pain_summary: str
    automation_angle: str
    target_decision_maker: str
    outreach_subject: str
    outreach_message: str
    enrichment: dict[str, Any] = Field(default_factory=dict)
    qualifier_mode: str = "heuristic"
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    status: LeadStatus = "new"
    notes: str | None = None
    created_at: str


class LeadDetail(LeadRecord):
    """Extended lead payload including raw excerpt and delivery history."""

    raw_excerpt: str = ""
    deliveries: list[DeliveryRecord] = Field(default_factory=list)


class RunTriggerRequest(BaseModel):
    """Request body for POST /api/runs/trigger."""

    sources: list[str] = Field(default_factory=lambda: ["arbeitnow", "remotive", "remoteok"])
    max_candidates: int | None = Field(default=None, ge=1, le=50)
    use_llm: bool = True
    min_score_alert: int | None = Field(default=None, ge=0, le=100)


class RunSummary(BaseModel):
    """Summary returned by pipeline execution and /api/runs/trigger."""

    id: str
    trigger_type: str
    status: str
    started_at: str
    finished_at: str | None = None
    duration_ms: int = 0
    fetched_count: int = 0
    prefiltered_count: int = 0
    new_candidates_count: int = 0
    qualified_count: int = 0
    hot_count: int = 0
    dispatched_count: int = 0
    total_cost_usd: float = 0.0
    source_stats: dict[str, int] = Field(default_factory=dict)
    errors: list[str] = Field(default_factory=list)
    hot_leads: list[LeadRecord] = Field(default_factory=list)


class LeadStatusPatch(BaseModel):
    """Request body for PATCH /api/leads/{lead_id}/status."""

    status: LeadStatus
    notes: str | None = None


class StatsResponse(BaseModel):
    """Aggregated metrics returned by GET /api/stats."""

    total_leads: int = 0
    hot_leads: int = 0
    warm_leads: int = 0
    skip_leads: int = 0
    approved_leads: int = 0
    rejected_leads: int = 0
    total_runs: int = 0
    total_cost_usd: float = 0.0
    avg_cost_per_lead_usd: float = 0.0
    last_run_at: str | None = None
    last_run_status: str | None = None
    source_breakdown: dict[str, int] = Field(default_factory=dict)
    pain_breakdown: dict[str, int] = Field(default_factory=dict)
