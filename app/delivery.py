"""Autonomous hot-lead delivery dispatcher (Telegram, CRM webhook, local audit queue)."""

from __future__ import annotations

import asyncio
import html
import logging
from typing import Any

import httpx

from app.config import Settings
from app.db import Database
from app.models import LeadRecord

logger = logging.getLogger(__name__)


def _format_telegram_html(lead: LeadRecord) -> str:
    quote_safe = html.escape(lead.signal_quote[:240])
    return (
        f"<b>Hot Pain-Signal Lead ({lead.icp_score}/100)</b>\n"
        f"<b>Company:</b> {html.escape(lead.company_name)} ({html.escape(lead.source)})\n"
        f"<b>Role:</b> {html.escape(lead.role_title)}\n"
        f"<b>Pain:</b> {html.escape(lead.pain_category)}\n"
        f"<b>Quote:</b> <i>\"{quote_safe}\"</i>\n"
        f"<b>Angle:</b> {html.escape(lead.automation_angle[:240])}\n"
        f"<b>Link:</b> {html.escape(lead.source_url)}"
    )


async def _post_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    json_payload: dict[str, Any],
    headers: dict[str, str] | None = None,
    max_retries: int = 3,
) -> tuple[bool, int | None, str | None]:
    last_code: int | None = None
    last_err: str | None = None
    for attempt in range(max_retries):
        try:
            resp = await client.post(url, json=json_payload, headers=headers)
            last_code = resp.status_code
            if resp.status_code < 300:
                return True, resp.status_code, None
            last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
            if resp.status_code not in (429, 500, 502, 503, 504):
                return False, resp.status_code, last_err
        except httpx.RequestError as exc:
            last_err = str(exc)[:200]
        if attempt < max_retries - 1:
            await asyncio.sleep(0.4 * (2**attempt))
    return False, last_code, last_err


async def dispatch_hot_lead(
    lead: LeadRecord,
    *,
    run_id: str,
    db: Database,
    settings: Settings,
    client: httpx.AsyncClient | None = None,
) -> bool:
    """Dispatch a single hot lead to configured channels and record audit rows.

    Returns True if at least one external channel delivery succeeded.
    """
    has_telegram = bool(settings.telegram_bot_token and settings.telegram_chat_id)
    has_webhook = bool(settings.crm_webhook_url)

    if not has_telegram and not has_webhook:
        db.log_delivery(
            lead_id=lead.id,
            run_id=run_id,
            channel="local_queue",
            status="stored_only",
            response_code=None,
            error=None,
        )
        return False

    owns_client = client is None
    if owns_client:
        cm = httpx.AsyncClient(timeout=settings.http_timeout_s)
        http_client = await cm.__aenter__()
    else:
        cm = None
        http_client = client

    dispatched_external = False
    try:
        if has_telegram:
            tg_url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
            ok, code, err = await _post_with_retry(
                http_client,
                tg_url,
                json_payload={
                    "chat_id": settings.telegram_chat_id,
                    "text": _format_telegram_html(lead),
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            db.log_delivery(
                lead_id=lead.id,
                run_id=run_id,
                channel="telegram",
                status="sent" if ok else "failed",
                response_code=code,
                error=err,
            )
            if ok:
                dispatched_external = True

        if has_webhook:
            headers = {"X-Lead-Engine-Event": "lead.qualified"}
            if settings.api_key:
                headers["X-API-Key"] = settings.api_key
            ok, code, err = await _post_with_retry(
                http_client,
                settings.crm_webhook_url,
                json_payload={
                    "event": "lead.qualified",
                    "run_id": run_id,
                    "lead": lead.model_dump(),
                },
                headers=headers,
            )
            db.log_delivery(
                lead_id=lead.id,
                run_id=run_id,
                channel="webhook",
                status="sent" if ok else "failed",
                response_code=code,
                error=err,
            )
            if ok:
                dispatched_external = True
    finally:
        if cm is not None:
            await cm.__aexit__(None, None, None)

    return dispatched_external
