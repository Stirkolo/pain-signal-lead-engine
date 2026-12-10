"""Unit tests for SSRF protection and lightweight company enrichment."""

from __future__ import annotations

import socket

import httpx
import pytest

from app.enrichment import (
    MAX_BODY_BYTES,
    enrich_company,
    extract_candidate_domain,
    validate_public_url,
)
from app.models import RawJob


@pytest.mark.parametrize(
    "blocked_url",
    [
        "http://127.0.0.1/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://10.0.0.1/internal",
        "http://192.168.1.50/",
        "http://172.16.0.1/",
        "http://localhost:8000/health",
        "file:///etc/passwd",
        "ftp://example.com/file",
    ],
)
def test_ssrf_blocks_private_loopback_metadata_and_non_http(blocked_url: str) -> None:
    ok, reason = validate_public_url(blocked_url)
    assert ok is False
    assert reason is not None


def test_ssrf_blocks_dns_resolving_to_private_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_getaddrinfo(*args, **kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 443)),
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    ok, reason = validate_public_url("https://rebind-test.example.com")
    assert ok is False
    assert "non-public" in (reason or "").lower()


def test_extract_domain_skips_job_boards() -> None:
    job = RawJob(
        source="arbeitnow",
        external_id="1",
        source_url="https://www.arbeitnow.com/view/1",
        company_name="NovaFlow",
        title="Ops Lead",
        description_text=(
            "Apply via https://boards.greenhouse.io/novaflow or "
            "learn more at https://www.novaflow.io/about and email ops@novaflow.io"
        ),
    )
    assert extract_candidate_domain(job) == "novaflow.io"


async def test_enrich_company_extracts_metadata_tech_and_caps_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_getaddrinfo(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)

    huge_html = (
        "<html><head>"
        "<title>NovaFlow — Ops Automation</title>"
        '<meta name="description" content="Workflow platform for teams.">'
        "<script src='https://js.hs-scripts.com/123.js'></script>"
        "<script src='https://js.stripe.com/v3/'></script>"
        "</head><body>" + ("x" * (MAX_BODY_BYTES + 50_000)) + "</body></html>"
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=huge_html)

    job = RawJob(
        source="remotive",
        external_id="2",
        source_url="https://remotive.com/jobs/2",
        company_name="NovaFlow",
        title="Ops Lead",
        description_text="Visit https://novaflow.io for details.",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        data = await enrich_company(job, client=client)

    assert data.reachable is True
    assert data.domain == "novaflow.io"
    assert data.page_title == "NovaFlow — Ops Automation"
    assert data.meta_description == "Workflow platform for teams."
    assert "HubSpot" in data.tech_stack
    assert "Stripe" in data.tech_stack
