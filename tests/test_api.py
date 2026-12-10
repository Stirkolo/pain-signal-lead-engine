"""Integration tests for FastAPI endpoints, auth, CSV export, and pipeline deduplication."""

from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import EnrichmentData, RawJob


@pytest.fixture
def client_with_auth(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestClient:
    async def fake_fetch_sources(sources, *, timeout_s=15.0, client=None):
        jobs = [
            RawJob(
                source="arbeitnow",
                external_id="a1",
                source_url="https://www.arbeitnow.com/view/a1",
                company_name="OpsScale GmbH",
                title="Operations & CRM Coordinator",
                description_text=(
                    "Manage manual spreadsheet data entry, HubSpot CRM cleanup, "
                    "and Zendesk ticket triage for our B2B team."
                ),
                location="Berlin",
                remote=True,
                tags=["Operations", "HubSpot"],
                posted_at="2026-12-09T09:00:00+00:00",
            ),
            RawJob(
                source="remotive",
                external_id="r1",
                source_url="https://remotive.com/jobs/r1",
                company_name="SiliconFab",
                title="Senior Embedded Firmware Engineer",
                description_text="Bare-metal C and PCB bring-up.",
                location="Remote",
                remote=True,
                tags=["Firmware"],
                posted_at="2026-12-09T08:00:00+00:00",
            ),
        ]
        stats = {s: 1 if s in ("arbeitnow", "remotive") else 0 for s in sources}
        return jobs, stats, []

    async def fake_enrich_company(job, *, client=None):
        return EnrichmentData(
            domain="opsscale.de",
            website_url="https://opsscale.de",
            page_title="OpsScale",
            tech_stack=["HubSpot", "Zendesk"],
            reachable=True,
        )

    monkeypatch.setattr("app.pipeline.fetch_sources", fake_fetch_sources)
    monkeypatch.setattr("app.pipeline.enrich_company", fake_enrich_company)

    settings = Settings(
        database_path=str(tmp_path / "api_test.db"),
        api_key="secret-demo-key",
        scheduler_enabled=False,
        openai_api_key="",
        default_min_score=75,
    )
    app = create_app(settings=settings)
    with TestClient(app) as test_client:
        yield test_client


def test_full_api_flow_and_auth(client_with_auth: TestClient) -> None:
    client = client_with_auth

    # 1. Health check
    health_resp = client.get("/health")
    assert health_resp.status_code == 200
    health = health_resp.json()
    assert health["status"] == "ok"
    assert health["db_ok"] is True
    assert health["scheduler_active"] is False

    # 2. Trigger auth guard: 401 without valid X-API-Key
    unauth = client.post("/api/runs/trigger", json={"use_llm": False})
    assert unauth.status_code == 401

    wrong_key = client.post(
        "/api/runs/trigger",
        headers={"X-API-Key": "wrong"},
        json={"use_llm": False},
    )
    assert wrong_key.status_code == 401

    # 3. Trigger authorized run
    run1 = client.post(
        "/api/runs/trigger",
        headers={"X-API-Key": "secret-demo-key"},
        json={
            "sources": ["arbeitnow", "remotive"],
            "max_candidates": 10,
            "use_llm": False,
            "min_score_alert": 75,
        },
    )
    assert run1.status_code == 200
    summary1 = run1.json()
    assert summary1["fetched_count"] == 2
    assert summary1["prefiltered_count"] == 1
    assert summary1["new_candidates_count"] == 1
    assert summary1["qualified_count"] == 1
    assert summary1["hot_count"] == 1
    assert len(summary1["hot_leads"]) == 1
    lead_id = summary1["hot_leads"][0]["id"]

    # 4. Trigger second identical run -> 0 new candidates (idempotent dedup)
    run2 = client.post(
        "/api/runs/trigger",
        headers={"X-API-Key": "secret-demo-key"},
        json={"sources": ["arbeitnow", "remotive"], "use_llm": False},
    )
    assert run2.status_code == 200
    summary2 = run2.json()
    assert summary2["new_candidates_count"] == 0
    assert summary2["qualified_count"] == 0

    # 5. List leads & detail
    leads_resp = client.get("/api/leads")
    assert leads_resp.status_code == 200
    leads_data = leads_resp.json()
    assert leads_data["total"] == 1
    assert leads_data["items"][0]["company_name"] == "OpsScale GmbH"
    assert leads_data["items"][0]["quote_verified"] is True

    detail_resp = client.get(f"/api/leads/{lead_id}")
    assert detail_resp.status_code == 200
    detail = detail_resp.json()
    assert "raw_excerpt" in detail
    assert len(detail["deliveries"]) == 1
    assert detail["deliveries"][0]["channel"] == "local_queue"
    assert detail["deliveries"][0]["status"] == "stored_only"

    # 6. Patch status
    patch_resp = client.patch(
        f"/api/leads/{lead_id}/status",
        json={"status": "approved", "notes": "Ready for outreach"},
    )
    assert patch_resp.status_code == 200
    patched = patch_resp.json()
    assert patched["status"] == "approved"
    assert patched["notes"] == "Ready for outreach"

    # 7. Stats & Runs list
    stats_resp = client.get("/api/stats")
    assert stats_resp.status_code == 200
    stats = stats_resp.json()
    assert stats["total_leads"] == 1
    assert stats["approved_leads"] == 1
    assert stats["total_runs"] == 2

    runs_resp = client.get("/api/runs")
    assert runs_resp.status_code == 200
    assert len(runs_resp.json()["items"]) == 2

    # 8. CSV export
    csv_resp = client.get("/api/leads/export.csv")
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.headers["content-type"]
    rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert len(rows) == 1
    assert rows[0]["company_name"] == "OpsScale GmbH"
    assert rows[0]["status"] == "approved"
