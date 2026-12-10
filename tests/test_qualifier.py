"""Unit tests for quote anti-hallucination, cost math, LLM retry, and heuristic fallback."""

from __future__ import annotations

import json
from types import SimpleNamespace

from app.models import EnrichmentData, RawJob
from app.qualifier import calculate_cost_usd, qualify_lead, verify_quote


def test_verify_quote_exact_normalized_and_fabricated() -> None:
    raw = (
        "Operations Coordinator\n"
        "We spend 12 hours every week manually copying CSV invoices into QuickBooks & HubSpot!"
    )
    # Exact substring
    assert verify_quote("manually copying CSV invoices into QuickBooks", raw) is True
    # Punctuation / smart-quote / casing normalized match
    assert verify_quote("Manually copying CSV invoices into QuickBooks & HubSpot", raw) is True
    # Fabricated quote rejected
    assert (
        verify_quote(
            "team wastes forty hours building custom Kubernetes clusters daily",
            raw,
        )
        is False
    )
    # Too short / empty rejected
    assert verify_quote("CSV", raw) is False


def test_calculate_cost_usd_gpt4o_mini() -> None:
    # 1,000,000 prompt tokens ($0.15) + 1,000,000 completion tokens ($0.60) = $0.75
    assert calculate_cost_usd(1_000_000, 1_000_000) == 0.75
    # 1,000 prompt + 500 completion = 0.00015 + 0.0003 = 0.00045
    assert calculate_cost_usd(1000, 500) == 0.00045


async def test_qualify_lead_mocked_llm_with_malformed_retry() -> None:
    job = RawJob(
        source="arbeitnow",
        external_id="10",
        source_url="https://arbeitnow.com/jobs/10",
        company_name="LedgerFlow",
        title="Finance Operations Specialist",
        description_text=(
            "You will manually reconcile Stripe payouts against bank CSV exports every Friday."
        ),
    )

    valid_payload = {
        "icp_score": 88,
        "fit_tier": "hot",
        "pain_category": "finance_backoffice",
        "signal_quote": "manually reconcile Stripe payouts against bank CSV exports",
        "pain_summary": "Weekly manual Stripe-to-bank CSV reconciliation.",
        "automation_angle": "Scheduled FastAPI + n8n reconciliation pipeline.",
        "target_decision_maker": "Head of Finance",
        "outreach_subject": "Automating Friday Stripe-to-bank CSV reconciliation",
        "outreach_message": (
            "Saw you are hiring to manually reconcile Stripe payouts against bank CSV exports. "
            "We replace that exact spreadsheet step with an automated daily pipeline. "
            "Worth a quick 10-minute look?"
        ),
    }

    calls = 0

    class _FakeCompletions:
        async def create(self, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                return SimpleNamespace(
                    choices=[SimpleNamespace(message=SimpleNamespace(content="{bad json"))],
                    usage=SimpleNamespace(prompt_tokens=200, completion_tokens=20),
                )
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(message=SimpleNamespace(content=json.dumps(valid_payload)))
                ],
                usage=SimpleNamespace(prompt_tokens=800, completion_tokens=180),
            )

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))

    qual, verified, mode, p_tok, c_tok, cost = await qualify_lead(
        job,
        pre_score=52,
        matched_signals=["manual_work", "spreadsheets", "back_office"],
        enrichment=EnrichmentData(domain="ledgerflow.io", tech_stack=["Stripe"]),
        use_llm=True,
        openai_api_key="sk-test",
        openai_model="gpt-4o-mini",
        client=fake_client,  # type: ignore[arg-type]
    )

    assert calls == 2
    assert qual.icp_score == 88
    assert qual.fit_tier == "hot"
    assert verified is True
    assert mode == "llm:gpt-4o-mini"
    assert p_tok == 1000
    assert c_tok == 200
    assert cost == calculate_cost_usd(1000, 200)


async def test_qualify_lead_heuristic_fallback() -> None:
    job = RawJob(
        source="remotive",
        external_id="11",
        source_url="https://remotive.com/jobs/11",
        company_name="SupportPulse",
        title="Customer Support Operations Coordinator",
        description_text=(
            "Handle manual Zendesk ticket triage and update HubSpot spreadsheets daily."
        ),
    )
    qual, verified, mode, p_tok, c_tok, cost = await qualify_lead(
        job,
        pre_score=55,
        matched_signals=["manual_work", "support_triage", "crm_revops", "spreadsheets"],
        enrichment=EnrichmentData(domain="supportpulse.com", tech_stack=["Zendesk"]),
        use_llm=False,
        openai_api_key="",
    )
    assert mode == "heuristic"
    assert verified is True
    assert p_tok == 0
    assert c_tok == 0
    assert cost == 0.0
    assert qual.icp_score >= 75
    assert qual.fit_tier == "hot"
