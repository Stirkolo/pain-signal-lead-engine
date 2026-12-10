# Pain-Signal Lead Engine

Autonomous B2B lead discovery, qualification, and outreach workbench built for AI-automation agencies. Instead of scraping generic company lists for blind cold outreach, it monitors live hiring posts for operational pain signals (manual data entry, spreadsheet bottlenecks, CRM hygiene, ticket triage) and turns verified buying intent into structured outreach briefs.

![Pain-Signal Lead Engine Operations Workbench](docs/dashboard-preview.png)

---

## Why Intent Signals Beat Cold Scraping

- **Timing over volume**: A company actively hiring someone to *"manually reconcile CSV exports between HubSpot and NetSuite"* has an immediate, budgeted operational bottleneck.
- **Verbatim proof before outreach**: Every qualified lead carries an exact `signal_quote` verified against the original posting (`quote_verified == true`), eliminating fabricated LLM talking points.
- **Cost discipline**: Deterministic pre-filtering drops low-intent listings before any LLM token is spent, and SQLite fingerprint deduplication ensures the same job is never enriched or qualified twice.

---

## Architecture

```
+-------------------------------------------------------------------------+
|                    n8n Orchestrator (n8n/pain_signal_lead_engine.json)  |
|  Schedule (6h) / Manual -> POST /api/runs/trigger -> Extract Hot Leads  |
|    -> IF (icp_score >= 75 && quote_verified)                            |
|         +--> Telegram Sales Channel Alert                               |
|         +--> Airtable / CRM Record Sync                                 |
|  Error Trigger -> Dead-Letter Failure Alert                             |
+-------------------------------------------------------------------------+
                                   |
                                   v
+-------------------------------------------------------------------------+
|                   FastAPI Engine & Workbench (app/)                     |
|                                                                         |
|  1. Sources (app/sources.py)                                            |
|     Arbeitnow / Remotive / RemoteOK -> strip_html -> prefilter_and_score|
|  2. Deduplication (app/db.py)                                           |
|     SQLite (WAL) compute_fingerprint() -> skip already-seen postings    |
|  3. Enrichment (app/enrichment.py)                                      |
|     extract_candidate_domain -> validate_public_url (SSRF guard)        |
|     -> fetch title, meta description, tech stack                        |
|  4. Qualification (app/qualifier.py)                                    |
|     OpenAI structured output (or deterministic fallback)                |
|     -> verify_quote() substring check -> calculate_cost_usd()           |
|  5. Delivery & Audit (app/delivery.py + app/db.py)                      |
|     dispatch_hot_lead() -> Telegram / Webhook -> deliveries table       |
+-------------------------------------------------------------------------+
                                   |
                                   v
+-------------------------------------------------------------------------+
|                 Operations Workbench UI (static/)                       |
|  Live /health status · 4 KPI cards · Filterable queue · Sticky inspector|
|  Review actions (Approve/Reject + notes) · CSV export · Runs audit log  |
+-------------------------------------------------------------------------+
```

---

## Why Hybrid Python/FastAPI + n8n

A pure n8n workflow breaks down quickly when scraping, HTML stripping, SSRF checks, token accounting, and unit tests are stuffed into inline Code nodes. Conversely, a pure Python service forces engineering changes every time a sales team wants to swap Slack for Telegram or push into a different CRM.

- **Python / FastAPI (`app/`) owns deterministic core logic**:
  - Multi-source ingestion, HTML sanitization, and deterministic pre-scoring (`app/sources.py`).
  - SQLite WAL idempotency via `compute_fingerprint()` (`app/db.py`).
  - SSRF-safe domain enrichment via `validate_public_url()` (`app/enrichment.py`).
  - Strict structured LLM qualification, verbatim quote verification (`verify_quote()`), and per-lead cost accounting (`app/qualifier.py`).
  - Automated `pytest` coverage across edge cases.
- **n8n (`n8n/pain_signal_lead_engine.json`) owns orchestration & last-mile routing**:
  - Client-facing schedule cadence, Telegram channel formatting, Airtable/CRM field mapping, and dead-letter failure alerts via `Error Trigger`—all editable visually without touching backend code.

---

## Quickstart

### Local with `uv`

```bash
uv sync
cp .env.example .env   # optional: set OPENAI_API_KEY, TELEGRAM_BOT_TOKEN, etc.
uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

Open the operations workbench at `http://localhost:8000/`.

Run tests:

```bash
uv run pytest
```

### With Docker Compose

```bash
docker compose up --build
```

The FastAPI service + APScheduler + static workbench will be available at `http://localhost:8000/`.

---

## API Endpoints

| Method | Path | Purpose |
| :--- | :--- | :--- |
| `GET` | `/health` | Service, SQLite, APScheduler interval, and integration readiness flags |
| `GET` | `/api/stats` | Aggregate KPIs, fit-tier counts, total/average LLM cost, source & pain breakdowns |
| `GET` | `/api/leads` | Filterable lead list (`min_score`, `status`, `source`, `pain_category`, `search`, `limit`, `offset`) |
| `GET` | `/api/leads/{lead_id}` | Full lead detail including `raw_excerpt` and `deliveries` audit rows |
| `PATCH` | `/api/leads/{lead_id}/status` | Update review status (`new` / `approved` / `rejected`) and optional `notes` |
| `POST` | `/api/runs/trigger` | Trigger a pipeline run (`sources`, `max_candidates`, `use_llm`, `min_score_alert`); optional `X-API-Key` |
| `GET` | `/api/runs` | Recent pipeline runs (`RunSummary` without `hot_leads`) for observability |
| `GET` | `/api/leads/export.csv` | Export filtered leads as `pain_signal_leads.csv` |

---

## Importing the n8n Workflow

1. Open your n8n instance and choose **Workflows → Import from File**.
2. Select `n8n/pain_signal_lead_engine.json`.
3. Configure environment variables (or replace expressions in the nodes):
   - `LEAD_ENGINE_URL`: e.g. `http://host.docker.internal:8000` (if n8n runs in Docker against a local engine) or your deployed URL.
   - `LEAD_ENGINE_API_KEY`: matching `API_KEY` if enabled on the FastAPI app.
   - `TELEGRAM_CHAT_ID` / `TELEGRAM_ALERT_CHAT_ID` and Telegram credentials in the two Telegram nodes.
   - `AIRTABLE_BASE_ID`, `AIRTABLE_TABLE_NAME`, and `AIRTABLE_API_KEY` in **Sync to Airtable / CRM**.
4. Test with **Manual Trigger** before activating the 6-hour **Schedule Trigger**.

---

## Cost Control & Anti-Hallucination Guardrails

1. **Deterministic Pre-Filter (`app/sources.py:prefilter_and_score`)**: Scores job descriptions locally on operational pain keywords before calling OpenAI, filtering out generic engineering or non-ops roles at $0 cost.
2. **Idempotent Fingerprinting (`app/db.py:compute_fingerprint`)**: Deduplicates postings across runs so recurring listings are never re-qualified or re-billed.
3. **Hard Candidate Cap (`max_candidates`)**: Every manual, scheduled, or API run caps the number of new candidates sent to the LLM.
4. **Verbatim Quote Verification (`app/qualifier.py:verify_quote`)**: Checks that the LLM's `signal_quote` actually appears in the normalized job text; unverified quotes are flagged in the UI (`Unverified`) and blocked from the n8n hot-lead dispatch gate (`quote_verified === true`).
5. **SSRF Protection (`app/enrichment.py:validate_public_url`)**: Resolves candidate domains and rejects loopback, link-local, and RFC1918 private IPs before fetching website metadata.
6. **Per-Lead Token Accounting (`app/qualifier.py:calculate_cost_usd`)**: Persists `prompt_tokens`, `completion_tokens`, and `cost_usd` per lead and rolls them up per run.

---

## Extending to a New Source or Vertical in 15 Minutes

1. **Add a source adapter in `app/sources.py`**:
   - Implement `async def fetch_<source_name>(client) -> list[RawJob]` normalizing the feed into `RawJob` (`source`, `source_url`, `company_name`, `role_title`, `raw_text`, etc.).
   - Register it in `fetch_sources()` and add the option to the `Source` filter dropdown in `static/index.html` + `SOURCE_LABELS` in `static/app.js`.
2. **Tune vertical pain keywords in `app/sources.py`**:
   - Update the signal keyword weights inside `prefilter_and_score(job)` (for example, logistics/freight EDI pain, dental/clinic intake pain, or accounting reconciliation).
3. **Adjust LLM taxonomy if needed (`app/models.py` & `app/qualifier.py`)**:
   - Extend `LeadQualification` / `pain_category` literals and update `PAIN_LABELS` in `static/app.js` and the `<select id="filter-pain">` options in `static/index.html`.
