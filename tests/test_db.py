"""Unit tests for SQLite schema, idempotent deduplication, CRUD, and stats."""

from __future__ import annotations

from pathlib import Path

from app.db import Database, compute_fingerprint
from app.models import EnrichmentData, LeadQualification, RawJob


def _sample_job(company: str = "Acme Ops", title: str = "Operations Analyst") -> RawJob:
    return RawJob(
        source="remotive",
        external_id="101",
        source_url="https://remotive.com/jobs/101",
        company_name=company,
        title=title,
        description_text="Spend 15 hours weekly reconciling CSV files and HubSpot deals manually.",
        location="Remote",
        remote=True,
        posted_at="2026-12-09T10:00:00+00:00",
    )


def _sample_qual(score: int = 84) -> LeadQualification:
    return LeadQualification(
        icp_score=score,
        fit_tier="hot" if score >= 75 else "warm",
        pain_category="ops_manual_work",
        signal_quote="reconciling CSV files and HubSpot deals manually",
        pain_summary="Manual CSV and CRM reconciliation.",
        automation_angle="Automate CSV ingestion and HubSpot sync with n8n.",
        target_decision_maker="Head of Operations",
        outreach_subject="Eliminating manual CSV-to-HubSpot reconciliation",
        outreach_message=(
            "Saw your posting about reconciling CSV files and HubSpot deals manually. "
            "We automate that exact workflow with Python and n8n. "
            "Open to a 10-minute walkthrough?"
        ),
    )


def test_idempotent_dedup_and_crud(tmp_path: Path) -> None:
    db_path = tmp_path / "test_leads.db"
    db = Database(str(db_path))
    db.init_db()
    assert db.health_check() is True

    db.create_run("run_1", "manual")
    job1 = _sample_job("Acme Ops", "Operations Analyst")
    fp1 = compute_fingerprint(job1.company_name, job1.title)

    lead1, inserted1 = db.insert_lead(
        fingerprint=fp1,
        run_id="run_1",
        job=job1,
        pre_score=55,
        matched_signals=["manual_work", "spreadsheets"],
        enrichment=EnrichmentData(domain="acmeops.io", tech_stack=["HubSpot"]),
        qualification=_sample_qual(84),
        quote_verified=True,
        qualifier_mode="heuristic",
        prompt_tokens=0,
        completion_tokens=0,
        cost_usd=0.0,
        raw_excerpt=job1.description_text,
    )
    assert inserted1 is True
    assert lead1 is not None

    # Second run with whitespace/case variation still computes identical fingerprint
    db.create_run("run_2", "manual")
    job_dup = _sample_job("  acme   ops ", "operations analyst ")
    fp_dup = compute_fingerprint(job_dup.company_name, job_dup.title)
    assert fp_dup == fp1
    assert fp_dup in db.existing_fingerprints([fp_dup])

    lead2, inserted2 = db.insert_lead(
        fingerprint=fp_dup,
        run_id="run_2",
        job=job_dup,
        pre_score=55,
        matched_signals=["manual_work"],
        enrichment=EnrichmentData(),
        qualification=_sample_qual(84),
        quote_verified=True,
        qualifier_mode="heuristic",
        prompt_tokens=0,
        completion_tokens=0,
        cost_usd=0.0,
        raw_excerpt=job_dup.description_text,
    )
    assert inserted2 is False
    assert lead2 is None

    leads, total = db.list_leads()
    assert total == 1
    assert len(leads) == 1

    # Status update & delivery logging
    updated = db.update_lead_status(lead1.id, status="approved", notes="Good fit")
    assert updated is not None
    assert updated.status == "approved"
    assert updated.notes == "Good fit"

    db.log_delivery(
        lead_id=lead1.id,
        run_id="run_1",
        channel="local_queue",
        status="stored_only",
    )
    detail = db.get_lead(lead1.id)
    assert detail is not None
    assert len(detail.deliveries) == 1
    assert detail.deliveries[0].status == "stored_only"

    stats = db.get_stats()
    assert stats.total_leads == 1
    assert stats.hot_leads == 1
    assert stats.approved_leads == 1
    assert stats.total_runs == 2
    assert stats.source_breakdown == {"remotive": 1}

    csv_rows = db.export_leads_rows()
    assert len(csv_rows) == 1
    assert csv_rows[0]["company_name"] == "Acme Ops"
    assert csv_rows[0]["tech_stack"] == "HubSpot"
