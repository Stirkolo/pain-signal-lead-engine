"""SSRF-safe lightweight company website enrichment."""

from __future__ import annotations

import asyncio
import html
import ipaddress
import logging
import re
import socket
from urllib.parse import urljoin, urlparse

import httpx

from app.models import EnrichmentData, RawJob

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 150 * 1024
ENRICH_TIMEOUT_S = 6.0
MAX_REDIRECTS = 3

SKIP_DOMAINS = {
    "arbeitnow.com",
    "www.arbeitnow.com",
    "remotive.com",
    "www.remotive.com",
    "remoteok.com",
    "www.remoteok.com",
    "remoteok.io",
    "linkedin.com",
    "www.linkedin.com",
    "greenhouse.io",
    "boards.greenhouse.io",
    "job-boards.greenhouse.io",
    "lever.co",
    "jobs.lever.co",
    "ashbyhq.com",
    "jobs.ashbyhq.com",
    "workable.com",
    "apply.workable.com",
    "breezy.hr",
    "smartrecruiters.com",
    "indeed.com",
    "glassdoor.com",
    "twitter.com",
    "x.com",
    "facebook.com",
    "instagram.com",
    "youtube.com",
    "github.com",
    "google.com",
    "docs.google.com",
    "forms.gle",
    "gmail.com",
    "yahoo.com",
    "outlook.com",
    "hotmail.com",
    "protonmail.com",
    "icloud.com",
    "t.co",
    "bit.ly",
    "tinyurl.com",
    "w3.org",
    "schema.org",
}

TECH_SIGNATURES: list[tuple[str, re.Pattern[str]]] = [
    ("HubSpot", re.compile(r"hubspot|hs-scripts|hsforms", re.I)),
    ("Salesforce", re.compile(r"salesforce|force\.com|pardot", re.I)),
    ("Zendesk", re.compile(r"zendesk|zdassets", re.I)),
    ("Intercom", re.compile(r"intercom\.io|intercomcdn|widget\.intercom", re.I)),
    ("Shopify", re.compile(r"shopify|cdn\.shopify\.com", re.I)),
    ("Stripe", re.compile(r"js\.stripe\.com|stripe\.com", re.I)),
    ("Airtable", re.compile(r"airtable\.com", re.I)),
    ("Zapier", re.compile(r"zapier\.com", re.I)),
    ("Notion", re.compile(r"notion\.so|notion\.site", re.I)),
    ("Slack", re.compile(r"slack\.com", re.I)),
    ("WordPress", re.compile(r"wp-content|wp-includes|wordpress", re.I)),
    ("Webflow", re.compile(r"webflow\.com|website-files\.com", re.I)),
]

_URL_RE = re.compile(r"https?://[^\s<>\"')\]}]+", re.I)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.I | re.S)
_META_DESC_RE_1 = re.compile(
    r'<meta[^>]+name=(["\'])description\1[^>]+content=(["\'])(.*?)\2',
    re.I | re.S,
)
_META_DESC_RE_2 = re.compile(
    r'<meta[^>]+content=(["\'])(.*?)\1[^>]+name=(["\'])description\3',
    re.I | re.S,
)


def _is_skipped_host(host: str) -> bool:
    clean = host.lower().strip(".")
    if clean in SKIP_DOMAINS:
        return True
    if clean.startswith("arbeitnow.") or ".arbeitnow." in clean:
        return True
    return any(clean.endswith(f".{skip}") for skip in SKIP_DOMAINS)


_BARE_DOMAIN_RE = re.compile(
    r"\b(?:www\.)?([a-z0-9][a-z0-9-]{1,61}\.(?:com|io|ai|co|de|eu|uk|org|net|app|dev|tech))\b",
    re.I,
)


def extract_candidate_domain(job: RawJob) -> str | None:
    """Extract a likely company domain from company_url, company_name, or job description text."""
    candidates: list[str] = []
    if job.company_url:
        candidates.append(job.company_url)
    candidates.extend(_URL_RE.findall(job.description_text or ""))

    for raw_url in candidates:
        parsed = urlparse(raw_url.strip())
        host = (parsed.hostname or "").lower().strip(".")
        if not host or "." not in host or _is_skipped_host(host):
            continue
        return host[4:] if host.startswith("www.") else host

    for domain in _EMAIL_RE.findall(job.description_text or ""):
        host = domain.lower().strip(".")
        if "." in host and not _is_skipped_host(host):
            return host[4:] if host.startswith("www.") else host

    # Check if company_name itself is a domain (e.g. "Monday.com", "Deel.com")
    for source_text in (job.company_name or "", job.description_text or ""):
        for bare in _BARE_DOMAIN_RE.findall(source_text):
            host = bare.lower().strip(".")
            if "." in host and not _is_skipped_host(host):
                return host

    return None


def _is_public_ip(ip_str: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    if getattr(addr, "ipv4_mapped", None) is not None:
        addr = addr.ipv4_mapped  # type: ignore[assignment]
    if (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
        or not addr.is_global
    ):
        return False
    return True


def validate_public_url(url: str) -> tuple[bool, str | None]:
    """Validate http/https URL and block private, loopback, link-local, or metadata IPs."""
    try:
        parsed = urlparse(url.strip())
    except ValueError:
        return False, "Invalid URL"

    if parsed.scheme.lower() not in ("http", "https"):
        return False, f"Blocked URL scheme: {parsed.scheme or 'none'}"

    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "Missing hostname"
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal")):
        return False, f"Blocked internal hostname: {host}"

    # Reject raw IP literals that are non-public immediately
    try:
        ipaddress.ip_address(host)
        if not _is_public_ip(host):
            return False, f"Blocked non-public IP: {host}"
        return True, None
    except ValueError:
        pass

    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        return False, f"DNS resolution failed: {exc}"

    if not infos:
        return False, "DNS returned no addresses"

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_str = sockaddr[0]
        if not _is_public_ip(ip_str):
            return False, f"Blocked resolved non-public IP: {ip_str}"

    return True, None


def _extract_html_metadata(html_text: str) -> tuple[str, str, list[str]]:
    title = ""
    title_match = _TITLE_RE.search(html_text)
    if title_match:
        title = re.sub(r"\s+", " ", html.unescape(title_match.group(1))).strip()[:200]

    desc = ""
    desc_match_1 = _META_DESC_RE_1.search(html_text)
    if desc_match_1:
        desc = re.sub(r"\s+", " ", html.unescape(desc_match_1.group(3))).strip()[:400]
    else:
        desc_match_2 = _META_DESC_RE_2.search(html_text)
        if desc_match_2:
            desc = re.sub(r"\s+", " ", html.unescape(desc_match_2.group(2))).strip()[:400]

    tech = [name for name, rx in TECH_SIGNATURES if rx.search(html_text)]
    return title, desc, tech


async def enrich_company(
    job: RawJob,
    *,
    client: httpx.AsyncClient | None = None,
) -> EnrichmentData:
    """Safely enrich a job lead with company homepage metadata and tech stack hints."""
    domain = extract_candidate_domain(job)
    if not domain:
        return EnrichmentData(domain=None, reachable=False)

    current_url = f"https://{domain}"
    try:
        owns_client = client is None
        if owns_client:
            cm = httpx.AsyncClient(
                timeout=ENRICH_TIMEOUT_S,
                follow_redirects=False,
                headers={"User-Agent": "PainSignalLeadEngine/0.1"},
            )
            http_client = await cm.__aenter__()
        else:
            cm = None
            http_client = client

        try:
            for _ in range(MAX_REDIRECTS + 1):
                ok, reason = await asyncio.to_thread(validate_public_url, current_url)
                if not ok:
                    return EnrichmentData(
                        domain=domain,
                        website_url=current_url,
                        reachable=False,
                        error=reason,
                    )

                async with http_client.stream(
                    "GET",
                    current_url,
                    timeout=ENRICH_TIMEOUT_S,
                    follow_redirects=False,
                ) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if not location:
                            return EnrichmentData(
                                domain=domain,
                                website_url=current_url,
                                reachable=False,
                                error=f"HTTP {resp.status_code} without Location",
                            )
                        current_url = urljoin(current_url, location)
                        continue

                    if resp.status_code >= 400:
                        return EnrichmentData(
                            domain=domain,
                            website_url=current_url,
                            reachable=False,
                            error=f"HTTP {resp.status_code}",
                        )

                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        remaining = MAX_BODY_BYTES - total
                        if remaining <= 0:
                            break
                        piece = chunk[:remaining]
                        chunks.append(piece)
                        total += len(piece)
                        if total >= MAX_BODY_BYTES:
                            break

                    body_bytes = b"".join(chunks)
                    encoding = resp.encoding or "utf-8"
                    text = body_bytes.decode(encoding, errors="replace")
                    page_title, meta_description, tech_stack = _extract_html_metadata(text)
                    return EnrichmentData(
                        domain=domain,
                        website_url=current_url,
                        page_title=page_title,
                        meta_description=meta_description,
                        tech_stack=tech_stack,
                        reachable=True,
                        error=None,
                    )

            return EnrichmentData(
                domain=domain,
                website_url=current_url,
                reachable=False,
                error="Too many redirects",
            )
        finally:
            if cm is not None:
                await cm.__aexit__(None, None, None)
    except Exception as exc:
        logger.debug("Enrichment failed safely for %s: %s", domain, exc)
        return EnrichmentData(
            domain=domain,
            website_url=current_url,
            reachable=False,
            error=str(exc)[:200],
        )
