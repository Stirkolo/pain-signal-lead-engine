(() => {
  "use strict";

  const PAIN_LABELS = {
    ops_manual_work: "Ops / Manual work",
    data_reporting: "Data & Reporting",
    crm_sales_ops: "CRM / Sales Ops",
    support_triage: "Support Triage",
    finance_backoffice: "Finance / Back-office",
    other: "Other",
  };

  const SOURCE_LABELS = {
    arbeitnow: "Arbeitnow",
    remotive: "Remotive",
    remoteok: "RemoteOK",
  };

  const state = {
    leads: [],
    selectedLeadId: null,
    selectedLeadDetail: null,
    runs: [],
    isRunningPipeline: false,
    searchTimer: null,
  };

  const el = {
    healthDot: document.getElementById("health-dot"),
    healthText: document.getElementById("health-text"),
    badgeLlm: document.getElementById("badge-llm"),
    badgeTelegram: document.getElementById("badge-telegram"),
    badgeWebhook: document.getElementById("badge-webhook"),
    btnExportCsv: document.getElementById("btn-export-csv"),
    btnToggleRun: document.getElementById("btn-toggle-run"),
    runPopover: document.getElementById("run-popover"),
    runForm: document.getElementById("run-form"),
    inputMaxCandidates: document.getElementById("input-max-candidates"),
    inputUseLlm: document.getElementById("input-use-llm"),
    btnCancelRun: document.getElementById("btn-cancel-run"),
    btnExecuteRun: document.getElementById("btn-execute-run"),
    runSpinner: document.getElementById("run-spinner"),
    runSubmitLabel: document.getElementById("run-submit-label"),
    bannerNotice: document.getElementById("banner-notice"),
    statHotLeads: document.getElementById("stat-hot-leads"),
    statHotSub: document.getElementById("stat-hot-sub"),
    statTotalLeads: document.getElementById("stat-total-leads"),
    statTotalSub: document.getElementById("stat-total-sub"),
    statAvgCost: document.getElementById("stat-avg-cost"),
    statTotalCost: document.getElementById("stat-total-cost"),
    statLastRun: document.getElementById("stat-last-run"),
    statLastRunStatus: document.getElementById("stat-last-run-status"),
    filterSearch: document.getElementById("filter-search"),
    filterMinScore: document.getElementById("filter-min-score"),
    filterStatus: document.getElementById("filter-status"),
    filterSource: document.getElementById("filter-source"),
    filterPain: document.getElementById("filter-pain"),
    leadsCount: document.getElementById("leads-count"),
    leadsTbody: document.getElementById("leads-tbody"),
    inspectorEmpty: document.getElementById("inspector-empty"),
    inspectorContent: document.getElementById("inspector-content"),
    inspCompany: document.getElementById("insp-company"),
    inspDomainLink: document.getElementById("insp-domain-link"),
    inspRole: document.getElementById("insp-role"),
    inspLocation: document.getElementById("insp-location"),
    inspJobLink: document.getElementById("insp-job-link"),
    inspScorePill: document.getElementById("insp-score-pill"),
    inspTierCost: document.getElementById("insp-tier-cost"),
    inspQuoteBadge: document.getElementById("insp-quote-badge"),
    inspQuote: document.getElementById("insp-quote"),
    inspExcerptDetails: document.getElementById("insp-excerpt-details"),
    inspRawExcerpt: document.getElementById("insp-raw-excerpt"),
    inspPainSummary: document.getElementById("insp-pain-summary"),
    inspAutomationAngle: document.getElementById("insp-automation-angle"),
    inspDecisionMaker: document.getElementById("insp-decision-maker"),
    inspSignalsWrap: document.getElementById("insp-signals-wrap"),
    btnCopyOutreach: document.getElementById("btn-copy-outreach"),
    inspOutreachSubject: document.getElementById("insp-outreach-subject"),
    inspOutreachMessage: document.getElementById("insp-outreach-message"),
    inspNotes: document.getElementById("insp-notes"),
    btnApprove: document.getElementById("btn-approve"),
    btnReject: document.getElementById("btn-reject"),
    inspEnrichment: document.getElementById("insp-enrichment"),
    inspTechStack: document.getElementById("insp-tech-stack"),
    inspDeliveries: document.getElementById("insp-deliveries"),
    runsTbody: document.getElementById("runs-tbody"),
    runsCount: document.getElementById("runs-count"),
  };

  function safeExternalUrl(raw) {
    if (!raw || typeof raw !== "string") return null;
    const trimmed = raw.trim();
    if (!trimmed) return null;
    const candidate = /^https?:\/\//i.test(trimmed) ? trimmed : "https://" + trimmed;
    try {
      const parsed = new URL(candidate);
      if (parsed.protocol === "http:" || parsed.protocol === "https:") {
        return parsed.href;
      }
      return null;
    } catch {
      return null;
    }
  }

  function formatUsd(val) {
    const num = Number(val || 0);
    if (!Number.isFinite(num)) return "$0.0000";
    return "$" + num.toFixed(4);
  }

  function formatTimestamp(iso) {
    if (!iso) return "Never";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return String(iso);
    return d.toLocaleString(undefined, {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function formatDuration(ms) {
    const n = Number(ms);
    if (!Number.isFinite(n) || n < 0) return "—";
    if (n < 1000) return n + " ms";
    return (n / 1000).toFixed(1) + " s";
  }

  function scoreClass(score) {
    const n = Number(score || 0);
    if (n >= 75) return "score-pill score-hot";
    if (n >= 50) return "score-pill score-warm";
    return "score-pill score-skip";
  }

  function statusClass(status) {
    const norm = String(status || "new").toLowerCase();
    return "status-pill status-" + norm.replace(/[^a-z0-9_-]/g, "");
  }

  function clearNode(node) {
    while (node.firstChild) {
      node.removeChild(node.firstChild);
    }
  }

  function makeEl(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function showBanner(message, kind) {
    el.bannerNotice.textContent = message;
    el.bannerNotice.className = "notice-banner" + (kind ? " " + kind : "");
    el.bannerNotice.hidden = false;
  }

  function hideBanner() {
    el.bannerNotice.hidden = true;
    el.bannerNotice.textContent = "";
  }

  async function apiJson(url, options) {
    const res = await fetch(url, options);
    if (!res.ok) {
      let detail = "HTTP " + res.status;
      try {
        const body = await res.json();
        if (body && body.detail) detail = String(body.detail);
      } catch {
        // ignore JSON parse failure on error body
      }
      throw new Error(detail);
    }
    return res.json();
  }

  function currentFilterParams() {
    const params = new URLSearchParams();
    params.set("min_score", el.filterMinScore.value || "0");
    params.set("status", el.filterStatus.value || "all");
    params.set("source", el.filterSource.value || "all");
    params.set("pain_category", el.filterPain.value || "all");
    const q = el.filterSearch.value.trim();
    if (q) params.set("search", q);
    params.set("limit", "100");
    return params;
  }

  async function loadHealth() {
    try {
      const h = await apiJson("/health");
      const ok = h.status === "ok" && h.db_ok;
      el.healthDot.className = "status-dot " + (ok ? "ok" : "err");
      const schedLabel = h.scheduler_active
        ? "Scheduler every " + h.schedule_interval_hours + "h"
        : "Scheduler inactive";
      el.healthText.textContent = (ok ? "Healthy · " : "Degraded · ") + schedLabel;

      el.badgeLlm.className = "cap-badge" + (h.openai_configured ? " on" : "");
      el.badgeLlm.textContent = h.openai_configured ? "LLM active" : "LLM fallback";

      el.badgeTelegram.className = "cap-badge" + (h.telegram_configured ? " on" : "");
      el.badgeTelegram.textContent = h.telegram_configured ? "Telegram on" : "Telegram off";

      el.badgeWebhook.className = "cap-badge" + (h.webhook_configured ? " on" : "");
      el.badgeWebhook.textContent = h.webhook_configured ? "Webhook on" : "Webhook off";
    } catch (err) {
      el.healthDot.className = "status-dot err";
      el.healthText.textContent = "Health check failed: " + err.message;
    }
  }

  async function loadStats() {
    try {
      const s = await apiJson("/api/stats");
      el.statHotLeads.textContent = String(s.hot_leads ?? 0);
      el.statHotSub.textContent = (s.approved_leads ?? 0) + " approved · " + (s.rejected_leads ?? 0) + " rejected";

      el.statTotalLeads.textContent = String(s.total_leads ?? 0);
      el.statTotalSub.textContent = (s.warm_leads ?? 0) + " warm · " + (s.skip_leads ?? 0) + " skipped";

      el.statAvgCost.textContent = formatUsd(s.avg_cost_per_lead_usd);
      const runTotal = s.total_runs ?? 0;
      el.statTotalCost.textContent =
        "Total " + formatUsd(s.total_cost_usd) + " across " + runTotal + (runTotal === 1 ? " run" : " runs");

      el.statLastRun.textContent = formatTimestamp(s.last_run_at);
      el.statLastRunStatus.textContent = s.last_run_status ? "Status: " + s.last_run_status : "No runs recorded";
    } catch (err) {
      showBanner("Failed to load stats: " + err.message, "err");
    }
  }

  const SIGNAL_LABELS = {
    manual_work: "Manual work",
    spreadsheets: "Spreadsheets / CSV",
    data_entry: "Data entry",
    back_office: "Back office",
    workflow_automation: "Workflow automation",
    crm_revops: "CRM / RevOps",
    support_triage: "Support triage",
    nocode_ops_tools: "No-code ops tools",
    reporting_etl: "Reporting / ETL",
    onboarding_ops: "Onboarding ops",
    ai_readiness: "AI readiness",
    ops_role_title: "Ops role",
  };

  function formatSignalLabel(sig) {
    if (SIGNAL_LABELS[sig]) return SIGNAL_LABELS[sig];
    return String(sig || "").replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase());
  }

  function cleanLocation(loc) {
    if (!loc) return "";
    const parts = String(loc)
      .split("|")
      .map((p) => p.trim())
      .filter(Boolean);
    return parts[0] || "";
  }

  function renderLeadsTable() {
    clearNode(el.leadsTbody);
    el.leadsCount.textContent = state.leads.length + (state.leads.length === 1 ? " lead" : " leads");

    if (!state.leads.length) {
      const tr = document.createElement("tr");
      const td = makeEl("td", "empty-cell", "No leads match the current filters.");
      td.colSpan = 6;
      tr.appendChild(td);
      el.leadsTbody.appendChild(tr);
      return;
    }

    state.leads.forEach((lead) => {
      const tr = document.createElement("tr");
      if (lead.id === state.selectedLeadId) {
        tr.classList.add("selected");
      }
      tr.dataset.leadId = String(lead.id);
      tr.addEventListener("click", () => selectLead(lead.id));

      const tdScore = document.createElement("td");
      tdScore.appendChild(makeEl("span", scoreClass(lead.icp_score), String(lead.icp_score ?? 0)));
      tr.appendChild(tdScore);

      const tdCompany = document.createElement("td");
      tdCompany.appendChild(makeEl("div", "company-cell-name", lead.company_name || "Unknown company"));
      tdCompany.appendChild(makeEl("div", "company-cell-role", lead.role_title || "Untitled role"));
      const locParts = [];
      const cleanedLoc = cleanLocation(lead.location);
      if (cleanedLoc) locParts.push(cleanedLoc);
      if (lead.remote) locParts.push("Remote");
      if (locParts.length) {
        tdCompany.appendChild(makeEl("div", "company-cell-loc", locParts.join(" · ")));
      }
      tr.appendChild(tdCompany);

      const tdPain = document.createElement("td");
      tdPain.appendChild(makeEl("span", "tag-pill", PAIN_LABELS[lead.pain_category] || lead.pain_category || "Other"));
      tr.appendChild(tdPain);

      const tdSource = document.createElement("td");
      tdSource.textContent = SOURCE_LABELS[lead.source] || lead.source || "—";
      tr.appendChild(tdSource);

      const tdQuote = document.createElement("td");
      const qBadge = makeEl(
        "span",
        "quote-badge " + (lead.quote_verified ? "quote-verified" : "quote-unverified"),
        lead.quote_verified ? "Verified quote" : "Unverified"
      );
      tdQuote.appendChild(qBadge);
      tr.appendChild(tdQuote);

      const tdStatus = document.createElement("td");
      tdStatus.appendChild(makeEl("span", statusClass(lead.status), lead.status || "new"));
      tr.appendChild(tdStatus);

      el.leadsTbody.appendChild(tr);
    });
  }

  async function loadLeads() {
    try {
      const params = currentFilterParams();
      const data = await apiJson("/api/leads?" + params.toString());
      state.leads = Array.isArray(data.items) ? data.items : [];
      renderLeadsTable();

      if (state.leads.length > 0) {
        const stillPresent = state.leads.some((l) => l.id === state.selectedLeadId);
        if (!stillPresent) {
          await selectLead(state.leads[0].id);
        }
      } else {
        state.selectedLeadId = null;
        state.selectedLeadDetail = null;
        el.inspectorEmpty.hidden = false;
        el.inspectorContent.hidden = true;
      }
    } catch (err) {
      showBanner("Failed to load leads: " + err.message, "err");
    }
  }

  function renderInspector(lead) {
    state.selectedLeadDetail = lead;
    el.inspectorEmpty.hidden = true;
    el.inspectorContent.hidden = false;

    el.inspCompany.textContent = lead.company_name || "Unknown company";
    const domainUrl = safeExternalUrl(
      (lead.enrichment && lead.enrichment.website_url) || lead.company_domain
    );
    if (domainUrl) {
      el.inspDomainLink.href = domainUrl;
      el.inspDomainLink.textContent = lead.company_domain || domainUrl;
      el.inspDomainLink.hidden = false;
    } else {
      el.inspDomainLink.hidden = true;
      el.inspDomainLink.removeAttribute("href");
    }

    el.inspRole.textContent = lead.role_title || "Untitled role";
    const locParts = [];
    const cleanedLoc = cleanLocation(lead.location);
    if (cleanedLoc) locParts.push(cleanedLoc);
    if (lead.remote) locParts.push("Remote");
    el.inspLocation.textContent = locParts.join(" · ");

    const jobUrl = safeExternalUrl(lead.source_url);
    if (jobUrl) {
      el.inspJobLink.href = jobUrl;
      el.inspJobLink.hidden = false;
    } else {
      el.inspJobLink.hidden = true;
      el.inspJobLink.removeAttribute("href");
    }

    el.inspScorePill.className = scoreClass(lead.icp_score);
    el.inspScorePill.textContent = String(lead.icp_score ?? 0) + " / 100";
    const tier = (lead.fit_tier || "skip").toUpperCase();
    el.inspTierCost.textContent = tier + " · " + formatUsd(lead.cost_usd);

    el.inspQuoteBadge.className =
      "quote-badge " + (lead.quote_verified ? "quote-verified" : "quote-unverified");
    el.inspQuoteBadge.textContent = lead.quote_verified ? "Verified quote" : "Unverified";
    el.inspQuote.textContent = lead.signal_quote || "No signal quote extracted.";

    if (lead.raw_excerpt) {
      el.inspRawExcerpt.textContent = lead.raw_excerpt;
      el.inspExcerptDetails.hidden = false;
      el.inspExcerptDetails.open = false;
    } else {
      el.inspExcerptDetails.hidden = true;
      el.inspRawExcerpt.textContent = "";
    }

    el.inspPainSummary.textContent = lead.pain_summary || "No pain summary available.";
    el.inspAutomationAngle.textContent = lead.automation_angle || "No automation angle generated.";
    el.inspDecisionMaker.textContent = lead.target_decision_maker || "Operations / Engineering Lead";

    clearNode(el.inspSignalsWrap);
    if (Array.isArray(lead.matched_signals) && lead.matched_signals.length) {
      lead.matched_signals.forEach((sig) => {
        el.inspSignalsWrap.appendChild(makeEl("span", "tag-pill", formatSignalLabel(sig)));
      });
    }

    el.inspOutreachSubject.textContent = lead.outreach_subject || "(No subject)";
    el.inspOutreachMessage.textContent = lead.outreach_message || "(No outreach draft)";
    el.btnCopyOutreach.textContent = "Copy outreach";

    el.inspNotes.value = lead.notes || "";
    el.btnApprove.disabled = lead.status === "approved";
    el.btnReject.disabled = lead.status === "rejected";

    // Enrichment
    clearNode(el.inspEnrichment);
    const enrich = lead.enrichment || {};
    if (enrich.page_title) {
      el.inspEnrichment.appendChild(makeEl("div", "enrichment-title", enrich.page_title));
    }
    if (enrich.meta_description) {
      el.inspEnrichment.appendChild(makeEl("div", "", enrich.meta_description));
    }
    if (!enrich.page_title && !enrich.meta_description) {
      el.inspEnrichment.appendChild(
        makeEl("div", "", enrich.error ? "Enrichment note: " + enrich.error : "No website metadata captured.")
      );
    }

    clearNode(el.inspTechStack);
    if (Array.isArray(enrich.tech_stack) && enrich.tech_stack.length) {
      enrich.tech_stack.forEach((tech) => {
        el.inspTechStack.appendChild(makeEl("span", "tag-pill", tech));
      });
    }

    // Deliveries
    clearNode(el.inspDeliveries);
    const deliveries = Array.isArray(lead.deliveries) ? lead.deliveries : [];
    if (!deliveries.length) {
      el.inspDeliveries.appendChild(makeEl("li", "delivery-item", "No external deliveries recorded for this lead."));
    } else {
      deliveries.forEach((del) => {
        const li = makeEl("li", "delivery-item");
        const left = makeEl("div", "");
        left.appendChild(makeEl("strong", "", String(del.channel || "unknown")));
        if (del.response_code) {
          left.appendChild(makeEl("span", "mono-meta", " · HTTP " + del.response_code));
        }
        if (del.error) {
          left.appendChild(makeEl("div", "error-inline", del.error));
        }
        const right = makeEl("div", "");
        right.appendChild(makeEl("span", statusClass(del.status), del.status || "unknown"));
        if (del.delivered_at) {
          right.appendChild(makeEl("span", "mono-meta", " " + formatTimestamp(del.delivered_at)));
        }
        li.appendChild(left);
        li.appendChild(right);
        el.inspDeliveries.appendChild(li);
      });
    }
  }

  async function selectLead(leadId) {
    state.selectedLeadId = leadId;
    renderLeadsTable();
    try {
      const detail = await apiJson("/api/leads/" + encodeURIComponent(leadId));
      renderInspector(detail);
    } catch (err) {
      showBanner("Failed to load lead details: " + err.message, "err");
    }
  }

  async function updateLeadStatus(nextStatus) {
    if (!state.selectedLeadId) return;
    el.btnApprove.disabled = true;
    el.btnReject.disabled = true;
    try {
      const updated = await apiJson(
        "/api/leads/" + encodeURIComponent(state.selectedLeadId) + "/status",
        {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            status: nextStatus,
            notes: el.inspNotes.value.trim() || null,
          }),
        }
      );
      const idx = state.leads.findIndex((l) => l.id === updated.id);
      if (idx !== -1) state.leads[idx] = { ...state.leads[idx], ...updated };
      renderLeadsTable();
      if (state.selectedLeadDetail) {
        renderInspector({ ...state.selectedLeadDetail, ...updated });
      }
      await loadStats();
      showBanner("Lead marked as " + nextStatus + ".", "ok");
    } catch (err) {
      showBanner("Failed to update status: " + err.message, "err");
      el.btnApprove.disabled = false;
      el.btnReject.disabled = false;
    }
  }

  async function loadRuns() {
    try {
      const data = await apiJson("/api/runs?limit=15");
      state.runs = Array.isArray(data.items) ? data.items : [];
      if (el.runsCount) {
        el.runsCount.textContent =
          state.runs.length === 1 ? "1 run" : state.runs.length + " runs (max 15)";
      }
      clearNode(el.runsTbody);

      if (!state.runs.length) {
        const tr = document.createElement("tr");
        const td = makeEl("td", "empty-cell", "No pipeline runs recorded yet.");
        td.colSpan = 7;
        tr.appendChild(td);
        el.runsTbody.appendChild(tr);
        return;
      }

      state.runs.forEach((run) => {
        const tr = document.createElement("tr");
        tr.appendChild(makeEl("td", "mono-num", "#" + run.id));
        tr.appendChild(makeEl("td", "", run.trigger_type || "—"));

        const tdStatus = document.createElement("td");
        tdStatus.appendChild(makeEl("span", statusClass(run.status), run.status || "—"));
        tr.appendChild(tdStatus);

        const funnel = [
          run.fetched_count ?? 0,
          run.prefiltered_count ?? 0,
          run.new_candidates_count ?? 0,
          run.qualified_count ?? 0,
          run.hot_count ?? 0,
        ].join(" / ");
        tr.appendChild(makeEl("td", "mono-num", funnel));
        tr.appendChild(makeEl("td", "mono-num", formatDuration(run.duration_ms)));
        tr.appendChild(makeEl("td", "mono-num", formatUsd(run.total_cost_usd)));

        const tdErr = document.createElement("td");
        const errs = Array.isArray(run.errors) ? run.errors : [];
        if (!errs.length) {
          tdErr.appendChild(makeEl("span", "mono-meta", "None"));
        } else {
          tdErr.appendChild(makeEl("span", "error-inline", errs.join("; ")));
        }
        tr.appendChild(tdErr);

        el.runsTbody.appendChild(tr);
      });
    } catch (err) {
      showBanner("Failed to load pipeline runs: " + err.message, "err");
    }
  }

  async function triggerPipelineRun(evt) {
    evt.preventDefault();
    if (state.isRunningPipeline) return;

    const maxCandidates = Math.max(1, Math.min(100, parseInt(el.inputMaxCandidates.value, 10) || 10));
    const useLlm = Boolean(el.inputUseLlm.checked);

    state.isRunningPipeline = true;
    el.btnToggleRun.disabled = true;
    el.btnExecuteRun.disabled = true;
    el.runSpinner.hidden = false;
    el.runSubmitLabel.textContent = "Running...";
    hideBanner();

    try {
      const summary = await apiJson("/api/runs/trigger", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          sources: ["arbeitnow", "remotive", "remoteok"],
          max_candidates: maxCandidates,
          use_llm: useLlm,
          min_score_alert: 75,
        }),
      });
      el.runPopover.hidden = true;
      el.btnToggleRun.setAttribute("aria-expanded", "false");
      showBanner(
        "Run #" + summary.id + " finished (" + summary.status + "): " +
        (summary.qualified_count ?? 0) + " qualified, " +
        (summary.hot_count ?? 0) + " hot, cost " + formatUsd(summary.total_cost_usd),
        summary.status === "failed" ? "err" : "ok"
      );
      await Promise.all([loadStats(), loadLeads(), loadRuns(), loadHealth()]);
    } catch (err) {
      showBanner("Pipeline run failed: " + err.message, "err");
    } finally {
      state.isRunningPipeline = false;
      el.btnToggleRun.disabled = false;
      el.btnExecuteRun.disabled = false;
      el.runSpinner.hidden = true;
      el.runSubmitLabel.textContent = "Start run";
    }
  }

  function copyOutreach() {
    if (!state.selectedLeadDetail) return;
    const subj = state.selectedLeadDetail.outreach_subject || "";
    const msg = state.selectedLeadDetail.outreach_message || "";
    const text = "Subject: " + subj + "\n\n" + msg;

    const markCopied = () => {
      el.btnCopyOutreach.textContent = "Copied";
      window.setTimeout(() => {
        el.btnCopyOutreach.textContent = "Copy outreach";
      }, 2000);
    };

    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(markCopied).catch(() => {
        fallbackCopy(text, markCopied);
      });
    } else {
      fallbackCopy(text, markCopied);
    }
  }

  function fallbackCopy(text, onDone) {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
      onDone();
    } finally {
      document.body.removeChild(ta);
    }
  }

  function bindEvents() {
    el.btnToggleRun.addEventListener("click", () => {
      const open = !el.runPopover.hidden;
      el.runPopover.hidden = open;
      el.btnToggleRun.setAttribute("aria-expanded", String(!open));
    });

    el.btnCancelRun.addEventListener("click", () => {
      el.runPopover.hidden = true;
      el.btnToggleRun.setAttribute("aria-expanded", "false");
    });

    document.addEventListener("click", (evt) => {
      if (!el.runPopover.hidden && !evt.target.closest(".run-control-wrap")) {
        el.runPopover.hidden = true;
        el.btnToggleRun.setAttribute("aria-expanded", "false");
      }
    });

    el.runForm.addEventListener("submit", triggerPipelineRun);

    el.btnExportCsv.addEventListener("click", () => {
      const params = currentFilterParams();
      params.delete("limit");
      window.location.href = "/api/leads/export.csv?" + params.toString();
    });

    [el.filterMinScore, el.filterStatus, el.filterSource, el.filterPain].forEach((sel) => {
      sel.addEventListener("change", () => loadLeads());
    });

    el.filterSearch.addEventListener("input", () => {
      window.clearTimeout(state.searchTimer);
      state.searchTimer = window.setTimeout(() => loadLeads(), 220);
    });

    el.btnCopyOutreach.addEventListener("click", copyOutreach);
    el.btnApprove.addEventListener("click", () => updateLeadStatus("approved"));
    el.btnReject.addEventListener("click", () => updateLeadStatus("rejected"));
  }

  async function init() {
    bindEvents();
    await Promise.all([loadHealth(), loadStats(), loadLeads(), loadRuns()]);
  }

  init();
})();
