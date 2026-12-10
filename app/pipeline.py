"""End-to-end autonomous pipeline orchestration."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from typing import Any

import httpx
from openai import AsyncOpenAI

from app.config import Settings
from app.db import Database, compute_fingerprint, utc_now_iso
from app.delivery import dispatch_hot_lead
from app.enrichment import enrich_company
from app.models import EnrichmentData, LeadRecord, RawJob, RunSummary
from app.qualifier import qualify_lead
from app.sources import fetch_sources, prefilter_and_score

logger = logging.getLogger(__name__)

PREFILTER_MIN_SCORE = 15


async def run_pipeline(
    *,
    db: Database,
    settings: Settings,
    sources: list[str] | None = None,
    max_candidates: int | None = None,
    use_llm: bool = True,
    min_score_alert: int | None = None,
    trigger_type: str = "manual",
    http_client: httpx.AsyncClient | None = None,
    openai_client: AsyncOpenAI | None = None,
) -> RunSummary:
    """Execute one full ingestion -> prefilter -> dedupe -> enrich -> qualify -> dispatch run."""
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    started_at = utc_now_iso()
    t0 = time.monotonic()
    db.create_run(run_id, trigger_type, started_at)

    selected_sources = sources or ["arbeitnow", "remotive", "remoteok"]
    cap = max_candidates if max_candidates is not None else settings.default_max_candidates
    alert_threshold = (
        min_score_alert if min_score_alert is not None else settings.default_min_score
    )

    errors: list[str] = []
    source_stats: dict[str, int] = {}
    fetched_jobs: list[RawJob] = []

    try:
        fetched_jobs, source_stats, fetch_errors = await fetch_sources(
            selected_sources,
            timeout_s=settings.http_timeout_s,
            client=http_client,
        )
        errors.extend(fetch_errors)
    except Exception as exc:
        logger.exception("Unexpected error during source fetching")
        errors.append(f"fetch_sources: {exc}")

    # Deterministic pre-filter & scoring
    scored_candidates: list[tuple[RawJob, int, list[str], str]] = []
    seen_batch_fps: set[str] = set()
    for job in fetched_jobs:
        pre_score, signals = prefilter_and_score(job)
        if pre_score < PREFILTER_MIN_SCORE or not signals:
            continue
        fp = compute_fingerprint(job.company_name, job.title)
        if fp in seen_batch_fps:
            continue
        seen_batch_fps.add(fp)
        scored_candidates.append((job, pre_score, signals, fp))

    prefiltered_count = len(scored_candidates)
    scored_candidates.sort(key=lambda item: item[1], reverse=True)

    # Deduplicate against SQLite and diversify companies (max 1 posting/company/run)
    existing_fps = db.existing_fingerprints([item[3] for item in scored_candidates])
    new_candidates = [item for item in scored_candidates if item[3] not in existing_fps]
    selected_candidates: list[tuple[RawJob, int, list[str], str]] = []
    seen_companies: set[str] = set()
    for item in new_candidates:
        comp_key = item[0].company_name.strip().lower()
        if comp_key in seen_companies:
            continue
        seen_companies.add(comp_key)
        selected_candidates.append(item)
        if len(selected_candidates) >= cap:
            break
    new_candidates_count = len(selected_candidates)

    # Enrich in parallel (semaphore=5)
    enrich_sem = asyncio.Semaphore(5)

    async def _enrich_one(job: RawJob) -> EnrichmentData:
        async with enrich_sem:
            return await enrich_company(job, client=http_client)

    enrichments = await asyncio.gather(
        *(_enrich_one(item[0]) for item in selected_candidates),
        return_exceptions=False,
    )

    # Qualify in parallel (semaphore=4)
    qual_sem = asyncio.Semaphore(4)

    async def _qualify_one(
        item: tuple[RawJob, int, list[str], str],
        enrichment: EnrichmentData,
    ) -> tuple[
        tuple[RawJob, int, list[str], str],
        EnrichmentData,
        tuple[Any, bool, str, int, int, float],
    ]:
        job, pre_score, signals, _fp = item
        async with qual_sem:
            res = await qualify_lead(
                job,
                pre_score=pre_score,
                matched_signals=signals,
                enrichment=enrichment,
                use_llm=use_llm,
                openai_api_key=settings.openai_api_key,
                openai_model=settings.openai_model,
                client=openai_client,
            )
            return item, enrichment, res

    qualified_results = await asyncio.gather(
        *(
            _qualify_one(item, enr)
            for item, enr in zip(selected_candidates, enrichments, strict=True)
        ),
        return_exceptions=True,
    )

    persisted_leads: list[LeadRecord] = []
    hot_leads: list[LeadRecord] = []
    total_cost_usd = 0.0
    dispatched_count = 0

    for entry in qualified_results:
        if isinstance(entry, Exception):
            errors.append(f"qualify: {entry}")
            continue
        (job, pre_score, signals, fp), enrichment, qual_tuple = entry
        qual, quote_verified, mode, prompt_tok, comp_tok, cost_usd = qual_tuple
        total_cost_usd += cost_usd
        raw_excerpt = (job.description_text or "")[:1200]

        lead, inserted = db.insert_lead(
            fingerprint=fp,
            run_id=run_id,
            job=job,
            pre_score=pre_score,
            matched_signals=signals,
            enrichment=enrichment,
            qualification=qual,
            quote_verified=quote_verified,
            qualifier_mode=mode,
            prompt_tokens=prompt_tok,
            completion_tokens=comp_tok,
            cost_usd=cost_usd,
            raw_excerpt=raw_excerpt,
        )
        if not inserted or lead is None:
            continue
        persisted_leads.append(lead)
        if lead.icp_score >= alert_threshold:
            hot_leads.append(lead)
            try:
                sent = await dispatch_hot_lead(
                    lead,
                    run_id=run_id,
                    db=db,
                    settings=settings,
                    client=http_client,
                )
                if sent:
                    dispatched_count += 1
            except Exception as exc:
                errors.append(f"delivery({lead.id}): {exc}")

    hot_leads.sort(key=lambda lead: lead.icp_score, reverse=True)
    finished_at = utc_now_iso()
    duration_ms = int((time.monotonic() - t0) * 1000)

    if errors and not persisted_leads and not fetched_jobs:
        status = "failed"
    elif errors:
        status = "completed_with_errors"
    else:
        status = "completed"

    return db.finalize_run(
        run_id,
        status=status,
        finished_at=finished_at,
        duration_ms=duration_ms,
        fetched_count=len(fetched_jobs),
        prefiltered_count=prefiltered_count,
        new_candidates_count=new_candidates_count,
        qualified_count=len(persisted_leads),
        hot_count=len(hot_leads),
        dispatched_count=dispatched_count,
        total_cost_usd=total_cost_usd,
        source_stats=source_stats,
        errors=errors,
        hot_leads=hot_leads,
    )
