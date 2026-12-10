"""SQLite persistence layer with WAL mode and idempotent lead deduplication."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.models import (
    DeliveryRecord,
    EnrichmentData,
    LeadDetail,
    LeadQualification,
    LeadRecord,
    RawJob,
    RunSummary,
    StatsResponse,
)


def utc_now_iso() -> str:
    """Return current UTC timestamp in ISO-8601 format."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _normalize_key_part(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().lower())


def compute_fingerprint(company_name: str, role_title: str) -> str:
    """Compute deterministic sha256 fingerprint for idempotent deduplication."""
    raw = f"{_normalize_key_part(company_name)}::{_normalize_key_part(role_title)}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class Database:
    """Thread-safe SQLite database wrapper for runs, leads, and deliveries."""

    def __init__(self, db_path: str = "data/leads.db") -> None:
        self.db_path = db_path
        self._lock = threading.RLock()
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        if self.db_path != ":memory:":
            conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def init_db(self) -> None:
        """Create schema and indexes if they do not exist."""
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id TEXT PRIMARY KEY,
                    trigger_type TEXT NOT NULL,
                    status TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    finished_at TEXT,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    fetched_count INTEGER NOT NULL DEFAULT 0,
                    prefiltered_count INTEGER NOT NULL DEFAULT 0,
                    new_candidates_count INTEGER NOT NULL DEFAULT 0,
                    qualified_count INTEGER NOT NULL DEFAULT 0,
                    hot_count INTEGER NOT NULL DEFAULT 0,
                    dispatched_count INTEGER NOT NULL DEFAULT 0,
                    total_cost_usd REAL NOT NULL DEFAULT 0.0,
                    source_stats TEXT NOT NULL DEFAULT '{}',
                    errors TEXT NOT NULL DEFAULT '[]'
                );

                CREATE TABLE IF NOT EXISTS leads (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    fingerprint TEXT NOT NULL UNIQUE,
                    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    source TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    company_name TEXT NOT NULL,
                    company_domain TEXT,
                    role_title TEXT NOT NULL,
                    location TEXT NOT NULL DEFAULT '',
                    remote INTEGER NOT NULL DEFAULT 0,
                    posted_at TEXT NOT NULL DEFAULT '',
                    raw_excerpt TEXT NOT NULL DEFAULT '',
                    pre_score INTEGER NOT NULL DEFAULT 0,
                    matched_signals TEXT NOT NULL DEFAULT '[]',
                    icp_score INTEGER NOT NULL,
                    fit_tier TEXT NOT NULL,
                    pain_category TEXT NOT NULL,
                    signal_quote TEXT NOT NULL,
                    quote_verified INTEGER NOT NULL DEFAULT 0,
                    pain_summary TEXT NOT NULL,
                    automation_angle TEXT NOT NULL,
                    target_decision_maker TEXT NOT NULL,
                    outreach_subject TEXT NOT NULL,
                    outreach_message TEXT NOT NULL,
                    enrichment TEXT NOT NULL DEFAULT '{}',
                    qualifier_mode TEXT NOT NULL DEFAULT 'heuristic',
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    status TEXT NOT NULL DEFAULT 'new',
                    notes TEXT,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    lead_id INTEGER NOT NULL REFERENCES leads(id) ON DELETE CASCADE,
                    run_id TEXT NOT NULL REFERENCES runs(id) ON DELETE CASCADE,
                    channel TEXT NOT NULL,
                    status TEXT NOT NULL,
                    response_code INTEGER,
                    error TEXT,
                    delivered_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_leads_score_created
                    ON leads(icp_score DESC, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_leads_status ON leads(status);
                CREATE INDEX IF NOT EXISTS idx_leads_source ON leads(source);
                CREATE INDEX IF NOT EXISTS idx_leads_pain ON leads(pain_category);
                CREATE INDEX IF NOT EXISTS idx_deliveries_lead_id ON deliveries(lead_id);
                """
            )
            conn.commit()

    def health_check(self) -> bool:
        """Verify database responsiveness."""
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT 1").fetchone()
                return bool(row and row[0] == 1)
        except sqlite3.Error:
            return False

    def create_run(self, run_id: str, trigger_type: str, started_at: str | None = None) -> None:
        """Insert a newly started run row."""
        ts = started_at or utc_now_iso()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO runs (id, trigger_type, status, started_at)
                VALUES (?, ?, 'running', ?)
                """,
                (run_id, trigger_type, ts),
            )
            conn.commit()

    def finalize_run(
        self,
        run_id: str,
        *,
        status: str,
        finished_at: str,
        duration_ms: int,
        fetched_count: int,
        prefiltered_count: int,
        new_candidates_count: int,
        qualified_count: int,
        hot_count: int,
        dispatched_count: int,
        total_cost_usd: float,
        source_stats: dict[str, int],
        errors: list[str],
        hot_leads: list[LeadRecord] | None = None,
    ) -> RunSummary:
        """Persist completion metrics for a run and return RunSummary."""
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE runs SET
                    status = ?,
                    finished_at = ?,
                    duration_ms = ?,
                    fetched_count = ?,
                    prefiltered_count = ?,
                    new_candidates_count = ?,
                    qualified_count = ?,
                    hot_count = ?,
                    dispatched_count = ?,
                    total_cost_usd = ?,
                    source_stats = ?,
                    errors = ?
                WHERE id = ?
                """,
                (
                    status,
                    finished_at,
                    duration_ms,
                    fetched_count,
                    prefiltered_count,
                    new_candidates_count,
                    qualified_count,
                    hot_count,
                    dispatched_count,
                    round(total_cost_usd, 6),
                    json.dumps(source_stats),
                    json.dumps(errors),
                    run_id,
                ),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return self._row_to_run_summary(row, hot_leads=hot_leads or [])

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        """List recent pipeline runs newest first."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            items.append(
                {
                    "id": row["id"],
                    "trigger_type": row["trigger_type"],
                    "status": row["status"],
                    "started_at": row["started_at"],
                    "finished_at": row["finished_at"],
                    "duration_ms": row["duration_ms"],
                    "fetched_count": row["fetched_count"],
                    "prefiltered_count": row["prefiltered_count"],
                    "new_candidates_count": row["new_candidates_count"],
                    "qualified_count": row["qualified_count"],
                    "hot_count": row["hot_count"],
                    "dispatched_count": row["dispatched_count"],
                    "total_cost_usd": round(float(row["total_cost_usd"]), 6),
                    "source_stats": json.loads(row["source_stats"] or "{}"),
                    "errors": json.loads(row["errors"] or "[]"),
                }
            )
        return items

    def existing_fingerprints(self, fingerprints: list[str]) -> set[str]:
        """Return subset of fingerprints already stored in leads."""
        if not fingerprints:
            return set()
        found: set[str] = set()
        chunk_size = 500
        with self._connect() as conn:
            for i in range(0, len(fingerprints), chunk_size):
                chunk = fingerprints[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT fingerprint FROM leads WHERE fingerprint IN ({placeholders})",
                    chunk,
                ).fetchall()
                found.update(r["fingerprint"] for r in rows)
        return found

    def insert_lead(
        self,
        *,
        fingerprint: str,
        run_id: str,
        job: RawJob,
        pre_score: int,
        matched_signals: list[str],
        enrichment: EnrichmentData,
        qualification: LeadQualification,
        quote_verified: bool,
        qualifier_mode: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        raw_excerpt: str,
    ) -> tuple[LeadRecord | None, bool]:
        """Idempotently insert a qualified lead. Returns (LeadRecord, True) or (None, False)."""
        created_at = utc_now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO leads (
                    fingerprint, run_id, source, source_url, company_name, company_domain,
                    role_title, location, remote, posted_at, raw_excerpt, pre_score,
                    matched_signals, icp_score, fit_tier, pain_category, signal_quote,
                    quote_verified, pain_summary, automation_angle, target_decision_maker,
                    outreach_subject, outreach_message, enrichment, qualifier_mode,
                    prompt_tokens, completion_tokens, cost_usd, status, notes, created_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, 'new', NULL, ?
                )
                """,
                (
                    fingerprint,
                    run_id,
                    job.source,
                    job.source_url,
                    job.company_name,
                    enrichment.domain,
                    job.title,
                    job.location,
                    1 if job.remote else 0,
                    job.posted_at,
                    raw_excerpt,
                    pre_score,
                    json.dumps(matched_signals),
                    qualification.icp_score,
                    qualification.fit_tier,
                    qualification.pain_category,
                    qualification.signal_quote,
                    1 if quote_verified else 0,
                    qualification.pain_summary,
                    qualification.automation_angle,
                    qualification.target_decision_maker,
                    qualification.outreach_subject,
                    qualification.outreach_message,
                    json.dumps(enrichment.model_dump()),
                    qualifier_mode,
                    prompt_tokens,
                    completion_tokens,
                    round(cost_usd, 6),
                    created_at,
                ),
            )
            conn.commit()
            if cur.rowcount == 0 or not cur.lastrowid:
                return None, False
            row = conn.execute("SELECT * FROM leads WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_lead_record(row), True

    def _build_lead_filters(
        self,
        *,
        min_score: int = 0,
        status: str = "all",
        source: str = "all",
        pain_category: str = "all",
        search: str = "",
    ) -> tuple[str, list[Any]]:
        clauses = ["icp_score >= ?"]
        params: list[Any] = [min_score]
        if status and status != "all":
            clauses.append("status = ?")
            params.append(status)
        if source and source != "all":
            clauses.append("source = ?")
            params.append(source)
        if pain_category and pain_category != "all":
            clauses.append("pain_category = ?")
            params.append(pain_category)
        if search and search.strip():
            term = f"%{search.strip().lower()}%"
            clauses.append(
                "(LOWER(company_name) LIKE ? OR LOWER(role_title) LIKE ? "
                "OR LOWER(pain_summary) LIKE ? OR LOWER(signal_quote) LIKE ?)"
            )
            params.extend([term, term, term, term])
        where_sql = " WHERE " + " AND ".join(clauses)
        return where_sql, params

    def list_leads(
        self,
        *,
        min_score: int = 0,
        status: str = "all",
        source: str = "all",
        pain_category: str = "all",
        search: str = "",
        limit: int = 100,
        offset: int = 0,
    ) -> tuple[list[LeadRecord], int]:
        """Return paginated filtered leads sorted by icp_score DESC, created_at DESC."""
        where_sql, params = self._build_lead_filters(
            min_score=min_score,
            status=status,
            source=source,
            pain_category=pain_category,
            search=search,
        )
        with self._connect() as conn:
            total_row = conn.execute(
                f"SELECT COUNT(*) AS cnt FROM leads{where_sql}",
                params,
            ).fetchone()
            total = int(total_row["cnt"]) if total_row else 0
            rows = conn.execute(
                f"SELECT * FROM leads{where_sql} "
                "ORDER BY icp_score DESC, created_at DESC, id DESC LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return [self._row_to_lead_record(r) for r in rows], total

    def get_lead(self, lead_id: int) -> LeadDetail | None:
        """Fetch full lead details and delivery history by ID."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
            if row is None:
                return None
            delivery_rows = conn.execute(
                "SELECT * FROM deliveries WHERE lead_id = ? ORDER BY delivered_at DESC, id DESC",
                (lead_id,),
            ).fetchall()
        base = self._row_to_lead_record(row)
        deliveries = [
            DeliveryRecord(
                id=d["id"],
                lead_id=d["lead_id"],
                run_id=d["run_id"],
                channel=d["channel"],
                status=d["status"],
                response_code=d["response_code"],
                error=d["error"],
                delivered_at=d["delivered_at"],
            )
            for d in delivery_rows
        ]
        return LeadDetail(
            **base.model_dump(),
            raw_excerpt=row["raw_excerpt"] or "",
            deliveries=deliveries,
        )

    def update_lead_status(
        self,
        lead_id: int,
        *,
        status: str,
        notes: str | None = None,
    ) -> LeadRecord | None:
        """Update triage status and optional notes for a lead."""
        with self._lock, self._connect() as conn:
            existing = conn.execute(
                "SELECT id, notes FROM leads WHERE id = ?",
                (lead_id,),
            ).fetchone()
            if existing is None:
                return None
            next_notes = existing["notes"] if notes is None else notes
            conn.execute(
                "UPDATE leads SET status = ?, notes = ? WHERE id = ?",
                (status, next_notes, lead_id),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()
        return self._row_to_lead_record(row)

    def log_delivery(
        self,
        *,
        lead_id: int,
        run_id: str,
        channel: str,
        status: str,
        response_code: int | None = None,
        error: str | None = None,
    ) -> DeliveryRecord:
        """Record an outbound delivery attempt in the audit table."""
        delivered_at = utc_now_iso()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO deliveries (
                    lead_id, run_id, channel, status, response_code, error, delivered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (lead_id, run_id, channel, status, response_code, error, delivered_at),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM deliveries WHERE id = ?", (cur.lastrowid,)).fetchone()
        return DeliveryRecord(
            id=row["id"],
            lead_id=row["lead_id"],
            run_id=row["run_id"],
            channel=row["channel"],
            status=row["status"],
            response_code=row["response_code"],
            error=row["error"],
            delivered_at=row["delivered_at"],
        )

    def get_stats(self) -> StatsResponse:
        """Aggregate dashboard metrics across leads and runs."""
        with self._connect() as conn:
            lead_agg = conn.execute(
                """
                SELECT
                    COUNT(*) AS total_leads,
                    COALESCE(SUM(CASE WHEN fit_tier = 'hot' THEN 1 ELSE 0 END), 0) AS hot_leads,
                    COALESCE(SUM(CASE WHEN fit_tier = 'warm' THEN 1 ELSE 0 END), 0) AS warm_leads,
                    COALESCE(SUM(CASE WHEN fit_tier = 'skip' THEN 1 ELSE 0 END), 0) AS skip_leads,
                    COALESCE(SUM(CASE WHEN status = 'approved' THEN 1 ELSE 0 END), 0)
                        AS approved_leads,
                    COALESCE(SUM(CASE WHEN status = 'rejected' THEN 1 ELSE 0 END), 0)
                        AS rejected_leads,
                    COALESCE(SUM(cost_usd), 0.0) AS total_lead_cost
                FROM leads
                """
            ).fetchone()
            run_agg = conn.execute("SELECT COUNT(*) AS total_runs FROM runs").fetchone()
            last_run = conn.execute(
                "SELECT started_at, status FROM runs ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            source_rows = conn.execute(
                "SELECT source, COUNT(*) AS cnt FROM leads GROUP BY source"
            ).fetchall()
            pain_rows = conn.execute(
                "SELECT pain_category, COUNT(*) AS cnt FROM leads GROUP BY pain_category"
            ).fetchall()

        total_leads = int(lead_agg["total_leads"]) if lead_agg else 0
        total_cost = round(float(lead_agg["total_lead_cost"]) if lead_agg else 0.0, 6)
        avg_cost = round(total_cost / total_leads, 6) if total_leads > 0 else 0.0

        return StatsResponse(
            total_leads=total_leads,
            hot_leads=int(lead_agg["hot_leads"]) if lead_agg else 0,
            warm_leads=int(lead_agg["warm_leads"]) if lead_agg else 0,
            skip_leads=int(lead_agg["skip_leads"]) if lead_agg else 0,
            approved_leads=int(lead_agg["approved_leads"]) if lead_agg else 0,
            rejected_leads=int(lead_agg["rejected_leads"]) if lead_agg else 0,
            total_runs=int(run_agg["total_runs"]) if run_agg else 0,
            total_cost_usd=total_cost,
            avg_cost_per_lead_usd=avg_cost,
            last_run_at=last_run["started_at"] if last_run else None,
            last_run_status=last_run["status"] if last_run else None,
            source_breakdown={r["source"]: int(r["cnt"]) for r in source_rows},
            pain_breakdown={r["pain_category"]: int(r["cnt"]) for r in pain_rows},
        )

    def export_leads_rows(
        self,
        *,
        min_score: int = 0,
        status: str = "all",
        source: str = "all",
        pain_category: str = "all",
        search: str = "",
        limit: int = 1000,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        """Return flat dictionaries suitable for CSV export."""
        leads, _ = self.list_leads(
            min_score=min_score,
            status=status,
            source=source,
            pain_category=pain_category,
            search=search,
            limit=limit,
            offset=offset,
        )
        rows: list[dict[str, Any]] = []
        for lead in leads:
            tech_stack = ", ".join(lead.enrichment.get("tech_stack", []) or [])
            rows.append(
                {
                    "id": lead.id,
                    "created_at": lead.created_at,
                    "source": lead.source,
                    "company_name": lead.company_name,
                    "company_domain": lead.company_domain or "",
                    "role_title": lead.role_title,
                    "location": lead.location,
                    "remote": lead.remote,
                    "icp_score": lead.icp_score,
                    "fit_tier": lead.fit_tier,
                    "pain_category": lead.pain_category,
                    "status": lead.status,
                    "quote_verified": lead.quote_verified,
                    "signal_quote": lead.signal_quote,
                    "pain_summary": lead.pain_summary,
                    "automation_angle": lead.automation_angle,
                    "target_decision_maker": lead.target_decision_maker,
                    "outreach_subject": lead.outreach_subject,
                    "outreach_message": lead.outreach_message,
                    "tech_stack": tech_stack,
                    "matched_signals": ", ".join(lead.matched_signals),
                    "qualifier_mode": lead.qualifier_mode,
                    "cost_usd": lead.cost_usd,
                    "source_url": lead.source_url,
                    "notes": lead.notes or "",
                }
            )
        return rows

    @staticmethod
    def _row_to_lead_record(row: sqlite3.Row) -> LeadRecord:
        return LeadRecord(
            id=row["id"],
            fingerprint=row["fingerprint"],
            run_id=row["run_id"],
            source=row["source"],
            source_url=row["source_url"],
            company_name=row["company_name"],
            company_domain=row["company_domain"],
            role_title=row["role_title"],
            location=row["location"] or "",
            remote=bool(row["remote"]),
            posted_at=row["posted_at"] or "",
            pre_score=int(row["pre_score"]),
            matched_signals=json.loads(row["matched_signals"] or "[]"),
            icp_score=int(row["icp_score"]),
            fit_tier=row["fit_tier"],
            pain_category=row["pain_category"],
            signal_quote=row["signal_quote"],
            quote_verified=bool(row["quote_verified"]),
            pain_summary=row["pain_summary"],
            automation_angle=row["automation_angle"],
            target_decision_maker=row["target_decision_maker"],
            outreach_subject=row["outreach_subject"],
            outreach_message=row["outreach_message"],
            enrichment=json.loads(row["enrichment"] or "{}"),
            qualifier_mode=row["qualifier_mode"] or "heuristic",
            prompt_tokens=int(row["prompt_tokens"]),
            completion_tokens=int(row["completion_tokens"]),
            cost_usd=round(float(row["cost_usd"]), 6),
            status=row["status"],
            notes=row["notes"],
            created_at=row["created_at"],
        )

    @staticmethod
    def _row_to_run_summary(row: sqlite3.Row, hot_leads: list[LeadRecord]) -> RunSummary:
        return RunSummary(
            id=row["id"],
            trigger_type=row["trigger_type"],
            status=row["status"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            duration_ms=int(row["duration_ms"]),
            fetched_count=int(row["fetched_count"]),
            prefiltered_count=int(row["prefiltered_count"]),
            new_candidates_count=int(row["new_candidates_count"]),
            qualified_count=int(row["qualified_count"]),
            hot_count=int(row["hot_count"]),
            dispatched_count=int(row["dispatched_count"]),
            total_cost_usd=round(float(row["total_cost_usd"]), 6),
            source_stats=json.loads(row["source_stats"] or "{}"),
            errors=json.loads(row["errors"] or "[]"),
            hot_leads=hot_leads,
        )
