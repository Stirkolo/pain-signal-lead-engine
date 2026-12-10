"""LLM and heuristic lead qualification with anti-hallucination quote verification."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from openai import AsyncOpenAI
from pydantic import ValidationError

from app.models import EnrichmentData, FitTier, LeadQualification, PainCategory, RawJob

logger = logging.getLogger(__name__)

# gpt-4o-mini pricing per 1M tokens (USD)
GPT4O_MINI_INPUT_PER_1M = 0.15
GPT4O_MINI_OUTPUT_PER_1M = 0.60

QUALIFICATION_JSON_SCHEMA: dict[str, Any] = {
    "name": "lead_qualification",
    "strict": True,
    "schema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "icp_score": {"type": "integer", "minimum": 0, "maximum": 100},
            "fit_tier": {"type": "string", "enum": ["hot", "warm", "skip"]},
            "pain_category": {
                "type": "string",
                "enum": [
                    "ops_manual_work",
                    "data_reporting",
                    "crm_sales_ops",
                    "support_triage",
                    "finance_backoffice",
                    "other",
                ],
            },
            "signal_quote": {"type": "string"},
            "pain_summary": {"type": "string"},
            "automation_angle": {"type": "string"},
            "target_decision_maker": {"type": "string"},
            "outreach_subject": {"type": "string"},
            "outreach_message": {"type": "string"},
        },
        "required": [
            "icp_score",
            "fit_tier",
            "pain_category",
            "signal_quote",
            "pain_summary",
            "automation_angle",
            "target_decision_maker",
            "outreach_subject",
            "outreach_message",
        ],
    },
}

_SYSTEM_PROMPT = """You are a B2B lead qualification analyst for an AI & workflow automation agency
(specializing in Python, FastAPI, n8n, APIs, CRM/ERP integration, and AI agents).
Analyze the job posting and optional company website enrichment to decide whether
this company has automatable operational pain.

Rules:
1. icp_score (0-100):
   - 75-100 ("hot"): clear manual bottleneck (spreadsheets, copy-paste, CRM hygiene,
     ticket triage, invoicing, reporting) where automation saves hours weekly.
   - 45-74 ("warm"): moderate operational or workflow coordination needs.
   - 0-44 ("skip"): pure software engineering with no ops bottleneck, or unrelated role.
2. fit_tier MUST align with icp_score ("hot" >= 75, "warm" 45-74, "skip" < 45).
3. signal_quote MUST be an exact verbatim short quote (6-25 words) copied directly
   from the job posting text. Do not paraphrase or invent text.
4. outreach_message MUST be exactly 3 concise sentences tied directly to the quoted
   pain signal, proposing a concrete automation deliverable without fluff.
5. Output valid JSON matching the schema."""


def calculate_cost_usd(
    prompt_tokens: int,
    completion_tokens: int,
    model: str = "gpt-4o-mini",
) -> float:
    """Compute exact USD cost from token counts."""
    _ = model  # Pricing currently parameterized for gpt-4o-mini
    cost = (prompt_tokens / 1_000_000.0) * GPT4O_MINI_INPUT_PER_1M + (
        completion_tokens / 1_000_000.0
    ) * GPT4O_MINI_OUTPUT_PER_1M
    return round(cost, 8)


def _normalize_for_quote(text: str) -> str:
    cleaned = (text or "").lower()
    cleaned = cleaned.replace("\u2019", "'").replace("\u2018", "'")
    cleaned = cleaned.replace("\u201c", '"').replace("\u201d", '"')
    cleaned = re.sub(r"[^\w\s]", " ", cleaned, flags=re.UNICODE)
    return re.sub(r"\s+", " ", cleaned).strip()


def verify_quote(quote: str, raw_text: str) -> bool:
    """Verify that signal_quote is grounded in raw_text (exact or normalized match)."""
    norm_quote = _normalize_for_quote(quote)
    norm_raw = _normalize_for_quote(raw_text)
    if not norm_quote or not norm_raw or len(norm_quote) < 12:
        return False

    quote_tokens = norm_quote.split()
    if len(quote_tokens) < 3:
        return False

    if norm_quote in norm_raw:
        return True

    # Allow minor punctuation/word elision only if a local sliding window matches >= 85%
    if len(quote_tokens) < 5:
        return False

    raw_tokens = norm_raw.split()
    q_set = set(quote_tokens)
    win_size = len(quote_tokens) + 2
    if len(raw_tokens) <= win_size:
        overlap = len(q_set & set(raw_tokens)) / len(q_set)
        return overlap >= 0.85

    for i in range(0, len(raw_tokens) - win_size + 1):
        window = set(raw_tokens[i : i + win_size])
        if len(q_set & window) / len(q_set) >= 0.85:
            return True
    return False


def _pick_grounded_quote(job: RawJob, matched_signals: list[str]) -> str:
    text = f"{job.title}. {job.description_text}".strip()
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+|\n+", text) if len(s.strip()) >= 20]
    keywords = (
        "manual",
        "spreadsheet",
        "excel",
        "csv",
        "crm",
        "hubspot",
        "salesforce",
        "zendesk",
        "intercom",
        "ticket",
        "triage",
        "reconcil",
        "invoic",
        "report",
        "workflow",
        "automate",
        "zapier",
        "airtable",
        "n8n",
        "data entry",
        "onboarding",
    )
    for sentence in sentences:
        low = sentence.lower()
        if any(kw in low for kw in keywords):
            return sentence[:220]
    if sentences:
        return sentences[0][:220]
    _ = matched_signals
    return (job.title or text)[:180]


def _infer_pain_category(matched_signals: list[str], text: str) -> PainCategory:
    low = text.lower()
    sig_set = set(matched_signals)
    if "crm_revops" in sig_set or any(
        k in low for k in ("hubspot", "salesforce", "crm", "revops")
    ):
        return "crm_sales_ops"
    if "support_triage" in sig_set or any(
        k in low for k in ("zendesk", "intercom", "ticket", "triage")
    ):
        return "support_triage"
    if "back_office" in sig_set or any(
        k in low for k in ("invoic", "billing", "accounts payable", "reconcil")
    ):
        return "finance_backoffice"
    if "reporting_etl" in sig_set or any(
        k in low for k in ("reporting", "dashboard", "etl", "data pipeline")
    ):
        return "data_reporting"
    if sig_set & {
        "manual_work",
        "spreadsheets",
        "data_entry",
        "workflow_automation",
        "nocode_ops_tools",
    }:
        return "ops_manual_work"
    return "other"


def heuristic_qualify(
    job: RawJob,
    *,
    pre_score: int,
    matched_signals: list[str],
    enrichment: EnrichmentData,
) -> LeadQualification:
    """Deterministic fallback qualifier when LLM is disabled or unavailable."""
    combined = f"{job.title}\n{job.description_text}"
    pain_category = _infer_pain_category(matched_signals, combined)
    quote = _pick_grounded_quote(job, matched_signals)

    bonus = 8 if enrichment.tech_stack else 0
    icp_score = max(15, min(95, pre_score + bonus + 28))
    if icp_score >= 75:
        fit_tier: FitTier = "hot"
    elif icp_score >= 45:
        fit_tier = "warm"
    else:
        fit_tier = "skip"

    dm_map: dict[PainCategory, str] = {
        "crm_sales_ops": "Head of RevOps / VP of Sales",
        "support_triage": "Head of Customer Support / CX Lead",
        "finance_backoffice": "Finance Controller / Head of Finance",
        "data_reporting": "Head of Data / Operations Lead",
        "ops_manual_work": "Head of Operations / COO",
        "other": "Operations Manager",
    }
    angle_map: dict[PainCategory, str] = {
        "crm_sales_ops": (
            "Automate CRM enrichment, lead routing, and bi-directional sync via FastAPI + n8n."
        ),
        "support_triage": (
            "Deploy AI ticket classification, routing, and draft-reply workflows in helpdesk."
        ),
        "finance_backoffice": (
            "Automate invoice extraction, reconciliation, and exception alerts."
        ),
        "data_reporting": (
            "Replace manual CSV/spreadsheet reporting with scheduled ETL "
            "and automated Slack/email digests."
        ),
        "ops_manual_work": (
            "Eliminate copy-paste bottlenecks using event-driven webhooks, "
            "APIs, and LLM extraction."
        ),
        "other": "Audit recurring manual tasks and replace them with scheduled API workflows.",
    }

    stack_note = (
        f" around {', '.join(enrichment.tech_stack[:3])}" if enrichment.tech_stack else ""
    )
    pain_summary = (
        f"{job.company_name} is hiring for {job.title} with clear operational pain signals "
        f"({', '.join(matched_signals[:4]) or 'workflow bottlenecks'})."
    )
    outreach_subject = f"Automating {job.title} bottlenecks at {job.company_name}"
    outreach_message = (
        f'Noticed in your {job.title} posting: "{quote[:120]}". '
        f"We build lightweight Python and n8n automations{stack_note} that eliminate "
        "that manual workflow before you have to scale headcount for it. "
        "Open to a 10-minute teardown showing how we'd automate the first bottleneck this week?"
    )

    return LeadQualification(
        icp_score=icp_score,
        fit_tier=fit_tier,
        pain_category=pain_category,
        signal_quote=quote,
        pain_summary=pain_summary,
        automation_angle=angle_map[pain_category],
        target_decision_maker=dm_map[pain_category],
        outreach_subject=outreach_subject,
        outreach_message=outreach_message,
    )


def _build_user_prompt(
    job: RawJob,
    pre_score: int,
    matched_signals: list[str],
    enrichment: EnrichmentData,
) -> str:
    enrich_summary = {
        "domain": enrichment.domain,
        "page_title": enrichment.page_title,
        "meta_description": enrichment.meta_description,
        "tech_stack": enrichment.tech_stack,
    }
    excerpt = (job.description_text or "")[:3200]
    return (
        f"Company: {job.company_name}\n"
        f"Role: {job.title}\n"
        f"Location: {job.location} (remote={job.remote})\n"
        f"Source: {job.source}\n"
        f"Pre-filter score: {pre_score}, matched signals: {matched_signals}\n"
        f"Company enrichment: {json.dumps(enrich_summary)}\n\n"
        f"Job Description:\n{excerpt}"
    )


async def qualify_lead(
    job: RawJob,
    *,
    pre_score: int,
    matched_signals: list[str],
    enrichment: EnrichmentData,
    use_llm: bool = True,
    openai_api_key: str = "",
    openai_model: str = "gpt-4o-mini",
    client: AsyncOpenAI | None = None,
) -> tuple[LeadQualification, bool, str, int, int, float]:
    """Qualify a lead using OpenAI structured output or heuristic fallback.

    Returns:
        (qualification, quote_verified, qualifier_mode, prompt_tokens, completion_tokens, cost_usd)
    """
    raw_text = f"{job.title}\n{job.description_text}"

    if not use_llm or (not openai_api_key and client is None):
        qual = heuristic_qualify(
            job,
            pre_score=pre_score,
            matched_signals=matched_signals,
            enrichment=enrichment,
        )
        verified = verify_quote(qual.signal_quote, raw_text)
        return qual, verified, "heuristic", 0, 0, 0.0

    llm_client = client or AsyncOpenAI(api_key=openai_api_key)
    user_prompt = _build_user_prompt(job, pre_score, matched_signals, enrichment)

    total_prompt_tokens = 0
    total_completion_tokens = 0
    last_error: Exception | None = None

    for attempt in range(2):
        try:
            messages: list[dict[str, str]] = [
                {"role": "system", "content": _SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ]
            if attempt == 1:
                messages.append(
                    {
                        "role": "user",
                        "content": "Previous response was invalid JSON or missed required fields. "
                        "Return ONLY valid JSON matching the exact schema.",
                    }
                )

            response = await llm_client.chat.completions.create(
                model=openai_model,
                temperature=0.2,
                response_format={
                    "type": "json_schema",
                    "json_schema": QUALIFICATION_JSON_SCHEMA,
                },
                messages=messages,  # type: ignore[arg-type]
            )
            usage = getattr(response, "usage", None)
            if usage is not None:
                total_prompt_tokens += int(getattr(usage, "prompt_tokens", 0) or 0)
                total_completion_tokens += int(getattr(usage, "completion_tokens", 0) or 0)

            content = response.choices[0].message.content or ""
            parsed = json.loads(content)
            qual = LeadQualification.model_validate(parsed)
            # Enforce deterministic alignment between icp_score and fit_tier
            expected_tier: FitTier = (
                "hot" if qual.icp_score >= 75 else "warm" if qual.icp_score >= 45 else "skip"
            )
            if qual.fit_tier != expected_tier:
                qual = qual.model_copy(update={"fit_tier": expected_tier})
            verified = verify_quote(qual.signal_quote, raw_text)
            cost = calculate_cost_usd(total_prompt_tokens, total_completion_tokens, openai_model)
            return (
                qual,
                verified,
                f"llm:{openai_model}",
                total_prompt_tokens,
                total_completion_tokens,
                cost,
            )
        except (json.JSONDecodeError, ValidationError, KeyError, IndexError, TypeError) as exc:
            last_error = exc
            logger.warning("LLM qualification parse retry (attempt %d): %s", attempt + 1, exc)
        except Exception as exc:
            last_error = exc
            logger.warning("LLM qualification API error: %s", exc)
            break

    logger.warning("Falling back to heuristic qualification after LLM failure: %s", last_error)
    qual = heuristic_qualify(
        job,
        pre_score=pre_score,
        matched_signals=matched_signals,
        enrichment=enrichment,
    )
    verified = verify_quote(qual.signal_quote, raw_text)
    cost = calculate_cost_usd(total_prompt_tokens, total_completion_tokens, openai_model)
    return qual, verified, "heuristic", total_prompt_tokens, total_completion_tokens, cost
