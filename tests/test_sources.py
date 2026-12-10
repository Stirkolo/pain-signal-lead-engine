"""Unit tests for HTML stripping, source normalization, and pain-signal prefiltering."""

from __future__ import annotations

import json

import httpx

from app.models import RawJob
from app.sources import (
    fetch_arbeitnow,
    fetch_remoteok,
    fetch_remotive,
    fetch_sources,
    prefilter_and_score,
    strip_html,
)


def test_strip_html_cleans_tags_and_entities() -> None:
    raw = (
        "<div><h1>Operations Coordinator</h1>"
        "<script>alert('xss')</script>"
        "<p>Manage <strong>manual</strong> CSV &amp; spreadsheet exports.</p>"
        "<ul><li>HubSpot CRM hygiene</li><li>Zendesk ticket triage</li></ul></div>"
    )
    cleaned = strip_html(raw)
    assert "<" not in cleaned
    assert "alert" not in cleaned
    assert "Manage manual CSV & spreadsheet exports." in cleaned
    assert "HubSpot CRM hygiene" in cleaned
    assert "Zendesk ticket triage" in cleaned


def test_prefilter_scores_pain_signals_and_filters_hardware() -> None:
    pain_job = RawJob(
        source="remotive",
        external_id="1",
        source_url="https://remotive.com/jobs/1",
        company_name="Acme Logistics",
        title="Operations Coordinator",
        description_text=(
            "We need help with manual data entry across Excel spreadsheets, "
            "HubSpot CRM updates, and Zendesk ticket triage."
        ),
        tags=["operations", "crm"],
    )
    score, signals = prefilter_and_score(pain_job)
    assert score >= 50
    assert "manual_work" in signals
    assert "spreadsheets" in signals
    assert "crm_revops" in signals
    assert "support_triage" in signals
    assert "ops_role_title" in signals

    hw_job = RawJob(
        source="arbeitnow",
        external_id="2",
        source_url="https://arbeitnow.com/jobs/2",
        company_name="SiliconFab",
        title="Senior PCB Layout & Embedded Firmware Engineer",
        description_text=(
            "Design multi-layer high-speed PCBs, schematics, and bring-up lab testing."
        ),
        tags=["hardware", "embedded"],
    )
    hw_score, hw_signals = prefilter_and_score(hw_job)
    assert hw_score == 0
    assert hw_signals == []


async def test_source_fetchers_and_error_isolation() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "arbeitnow" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "slug": "ops-1",
                            "company_name": "FlowOps GmbH",
                            "title": "Business Operations Manager",
                            "description": "<p>Manual invoice reconciliation in Excel.</p>",
                            "remote": True,
                            "url": "https://www.arbeitnow.com/view/ops-1",
                            "tags": ["Operations"],
                            "location": "Berlin",
                            "created_at": 1733788800,
                        }
                    ]
                },
            )
        if "remotive" in url:
            return httpx.Response(500, json={"error": "upstream down"})
        if "remoteok" in url:
            return httpx.Response(
                200,
                content=json.dumps(
                    [
                        {"legal": "RemoteOK API legal notice"},
                        {
                            "id": "999",
                            "company": "ScaleDesk",
                            "position": "RevOps Specialist",
                            "tags": ["salesforce", "ops"],
                            "description": "<p>Fix manual HubSpot &amp; Salesforce sync.</p>",
                            "location": "Worldwide",
                            "url": "/remote-jobs/999",
                            "date": "2026-12-09T12:00:00+00:00",
                        },
                    ]
                ).encode(),
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        an_jobs = await fetch_arbeitnow(client)
        assert len(an_jobs) == 1
        assert an_jobs[0].company_name == "FlowOps GmbH"
        assert "Manual invoice reconciliation in Excel." in an_jobs[0].description_text

        rok_jobs = await fetch_remoteok(client)
        assert len(rok_jobs) == 1  # legal item 0 skipped
        assert rok_jobs[0].source_url == "https://remoteok.com/remote-jobs/999"

        # Remotive fails with 500, others succeed
        jobs, stats, errors = await fetch_sources(
            ["arbeitnow", "remotive", "remoteok"],
            client=client,
        )
        assert stats["arbeitnow"] == 1
        assert stats["remoteok"] == 1
        assert stats["remotive"] == 0
        assert len(jobs) == 2
        assert len(errors) == 1
        assert "remotive" in errors[0]
        try:
            await fetch_remotive(client)
        except httpx.HTTPStatusError:
            pass
