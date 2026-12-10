"""Unit tests for autonomous hot-lead delivery (Telegram, webhook, local queue)."""

from __future__ import annotations

from pathlib import Path

import httpx

from app.config import Settings
from app.db import Database, compute_fingerprint
from app.delivery import dispatch_hot_lead
from app.models import EnrichmentData, LeadQualification, RawJob


async def test_dispatch_telegram_and_webhook(tmp_path: Path) -> None:
    db = Database(str(tmp_path / "delivery.db"))
    db.init_db()
    db.create_run("run_d1", "manual")

    job = RawJob(
        source="remotive",
        external_id="d1",
        source_url="https://remotive.com/jobs/d1",
        company_name="AlertCo",
        title="RevOps Lead",
        description_text="Manual Salesforce updates and spreadsheet reporting.",
    )
    lead, _ = db.insert_lead(
        fingerprint=compute_fingerprint(job.company_name, job.title),
        run_id="run_d1",
        job=job,
        pre_score=50,
        matched_signals=["crm_revops"],
        enrichment=EnrichmentData(domain="alertco.io"),
        qualification=LeadQualification(
            icp_score=86,
            fit_tier="hot",
            pain_category="crm_sales_ops",
            signal_quote="Manual Salesforce updates and spreadsheet reporting",
            pain_summary="Manual CRM updates.",
            automation_angle="Automate CRM sync.",
            target_decision_maker="VP Sales",
            outreach_subject="Automating Salesforce updates",
            outreach_message="Msg1. Msg2. Msg3.",
        ),
        quote_verified=True,
        qualifier_mode="heuristic",
        prompt_tokens=0,
        completion_tokens=0,
        cost_usd=0.0,
        raw_excerpt=job.description_text,
    )
    assert lead is not None

    seen_requests: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((str(request.url), dict(request.headers)))
        return httpx.Response(200, json={"ok": True})

    settings = Settings(
        database_path=str(tmp_path / "delivery.db"),
        telegram_bot_token="12345:abc",
        telegram_chat_id="-100999",
        crm_webhook_url="https://crm.example.com/hook",
        api_key="hook-key",
        scheduler_enabled=False,
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        sent = await dispatch_hot_lead(
            lead,
            run_id="run_d1",
            db=db,
            settings=settings,
            client=client,
        )

    assert sent is True
    assert len(seen_requests) == 2
    assert "api.telegram.org/bot12345:abc/sendMessage" in seen_requests[0][0]
    assert seen_requests[1][0] == "https://crm.example.com/hook"
    assert seen_requests[1][1]["x-lead-engine-event"] == "lead.qualified"
    assert seen_requests[1][1]["x-api-key"] == "hook-key"

    detail = db.get_lead(lead.id)
    assert detail is not None
    assert len(detail.deliveries) == 2
    assert all(d.status == "sent" for d in detail.deliveries)
