"""Async job-board ingestion, HTML cleanup, and deterministic pain-signal prefiltering."""

from __future__ import annotations

import asyncio
import html
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from html.parser import HTMLParser
from typing import Any

import httpx

from app.models import RawJob

logger = logging.getLogger(__name__)

ARBEITNOW_URL = "https://www.arbeitnow.com/api/job-board-api"
REMOTIVE_URL = "https://remotive.com/api/remote-jobs?limit=60"
REMOTEOK_URL = "https://remoteok.com/api"

DEFAULT_HEADERS = {
    "User-Agent": "PainSignalLeadEngine/0.1 (+https://github.com/Stirkolo/pain-signal-lead-engine)",
    "Accept": "application/json",
}

_BLOCK_TAGS = {
    "p",
    "div",
    "br",
    "li",
    "ul",
    "ol",
    "h1",
    "h2",
    "h3",
    "h4",
    "h5",
    "h6",
    "tr",
    "section",
    "article",
}
_IGNORED_TAGS = {"script", "style", "noscript"}


class _HTMLTextExtractor(HTMLParser):
    """Lightweight HTML-to-plain-text parser."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._chunks: list[str] = []
        self._ignore_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        if lower in _IGNORED_TAGS:
            self._ignore_depth += 1
        elif self._ignore_depth == 0 and lower in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        lower = tag.lower()
        if lower in _IGNORED_TAGS and self._ignore_depth > 0:
            self._ignore_depth -= 1
        elif self._ignore_depth == 0 and lower in _BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if self._ignore_depth == 0 and data:
            self._chunks.append(data)

    def handle_entityref(self, name: str) -> None:
        if self._ignore_depth == 0:
            self._chunks.append(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        if self._ignore_depth == 0:
            self._chunks.append(html.unescape(f"&#{name};"))

    def get_text(self) -> str:
        joined = "".join(self._chunks)
        joined = html.unescape(joined)
        lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in joined.splitlines()]
        non_empty = [line for line in lines if line]
        return "\n".join(non_empty)


_HREF_RE = re.compile(r'href=["\'](https?://[^"\'\s<>]+)["\']', re.I)


def _extract_first_html_link(raw_html: str) -> str:
    """Pull the first non-job-board URL from raw HTML before tags are stripped."""
    for match in _HREF_RE.findall(raw_html or ""):
        low = match.lower()
        if any(
            skip in low
            for skip in (
                "arbeitnow.",
                "remotive.com",
                "remoteok.com",
                "linkedin.com",
                "greenhouse.io",
                "lever.co",
                "ashbyhq.com",
                "workable.com",
                "indeed.com",
                "glassdoor.com",
                "twitter.com",
                "x.com",
                "facebook.com",
                "instagram.com",
                "youtube.com",
                "github.com",
                "google.com",
            )
        ):
            continue
        return match
    return ""


def strip_html(raw_html: str) -> str:
    """Strip HTML tags and decode entities into clean readable plain text."""
    if not raw_html:
        return ""
    parser = _HTMLTextExtractor()
    parser.feed(raw_html)
    parser.close()
    return parser.get_text()


def _format_timestamp(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=UTC).replace(microsecond=0).isoformat()
        except (OSError, OverflowError, ValueError):
            return ""
    return str(value).strip()


async def _fetch_json_with_retry(
    client: httpx.AsyncClient,
    url: str,
    *,
    max_retries: int = 3,
) -> Any:
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            resp = await client.get(url, headers=DEFAULT_HEADERS)
            if resp.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPStatusError(
                    f"Transient HTTP {resp.status_code}",
                    request=resp.request,
                    response=resp,
                )
            resp.raise_for_status()
            return resp.json()
        except (httpx.RequestError, httpx.HTTPStatusError, ValueError) as exc:
            last_exc = exc
            if attempt < max_retries - 1:
                await asyncio.sleep(0.4 * (2**attempt))
    assert last_exc is not None
    raise last_exc


async def fetch_arbeitnow(client: httpx.AsyncClient) -> list[RawJob]:
    """Fetch and normalize jobs from Arbeitnow public JSON API."""
    payload = await _fetch_json_with_retry(client, ARBEITNOW_URL)
    items = payload.get("data", []) if isinstance(payload, dict) else []
    jobs: list[RawJob] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        company = str(item.get("company_name") or "").strip()
        if not title or not company:
            continue
        raw_desc = str(item.get("description") or "")
        desc = strip_html(raw_desc)
        tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]
        jobs.append(
            RawJob(
                source="arbeitnow",
                external_id=str(item.get("slug") or item.get("url") or f"{company}-{title}"),
                source_url=str(item.get("url") or ARBEITNOW_URL),
                company_name=company,
                title=title,
                description_text=desc,
                location=str(item.get("location") or "").strip(),
                remote=bool(item.get("remote")),
                tags=tags,
                posted_at=_format_timestamp(item.get("created_at")),
                company_url=_extract_first_html_link(raw_desc),
            )
        )
    return jobs


async def fetch_remotive(client: httpx.AsyncClient) -> list[RawJob]:
    """Fetch and normalize jobs from Remotive public JSON API."""
    payload = await _fetch_json_with_retry(client, REMOTIVE_URL)
    items = payload.get("jobs", []) if isinstance(payload, dict) else []
    jobs: list[RawJob] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        company = str(item.get("company_name") or "").strip()
        if not title or not company:
            continue
        raw_desc = str(item.get("description") or "")
        desc = strip_html(raw_desc)
        tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]
        category = str(item.get("category") or "").strip()
        if category and category not in tags:
            tags.append(category)
        jobs.append(
            RawJob(
                source="remotive",
                external_id=str(item.get("id") or item.get("url") or f"{company}-{title}"),
                source_url=str(item.get("url") or REMOTIVE_URL),
                company_name=company,
                title=title,
                description_text=desc,
                location=str(item.get("candidate_required_location") or "Remote").strip(),
                remote=True,
                tags=tags,
                posted_at=_format_timestamp(item.get("publication_date")),
                company_url=_extract_first_html_link(raw_desc),
            )
        )
    return jobs


async def fetch_remoteok(client: httpx.AsyncClient) -> list[RawJob]:
    """Fetch and normalize jobs from RemoteOK public JSON API."""
    payload = await _fetch_json_with_retry(client, REMOTEOK_URL)
    if not isinstance(payload, list):
        return []
    jobs: list[RawJob] = []
    for item in payload:
        if not isinstance(item, dict):
            continue
        # Item 0 is typically legal metadata without position/company
        title = str(item.get("position") or "").strip()
        company = str(item.get("company") or "").strip()
        if not title or not company:
            continue
        raw_desc = str(item.get("description") or "")
        desc = strip_html(raw_desc)
        tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]
        raw_url = str(item.get("url") or "").strip()
        if raw_url and raw_url.startswith("/"):
            raw_url = f"https://remoteok.com{raw_url}"
        company_url = str(item.get("company_url") or "").strip() or _extract_first_html_link(
            raw_desc
        )
        jobs.append(
            RawJob(
                source="remoteok",
                external_id=str(item.get("id") or raw_url or f"{company}-{title}"),
                source_url=raw_url or REMOTEOK_URL,
                company_name=company,
                title=title,
                description_text=desc,
                location=str(item.get("location") or "Remote").strip(),
                remote=True,
                tags=tags,
                posted_at=_format_timestamp(item.get("date")),
                company_url=company_url,
            )
        )
    return jobs


SOURCE_FETCHERS: dict[str, Callable[[httpx.AsyncClient], Awaitable[list[RawJob]]]] = {
    "arbeitnow": fetch_arbeitnow,
    "remotive": fetch_remotive,
    "remoteok": fetch_remoteok,
}


async def fetch_sources(
    sources: list[str],
    *,
    timeout_s: float = 15.0,
    client: httpx.AsyncClient | None = None,
) -> tuple[list[RawJob], dict[str, int], list[str]]:
    """Fetch selected sources in parallel with per-source error isolation."""
    selected = [s.strip().lower() for s in sources if s.strip()]
    source_stats: dict[str, int] = {}
    errors: list[str] = []
    valid_sources: list[str] = []

    for src in selected:
        if src not in SOURCE_FETCHERS:
            errors.append(f"Unknown source: {src}")
            source_stats[src] = 0
        elif src not in valid_sources:
            valid_sources.append(src)

    if not valid_sources:
        return [], source_stats, errors

    async def _run_one(http_client: httpx.AsyncClient, name: str) -> list[RawJob]:
        return await SOURCE_FETCHERS[name](http_client)

    owns_client = client is None
    if owns_client:
        client_cm = httpx.AsyncClient(timeout=timeout_s, follow_redirects=True)
        http_client = await client_cm.__aenter__()
    else:
        client_cm = None
        http_client = client

    try:
        results = await asyncio.gather(
            *(_run_one(http_client, name) for name in valid_sources),
            return_exceptions=True,
        )
    finally:
        if client_cm is not None:
            await client_cm.__aexit__(None, None, None)

    all_jobs: list[RawJob] = []
    for name, res in zip(valid_sources, results, strict=True):
        if isinstance(res, Exception):
            logger.warning("Source fetch failed for %s: %s", name, res)
            source_stats[name] = 0
            errors.append(f"{name}: {res}")
        else:
            source_stats[name] = len(res)
            all_jobs.extend(res)

    return all_jobs, source_stats, errors


_EXCLUDED_TITLE_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\bembedded\b",
        r"\bfirmware\b",
        r"\bpcb\b",
        r"\bas[ic]{2}\b",
        r"\bfpga\b",
        r"\bverilog\b",
        r"\bvhdl\b",
        r"\bmechanical engineer\b",
        r"\belectrical engineer\b",
        r"\bcivil engineer\b",
        r"\bstructural engineer\b",
        r"\bcnc\b",
        r"\bhardware\b",
        r"\bregistered nurse\b",
        r"\btruck driver\b",
        r"\bwarehouse\b",
        r"\belectrician\b",
        r"\bplumber\b",
    )
]

_SIGNAL_RULES: list[tuple[str, re.Pattern[str], int]] = [
    ("manual_work", re.compile(r"\b(manual|manually|repetitive|tedious)\b", re.I), 16),
    (
        "spreadsheets",
        re.compile(r"\b(spreadsheet|spreadsheets|excel|csv|google sheets)\b", re.I),
        14,
    ),
    ("data_entry", re.compile(r"\b(data entry|copy[- ]paste|reconcil(?:e|iation))\b", re.I), 16),
    (
        "back_office",
        re.compile(r"\b(back[- ]office|invoicing|accounts payable|billing ops)\b", re.I),
        14,
    ),
    (
        "workflow_automation",
        re.compile(r"\b(workflow|automate|automation|streamline|bottleneck|sop)\b", re.I),
        12,
    ),
    (
        "crm_revops",
        re.compile(
            r"\b(hubspot|salesforce|pipedrive|crm|revops|sales operations|lead routing)\b",
            re.I,
        ),
        15,
    ),
    (
        "support_triage",
        re.compile(
            r"\b(zendesk|intercom|freshdesk|triage|ticketing|ticket queue|escalation)\b",
            re.I,
        ),
        15,
    ),
    (
        "nocode_ops_tools",
        re.compile(r"\b(airtable|zapier|make\.com|n8n|notion|integromat)\b", re.I),
        14,
    ),
    (
        "reporting_etl",
        re.compile(r"\b(reporting|dashboards?|etl|data pipeline|data sync|kpi)\b", re.I),
        10,
    ),
    (
        "onboarding_ops",
        re.compile(r"\b(onboarding|intake|compliance|kyc|order processing|fulfillment)\b", re.I),
        10,
    ),
    (
        "ai_readiness",
        re.compile(r"\b(llm|ai agent|ai workflows?|openai|gpt|process improvement)\b", re.I),
        10,
    ),
]

_TITLE_BOOST_RE = re.compile(
    r"\b(operations|revops|sales ops|support|finance|accountant|accounting|back[- ]office|"
    r"automation|coordinator|analyst|business operations|customer success|admin|marketing|"
    r"prozessmanager)\b",
    re.I,
)

_PURE_DEV_TITLE_RE = re.compile(
    r"\b(software engineer|backend engineer|frontend engineer|full[- ]?stack engineer|"
    r"devops engineer|platform engineer|site reliability|sre|staff engineer|principal engineer|"
    r"mobile engineer|ios engineer|android engineer|kernel)\b",
    re.I,
)


def prefilter_and_score(job: RawJob) -> tuple[int, list[str]]:
    """Score automation-pain signals deterministically; return (0, []) for unrelated roles."""
    title = job.title or ""
    body = job.description_text or ""
    tags_text = " ".join(job.tags or [])
    combined = f"{title}\n{tags_text}\n{body}"

    # Filter out pure hardware / physical trade postings unless explicitly ops-automation
    if any(rx.search(title) for rx in _EXCLUDED_TITLE_PATTERNS):
        if not re.search(r"\b(crm|hubspot|salesforce|zendesk|zapier|n8n|revops)\b", combined, re.I):
            return 0, []

    score = 0
    matched: list[str] = []
    for name, pattern, weight in _SIGNAL_RULES:
        if pattern.search(combined):
            matched.append(name)
            score += weight

    if not matched:
        return 0, []

    if _TITLE_BOOST_RE.search(title):
        score += 12
        matched.append("ops_role_title")
    elif _PURE_DEV_TITLE_RE.search(title):
        score = max(0, score - 25)

    # Small bonus for high signal density (multiple distinct bottlenecks)
    if len(matched) >= 4:
        score += 8

    return min(100, score), matched
