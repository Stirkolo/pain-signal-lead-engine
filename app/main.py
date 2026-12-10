"""FastAPI entrypoint, APScheduler lifecycle, and REST API endpoints."""

from __future__ import annotations

import csv
import hmac
import io
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.config import Settings, get_settings
from app.db import Database
from app.models import (
    LeadDetail,
    LeadRecord,
    LeadStatusPatch,
    RunSummary,
    RunTriggerRequest,
    StatsResponse,
)
from app.pipeline import run_pipeline

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = PROJECT_ROOT / "static"


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application."""
    cfg = settings or get_settings()
    db = Database(cfg.database_path)

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI) -> AsyncIterator[None]:
        db.init_db()
        app_instance.state.db = db
        app_instance.state.settings = cfg

        scheduler: AsyncIOScheduler | None = None
        if cfg.scheduler_enabled:
            scheduler = AsyncIOScheduler(timezone="UTC")

            async def _scheduled_run() -> None:
                logger.info("Starting scheduled pain-signal lead run")
                try:
                    await run_pipeline(
                        db=db,
                        settings=cfg,
                        trigger_type="scheduled",
                    )
                except Exception:
                    logger.exception("Scheduled pipeline run failed")

            scheduler.add_job(
                _scheduled_run,
                trigger="interval",
                hours=max(1, cfg.schedule_interval_hours),
                id="pain_signal_poll",
                replace_existing=True,
            )
            scheduler.start()

        app_instance.state.scheduler = scheduler
        try:
            yield
        finally:
            if scheduler is not None and scheduler.running:
                scheduler.shutdown(wait=False)

    app = FastAPI(
        title="Pain-Signal Lead Engine",
        version="0.1.0",
        description="Autonomous B2B lead discovery, SSRF-safe enrichment, and AI qualification.",
        lifespan=lifespan,
    )
    app.state.db = db
    app.state.settings = cfg
    app.state.scheduler = None

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR), check_dir=False), name="static")

    @app.get("/", include_in_schema=False)
    async def serve_index() -> Any:
        index_path = STATIC_DIR / "index.html"
        if index_path.is_file():
            return FileResponse(str(index_path))
        return JSONResponse(
            {"service": "Pain-Signal Lead Engine", "docs": "/docs", "health": "/health"}
        )

    @app.get("/health")
    async def health(request: Request) -> dict[str, Any]:
        app_db: Database = request.app.state.db
        app_cfg: Settings = request.app.state.settings
        sched: AsyncIOScheduler | None = getattr(request.app.state, "scheduler", None)
        return {
            "status": "ok",
            "db_ok": app_db.health_check(),
            "scheduler_active": bool(sched and sched.running),
            "schedule_interval_hours": app_cfg.schedule_interval_hours,
            "openai_configured": bool(app_cfg.openai_api_key),
            "telegram_configured": bool(app_cfg.telegram_bot_token and app_cfg.telegram_chat_id),
            "webhook_configured": bool(app_cfg.crm_webhook_url),
        }

    @app.get("/api/stats", response_model=StatsResponse)
    async def get_stats(request: Request) -> StatsResponse:
        app_db: Database = request.app.state.db
        return app_db.get_stats()

    @app.get("/api/leads/export.csv")
    async def export_leads_csv(
        request: Request,
        min_score: int = Query(default=0, ge=0, le=100),
        status: str = Query(default="all"),
        source: str = Query(default="all"),
        pain_category: str = Query(default="all"),
        search: str = Query(default=""),
        limit: int = Query(default=1000, ge=1, le=5000),
        offset: int = Query(default=0, ge=0),
    ) -> StreamingResponse:
        app_db: Database = request.app.state.db
        rows = app_db.export_leads_rows(
            min_score=min_score,
            status=status,
            source=source,
            pain_category=pain_category,
            search=search,
            limit=limit,
            offset=offset,
        )
        output = io.StringIO()
        fieldnames = [
            "id",
            "created_at",
            "source",
            "company_name",
            "company_domain",
            "role_title",
            "location",
            "remote",
            "icp_score",
            "fit_tier",
            "pain_category",
            "status",
            "quote_verified",
            "signal_quote",
            "pain_summary",
            "automation_angle",
            "target_decision_maker",
            "outreach_subject",
            "outreach_message",
            "tech_stack",
            "matched_signals",
            "qualifier_mode",
            "cost_usd",
            "source_url",
            "notes",
        ]
        writer = csv.DictWriter(output, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
        output.seek(0)
        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="pain_signal_leads.csv"'},
        )

    @app.get("/api/leads")
    async def list_leads(
        request: Request,
        min_score: int = Query(default=0, ge=0, le=100),
        status: str = Query(default="all"),
        source: str = Query(default="all"),
        pain_category: str = Query(default="all"),
        search: str = Query(default=""),
        limit: int = Query(default=100, ge=1, le=500),
        offset: int = Query(default=0, ge=0),
    ) -> dict[str, Any]:
        app_db: Database = request.app.state.db
        items, total = app_db.list_leads(
            min_score=min_score,
            status=status,
            source=source,
            pain_category=pain_category,
            search=search,
            limit=limit,
            offset=offset,
        )
        return {"items": [item.model_dump() for item in items], "total": total}

    @app.get("/api/leads/{lead_id}", response_model=LeadDetail)
    async def get_lead(lead_id: int, request: Request) -> LeadDetail:
        app_db: Database = request.app.state.db
        lead = app_db.get_lead(lead_id)
        if lead is None:
            raise HTTPException(status_code=404, detail="Lead not found")
        return lead

    @app.patch("/api/leads/{lead_id}/status", response_model=LeadRecord)
    async def patch_lead_status(
        lead_id: int,
        payload: LeadStatusPatch,
        request: Request,
    ) -> LeadRecord:
        app_db: Database = request.app.state.db
        updated = app_db.update_lead_status(
            lead_id,
            status=payload.status,
            notes=payload.notes,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail="Lead not found")
        return updated

    @app.post("/api/runs/trigger", response_model=RunSummary)
    async def trigger_run(
        request: Request,
        payload: RunTriggerRequest | None = None,
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    ) -> RunSummary:
        app_db: Database = request.app.state.db
        app_cfg: Settings = request.app.state.settings
        if app_cfg.api_key and not hmac.compare_digest(x_api_key or "", app_cfg.api_key):
            raise HTTPException(status_code=401, detail="Invalid or missing X-API-Key")

        body = payload or RunTriggerRequest()
        return await run_pipeline(
            db=app_db,
            settings=app_cfg,
            sources=body.sources,
            max_candidates=body.max_candidates,
            use_llm=body.use_llm,
            min_score_alert=body.min_score_alert,
            trigger_type="manual",
        )

    @app.get("/api/runs")
    async def list_runs(
        request: Request,
        limit: int = Query(default=20, ge=1, le=200),
    ) -> dict[str, Any]:
        app_db: Database = request.app.state.db
        return {"items": app_db.list_runs(limit=limit)}

    return app


app = create_app()
