/* Receipts UI. Vanilla JS: no build step, no CDN, works offline.
 * Security: PR titles, test names, error messages and log lines are untrusted (they come
 * from the PR). They are only ever inserted with textContent via h(). The single
 * innerHTML use is the AI explanation, rendered server-side by markdown-it with raw
 * HTML disabled. */
"use strict";

// ------------------------------------------------------------------ helpers
// DOM append/replaceChildren turn null into the text "null"; we pass optional
// children (cond ? node : null) everywhere, so drop empties once, centrally.
for (const name of ["append", "replaceChildren"]) {
  const orig = Element.prototype[name];
  Element.prototype[name] = function (...kids) {
    return orig.apply(this, kids.flat().filter(k => k !== null && k !== undefined && k !== false));
  };
}
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];

function h(tag, attrs = {}, ...children) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "dataset") Object.assign(el.dataset, v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of children.flat()) {
    if (c === null || c === undefined || c === false) continue;
    el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return el;
}

class ApiError extends Error {
  constructor(message, status, hint) { super(message); this.status = status; this.hint = hint; }
}

async function api(path, { method = "GET", body, raw = false } = {}) {
  const opts = { method, headers: { "X-Receipts": "1" } };
  if (body !== undefined) { opts.headers["Content-Type"] = "application/json"; opts.body = JSON.stringify(body); }
  let res;
  try { res = await fetch(path, opts); }
  catch (e) { throw new ApiError("Cannot reach the Receipts server. Is it still running?", 0, ""); }
  if (raw && res.ok) return res;
  const text = await res.text();
  let data = null;
  try { data = text ? JSON.parse(text) : null; } catch { data = { detail: text }; }
  if (!res.ok) {
    let detail = data && data.detail;
    if (Array.isArray(detail)) detail = detail.map(d => `${(d.loc || []).slice(-1)[0]}: ${d.msg}`).join("; ");
    throw new ApiError(detail || `Request failed (${res.status})`, res.status, data && data.hint);
  }
  return data;
}

function toast(message, level = "info", hint = "") {
  const box = $("#toasts");
  const el = h("div", { class: `toast ${level}` }, h("div", {}, message), hint ? h("div", { class: "hint" }, hint) : null);
  box.append(el);
  setTimeout(() => el.remove(), level === "error" ? 9000 : 5000);
}
const fail = (e) => toast(e.message || String(e), "error", e.hint || "");

function confirmDialog(title, text, okLabel = "Confirm") {
  const dlg = $("#confirm-dialog");
  $("#confirm-title").textContent = title;
  $("#confirm-text").textContent = text;
  $("#confirm-ok").textContent = okLabel;
  return new Promise((resolve) => {
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok"), { once: true });
    dlg.showModal();
  });
}

async function busy(button, fn) {
  if (!button) return fn();
  const original = [...button.childNodes];
  button.disabled = true;
  button.replaceChildren(h("span", { class: "spin", "aria-hidden": "true" }), " Working…");
  try { return await fn(); }
  finally { button.disabled = false; button.replaceChildren(...original); }
}

const VERDICT_LABEL = {
  verified: "Verified", verified_with_warnings: "Verified (with warnings)", unproven: "Unproven",
  contradicted: "Contradicted", inconclusive: "Inconclusive", not_applicable: "Not applicable",
};
const WHAT_NEXT = {
  verified: "The PR's tests demonstrate the change. Review the code as usual.",
  verified_with_warnings: "The fix is demonstrated, but read the warnings below.",
  unproven: "Ask the author for a test that fails without this change and passes with it.",
  contradicted: "Something observable is wrong. See the failing evidence below.",
  inconclusive: "Receipts could not run everything it needed. This says nothing about the PR; fix the environment and re-run.",
  not_applicable: "No Python code to verify.",
};

function pill(verdict, status) {
  if (verdict) return h("span", { class: `verdict-pill v-${verdict}` }, VERDICT_LABEL[verdict] || verdict);
  const s = status || "queued";
  const label = { queued: "Queued", running: "Running…", failed: "Failed", cancelled: "Cancelled", done: "Done" }[s] || s;
  return h("span", { class: `verdict-pill v-${s}` }, label);
}

function ago(ts) {
  if (!ts) return "";
  const t = typeof ts === "number" ? ts * 1000 : Date.parse(ts);
  const s = Math.max(0, (Date.now() - t) / 1000);
  if (s < 60) return "just now";
  if (s < 3600) return `${Math.floor(s / 60)} min ago`;
  if (s < 86400) return `${Math.floor(s / 3600)} h ago`;
  return `${Math.floor(s / 86400)} d ago`;
}

function empty(title, text, ...actions) {
  return h("div", { class: "empty" }, h("strong", {}, title), h("div", {}, text),
    actions.length ? h("div", { class: "row center" }, ...actions) : null);
}

function detailNodes(detail) {
  if (!detail) return [];
  if (detail.startsWith("{")) {
    try {
      const d = JSON.parse(detail);
      return [d.text ? h("code", { class: "detail" }, d.text) : null,
        d.fix ? h("div", { class: "muted" }, `Fix: ${d.fix}`) : null,
        d.confidence ? h("span", { class: "badge" }, `${d.layer || ""} · confidence ${d.confidence}`) : null];
    } catch { /* fall through */ }
  }
  return [h("code", { class: "detail" }, detail)];
}

const REVIEW_LABEL = { open: "Open", confirmed: "Confirmed threat", dismissed: "False alarm", accepted_risk: "Accepted risk", fixed: "Fixed" };
const RISK_CLS = { critical: "v-contradicted", high: "v-contradicted", medium: "v-verified_with_warnings", low: "v-unproven", none: "v-verified" };

// file:line that opens the exact line on GitHub (pinned to the analysed commit). Links are
// built by the server; we still only accept github.com URLs before using one as an href.
function codeLink(path, line, link, text) {
  const label = h("code", {}, text || `${path}${line ? ":" + line : ""}`);
  return link && link.startsWith("https://github.com/")
    ? h("a", { href: link, target: "_blank", rel: "noopener noreferrer", title: "Open this line on GitHub" }, label, " ↗")
    : label;
}

// Numbered code around a finding; the flagged line is highlighted. Text only (textContent).
function codeBlock(snippet) {
  return h("pre", { class: "code-window" }, ...snippet.map(s =>
    h("span", { class: s.hit ? "ln hit" : "ln" }, h("span", { class: "n" }, String(s.n)), s.code || " ")));
}

const CHECK_SHORT = { C1: "Fix is proven", C2: "No regressions", C3: "Tests not weakened", C4: "Imports exist",
  C6: "Vulns & secrets", C7: "Supply chain", C8: "Code analysis", C9: "Runtime behaviour" };
const STATUS_WORD = { pass: "Pass", warn: "Warning", fail: "Fail", unproven: "Unproven", error: "Error", skipped: "Skipped" };

// "C:\Users\me\AppData\Local\Temp\x\calc" -> "…\x\calc"
function shortPath(p) {
  const parts = String(p || "").split(/[\\/]/).filter(Boolean);
  return parts.length > 2 ? `…/${parts.slice(-2).join("/")}` : String(p || "");
}

// Scanner messages end in tool jargon; keep the human sentence.
function plainMessage(m) {
  return String(m || "").replace(/\s*\([a-z0-9_]+, Bandit \w+ severity\)\s*$/i, "").replace(/\s*\(CWE-\d+\)/, "");
}

function reviewCard(r, onChange, { compact = false } = {}) {
  const note = h("input", { type: "text", placeholder: "Note (optional)", value: r.note || "", "aria-label": "Moderator note" });
  const act = (status) => h("button", { class: `seg ${r.status === status ? "on" : ""} ${status === "confirmed" ? "danger" : ""}`,
    "aria-pressed": String(r.status === status), onclick: async (ev) => busy(ev.currentTarget, async () => {
    try { const x = await api(`/api/security/reviews/${r.id}`, { method: "POST", body: { status, note: note.value } }); toast(`Marked ${REVIEW_LABEL[status]}.`, "ok"); onChange && onChange(x); } catch (e) { fail(e); }
  }) }, REVIEW_LABEL[status]);
  const jury = { real: ["Likely real", "bad"], false_positive: ["Likely false alarm", "ok"], split: ["Jurors split", "warn"] }[r.jury];
  const statusCls = r.status === "open" ? "v-queued" : r.status === "confirmed" ? "v-contradicted" : "v-verified";
  return h("div", { class: `review sev-${r.severity}` },
    h("div", { class: "review-head" },
      h("div", { class: "review-title" },
        h("span", { class: `sev ${r.severity}` }, r.severity === "error" ? "Blocking" : "Review"),
        h("strong", {}, r.category || r.code),
        h("span", { class: "muted small" }, `risk ${Math.round(r.points)}`)),
      h("span", { class: `verdict-pill ${statusCls}` }, REVIEW_LABEL[r.status])),
    h("div", { class: "review-msg" }, plainMessage(r.message)),
    h("div", { class: "review-where" },
      r.path ? codeLink(r.path, r.line, r.link) : null,
      !compact && r.title ? h("a", { class: "muted small", href: `/a/${r.analysis_id}#security` },
        `in ${r.pr_number ? `${r.repo} #${r.pr_number}` : r.title}`) : null,
      h("span", { class: "badge" }, r.code),
      jury ? h("span", { class: `pill-${jury[1]}` }, `AI jury: ${jury[0]}`) : null),
    !compact && r.snippet ? h("details", { class: "review-code", open: r.severity === "error" }, h("summary", {}, "Show code"),
      h("pre", { class: "code-window plain" }, r.snippet)) : null,
    (r.incidents || []).length ? h("div", { class: "review-incident" }, "Resembles ",
      ...r.incidents.map((i, k) => h("span", {}, k ? ", " : "", h("a", { href: i.url, target: "_blank", rel: "noopener" }, i.title)))) : null,
    r.fix ? h("div", { class: "fix" }, h("strong", {}, "How to fix: "), r.fix) : null,
    r.moderator ? h("div", { class: "muted small" }, `Decided by ${r.moderator}${r.note ? ": " + r.note : ""}`) : null,
    h("div", { class: "review-actions" }, h("div", { class: "segs", role: "group", "aria-label": "Decision" },
      act("confirmed"), act("dismissed"), act("accepted_risk"), act("fixed"), r.status !== "open" ? act("open") : null), note));
}

function analysisItem(a) {
  const meta = [
    a.source === "github" ? (a.pr_number ? `${a.repo} #${a.pr_number}` : a.repo) : "local",
    a.author ? `@${a.author}` : null, a.mode ? `${a.mode} mode` : null, ago(a.created_at),
  ].filter(Boolean);
  return h("div", { class: `item vbar-${a.verdict || a.status}` },
    h("a", { class: "t", href: `/a/${a.id}` }, a.title || a.repo),
    h("div", { class: "acts" }, pill(a.verdict, a.status), h("a", { class: "btn small", href: `/a/${a.id}` }, "Open")),
    h("div", { class: "m" }, ...meta.map(m => h("span", {}, m))));
}

// ------------------------------------------------------------------ status bar
let STATUS = null;
async function loadStatus() {
  try { STATUS = await api("/api/status"); } catch (e) { $("#status-chips").replaceChildren(h("span", { class: "chip" }, h("span", { class: "d bad" }), "Server unreachable")); return null; }
  const s = STATUS, chips = [];
  if (s.public) {
    const u = s.public.user, q = s.public.quota;
    document.body.classList.add("hosted");
    if (!s.public.admin) $$('.sidebar nav a[href="/activity"], .sidebar nav a[href="/research"]').forEach(a => { a.hidden = true; });
    if (u) {
      const aiText = { platform: `AI: Receipts models (${q.ai_used}/${q.ai_limit} today)`, own: "AI: my own key", off: "AI: off" }[u.ai_mode || "platform"];
      chips.push(h("a", { class: "chip", href: "/settings#account" },
        u.avatar ? h("img", { src: u.avatar, alt: "", width: 18, height: 18, class: "avatar" }) : null, `@${u.login}`),
        h("a", { class: "chip", href: "/settings#account" }, h("span", { class: `d ${u.ai_mode === "off" ? "" : "ok"}` }), aiText),
        h("span", { class: "chip" }, h("span", { class: "d ok" }), `Sandbox · ${q.analyses_used}/${q.analyses_limit} analyses today`),
        h("button", { class: "chip", type: "button", onclick: signOut }, "Sign out"));
    }
    const running = (s.stats.running || 0) + (s.stats.queued || 0);
    if (running) chips.push(h("a", { class: "chip", href: "/history" }, h("span", { class: "spin" }), `${running} running`));
    $("#status-chips").replaceChildren(...chips);
    return s;
  }
  chips.push(h("a", { class: "chip", href: "/settings#github" }, h("span", { class: `d ${s.github.connected ? "ok" : "warn"}` }),
    s.github.connected ? `GitHub: @${(s.github.user && s.github.user.login) || s.github.source}` : "GitHub: public only"));
  const p = s.ai.primary;
  chips.push(h("a", { class: "chip", href: "/settings#ai" }, h("span", { class: `d ${!s.ai.enabled ? "" : p ? "ok" : "bad"}` }),
    !s.ai.enabled ? "AI: off" : p ? `AI: ${p.label} · ${p.model}` : "AI: no provider ready",
    s.ai.chain.length > 1 ? h("span", { class: "muted" }, `+${s.ai.chain.length - 1} fallback`) : null));
  const modeText = { local: "Run: local", docker: "Run: docker", static: "Run: static only" }[s.run.mode];
  chips.push(h("a", { class: "chip", href: "/settings#run" }, h("span", { class: `d ${s.run.mode === "local" ? "warn" : "ok"}` }), modeText));
  const running = (s.stats.running || 0) + (s.stats.queued || 0);
  if (running) chips.push(h("a", { class: "chip", href: "/history" }, h("span", { class: "spin" }), `${running} running`));
  $("#status-chips").replaceChildren(...chips);
  return s;
}

// ------------------------------------------------------------------ pages
const pages = {};

pages.analyze = async () => {
  $$(".tab").forEach(t => t.addEventListener("click", () => {
    $$(".tab").forEach(x => { x.classList.toggle("active", x === t); x.setAttribute("aria-selected", x === t); });
    $$(".tabpanel").forEach(p => { p.hidden = p.dataset.panel !== t.dataset.tab; });
  }));
  $$("[data-example]").forEach(b => b.addEventListener("click", () => { $("#target").value = b.dataset.example; $("#target").focus(); }));

  $("#gh-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    busy($("#analyze-btn"), async () => {
      try {
        const ref = await api("/api/resolve", { method: "POST", body: { target: $("#target").value } });
        if (!ref.pr) { location.href = `/r/${ref.owner}/${ref.repo}`; return; }
        const a = await api("/api/analyses", { method: "POST", body: { source: "github", repo: ref.full_name, pr_number: ref.pr } });
        location.href = a.url;
      } catch (e) { fail(e); }
    });
  });
  $("#local-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    busy(ev.submitter, async () => {
      try {
        const a = await api("/api/analyses", { method: "POST", body: { source: "local", path: $("#lpath").value, base: $("#lbase").value, head: $("#lhead").value } });
        location.href = a.url;
      } catch (e) { fail(e); }
    });
  });

  const s = STATUS || await loadStatus();
  if (s && s.run.mode === "local") $("#exec-warning").hidden = false;
  const st = (s && s.stats) || {};
  const cards = [["Total", st.total || 0, ""], ["Verified", (st.verified || 0) + (st.verified_with_warnings || 0), "v-verified"],
    ["Unproven", st.unproven || 0, "v-unproven"], ["Contradicted", st.contradicted || 0, "v-contradicted"],
    ["Inconclusive", (st.inconclusive || 0) + (st.failed || 0), "v-inconclusive"]];
  $("#stats").replaceChildren(...cards.map(([l, n, c]) => h("div", { class: `stat ${c}` }, h("b", {}, n), h("span", {}, l))));
  try {
    const data = await api("/api/analyses?limit=8");
    $("#recent").replaceChildren(...(data.analyses.length ? data.analyses.map(analysisItem)
      : [empty("No analyses yet", "Paste a pull request link above, or pick one of the examples.")]));
  } catch (e) { fail(e); }
};

pages.repo = async () => {
  const owner = document.body.dataset.owner, repo = document.body.dataset.repo, full = `${owner}/${repo}`;
  let page = 1;
  try {
    const r = await api(`/api/github/repos/${owner}/${repo}`);
    $("#repo-head").replaceChildren(
      h("div", { class: "section-head" },
        h("div", {}, h("h1", {}, r.full_name, " ", r.private ? h("span", { class: "badge" }, "private") : null),
          h("div", { class: "muted" }, r.description)),
        h("a", { class: "btn ghost", href: r.html_url, target: "_blank", rel: "noopener" }, "Open on GitHub")),
      h("div", { class: "row wrap muted" }, r.language ? h("span", { class: "badge" }, r.language) : null,
        h("span", {}, `★ ${r.stars}`), h("span", {}, `${r.forks} forks`), h("span", {}, `default branch ${r.default_branch}`)));
    if (r.language && r.language !== "Python") {
      const w = $("#lang-warning");
      w.hidden = false;
      w.textContent = `This repository's main language is ${r.language}. Receipts checks Python code with pytest; other languages will come out "Not applicable".`;
    }
  } catch (e) {
    $("#repo-head").replaceChildren(empty("Could not open this repository", e.message, h("a", { class: "btn", href: "/settings#github" }, "Connect GitHub"), h("a", { class: "btn ghost", href: "/" }, "Back")));
    $("#pulls").replaceChildren();
    if (e.hint) toast(e.hint, "warn");
    return;
  }

  async function analyze(number, btn) {
    await busy(btn, async () => {
      try {
        const a = await api("/api/analyses", { method: "POST", body: { source: "github", repo: full, pr_number: number } });
        location.href = a.url;
      } catch (e) { fail(e); }
    });
  }

  async function load(reset) {
    if (reset) { page = 1; $("#pulls").replaceChildren(h("div", { class: "skeleton" })); }
    try {
      const data = await api(`/api/github/repos/${owner}/${repo}/pulls?state=${$("#pr-state").value}&page=${page}`);
      const items = data.pulls.map(p => {
        const a = p.analysis;
        const acts = [];
        if (a) {
          acts.push(pill(a.verdict, a.status));
          if (a.stale) acts.push(h("span", { class: "badge", title: "New commits since the last analysis" }, "new commits"));
          acts.push(h("a", { class: "btn small", href: `/a/${a.id}` }, "View report"));
        }
        const btn = h("button", { class: `btn small ${a ? "" : "primary"}`, onclick: (ev) => analyze(p.number, ev.currentTarget) }, a ? "Re-analyze" : "Analyze");
        acts.push(btn);
        return h("div", { class: "item" },
          h("div", { class: "t" }, `#${p.number} `, p.title, p.draft ? h("span", { class: "badge" }, " draft") : null),
          h("div", { class: "acts" }, ...acts),
          h("div", { class: "m" }, h("span", {}, `@${p.author}`), p.author_association === "FIRST_TIME_CONTRIBUTOR" ? h("span", { class: "badge" }, "first-time contributor") : null,
            h("span", {}, p.state), h("span", {}, `${p.head_label} → ${p.base_label}`), h("span", {}, `updated ${ago(p.updated_at)}`),
            h("a", { href: p.html_url, target: "_blank", rel: "noopener" }, "GitHub ↗")));
      });
      if (reset) $("#pulls").replaceChildren();
      if (reset && !items.length) $("#pulls").append(empty("No pull requests here", `No ${$("#pr-state").value} pull requests. Try another filter.`));
      $("#pulls").append(...items);
      $("#more").hidden = !data.has_more;
      if (data.rate && data.rate.remaining !== undefined && data.rate.remaining < 10) toast(`Only ${data.rate.remaining} GitHub API requests left this hour.`, "warn", "Connect GitHub in Settings for a higher limit.");
    } catch (e) { fail(e); if (reset) $("#pulls").replaceChildren(empty("Could not load pull requests", e.message)); }
  }
  $("#pr-state").addEventListener("change", () => load(true));
  $("#more").addEventListener("click", () => { page += 1; load(false); });
  $("#pr-go").addEventListener("click", (ev) => { const n = parseInt($("#pr-number").value, 10); if (n > 0) analyze(n, ev.currentTarget); else toast("Enter a PR number.", "warn"); });
  load(true);
};

pages.repos = async () => {
  let page = 1, timer = null;
  const s = STATUS || await loadStatus();
  if (!s || !s.github.connected) {
    $("#repo-list").replaceChildren(empty("GitHub is not connected", "Connect your account to see your public and private repositories.", h("a", { class: "btn primary", href: "/settings#github" }, "Connect GitHub")));
    return;
  }
  async function load(reset) {
    if (reset) { page = 1; $("#repo-list").replaceChildren(h("div", { class: "skeleton" })); }
    try {
      const data = await api(`/api/github/me/repos?page=${page}&q=${encodeURIComponent($("#repo-q").value)}`);
      const items = data.repos.map(r => h("div", { class: "item" },
        h("a", { class: "t", href: `/r/${r.full_name}` }, r.full_name, " ", r.private ? h("span", { class: "badge" }, "private") : null),
        h("div", { class: "acts" }, h("a", { class: "btn small primary", href: `/r/${r.full_name}` }, "Open")),
        h("div", { class: "m" }, r.language ? h("span", { class: "badge" }, r.language) : null, h("span", {}, r.description), h("span", {}, `pushed ${ago(r.pushed_at)}`))));
      if (reset) $("#repo-list").replaceChildren();
      if (reset && !items.length) $("#repo-list").append(empty("No repositories", "Nothing matches that filter on this page."));
      $("#repo-list").append(...items);
      $("#more").hidden = data.repos.length < 50 || !!$("#repo-q").value;
    } catch (e) { fail(e); }
  }
  $("#repo-q").addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(() => load(true), 300); });
  $("#more").addEventListener("click", () => { page += 1; load(false); });
  load(true);
};

pages.history = async () => {
  let timer = null;
  async function load() {
    const q = encodeURIComponent($("#h-q").value), v = $("#h-verdict").value;
    try {
      const data = await api(`/api/analyses?limit=200&q=${q}${v ? `&verdict=${v}` : ""}`);
      $("#h-list").replaceChildren(...(data.analyses.length ? data.analyses.map(analysisItem) : [empty("Nothing here yet", "Analyses you run will appear here.")]));
    } catch (e) { fail(e); }
  }
  $("#h-q").addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(load, 250); });
  $("#h-verdict").addEventListener("change", load);
  $("#clear-history").addEventListener("click", async () => {
    if (!await confirmDialog("Clear history?", "Every finished analysis will be deleted. Running ones are kept.", "Clear")) return;
    try { await api("/api/history", { method: "DELETE" }); toast("History cleared.", "ok"); load(); } catch (e) { fail(e); }
  });
  load();
};

pages.research = async () => {
  try {
    const data = await api("/api/research");
    if (!data.runs.length) { $("#runs").replaceChildren(empty("No benchmark runs", data.error || "Run `irtg bench` to create one.")); return; }
    $("#runs").replaceChildren(...data.runs.map(r => h("div", { class: "card" },
      h("div", { class: "section-head" }, h("h2", {}, r.run_id), h("span", { class: "muted" }, `${r.dataset} · ${r.n_instances} instances · ${r.generation_backend || ""}`)),
      h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Condition"), h("th", {}, "Instances"), h("th", {}, "Tests"), h("th", {}, "Fault-revealing rate"))),
        h("tbody", {}, ...r.conditions.map(c => h("tr", {}, h("td", {}, c.condition), h("td", {}, c.n), h("td", {}, c.n_tests), h("td", {}, `${(c.fault_revealing_rate * 100).toFixed(1)}%`))))))));
  } catch (e) { fail(e); }
};

// ------------------------------------------------------------------ analysis page
pages.analysis = async () => {
  const aid = document.body.dataset.aid;
  const order = $$("#stepper li").map(li => li.dataset.step);
  const seen = new Set();
  let row = null, source = null, lastSeq = 0, progressTouched = false, tabChosen = false;
  const STEP_LABEL = Object.fromEntries($$("#stepper li").map(li => [li.dataset.step, li.textContent.trim()]));

  $("#toggle-log").addEventListener("click", (ev) => {
    progressTouched = true;
    const log = $("#log"); log.hidden = !log.hidden;
    ev.currentTarget.textContent = log.hidden ? "Show log" : "Hide log";
    ev.currentTarget.setAttribute("aria-expanded", String(!log.hidden));
  });

  function addLog(ev) {
    lastSeq = Math.max(lastSeq, ev.seq);
    if (order.includes(ev.step)) seen.add(ev.step);
    const t = new Date(ev.ts * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
    const log = $("#log");
    const nearBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 30;
    log.append(h("div", { class: `l ${ev.level}` }, h("span", { class: "ts" }, t), h("span", { class: "st" }, ev.step), h("span", {}, ev.message)));
    if (nearBottom) log.scrollTop = log.scrollHeight;
  }

  function paintSteps() {
    if (!row) return;
    const cur = row.step, finished = ["done", "failed", "cancelled"].includes(row.status);
    const idx = order.indexOf(cur);
    $$("#stepper li").forEach((li, i) => {
      li.className = "";
      const step = li.dataset.step;
      if (finished) {
        if (row.status === "failed" && step === lastActive()) li.classList.add("failed");
        else if (seen.has(step)) li.classList.add("done");
        else li.classList.add("skipped");
      } else if (step === cur) li.classList.add("active");
      else if (seen.has(step) || (idx >= 0 && i < idx)) li.classList.add("done");
    });
  }
  function lastActive() { let last = null; for (const s of order) if (seen.has(s)) last = s; return last; }

  // Primary actions stay visible; everything else lives in a "More" menu.
  function actions() {
    const running = ["queued", "running"].includes(row.status);
    const primary = [], btns = [];
    if (running) {
      primary.push(h("button", { class: "btn danger small", onclick: async (ev) => {
        await busy(ev.currentTarget, async () => { try { await api(`/api/analyses/${aid}/cancel`, { method: "POST" }); toast("Cancelling…", "warn"); } catch (e) { fail(e); } });
      } }, "Cancel"));
      return primary;
    }
    if (row.report) primary.push(h("a", { class: "btn small primary", href: `/api/analyses/${aid}/report.html` }, "Download report"));
    primary.push(h("button", { class: "btn small", onclick: async (ev) => busy(ev.currentTarget, async () => {
      try { const a = await api(`/api/analyses/${aid}/rerun`, { method: "POST" }); location.href = a.url; } catch (e) { fail(e); }
    }) }, "Re-run"));
    {
      if (row.report) {
        btns.push(h("button", { class: "btn small", onclick: async (ev) => busy(ev.currentTarget, async () => {
          try { const r = await api(`/api/analyses/${aid}/explain`, { method: "POST" }); row.ai = r; renderAI(); toast(r.ok ? `Explained by ${r.provider}.` : (r.error || "No AI provider answered."), r.ok ? "ok" : "warn"); } catch (e) { fail(e); }
        }) }, "Re-explain with AI"));
        btns.push(h("button", { class: "btn small", onclick: async () => {
          try { const res = await api(`/api/analyses/${aid}/markdown`, { raw: true }); await navigator.clipboard.writeText(await res.text()); toast("Markdown copied. Paste it into a PR comment.", "ok"); } catch (e) { fail(e); }
        } }, "Copy markdown"));
        btns.push(h("a", { class: "btn small", href: `/api/analyses/${aid}/report.json` }, "Download JSON"));
        btns.push(h("a", { class: "btn small", href: `/api/analyses/${aid}/sarif` }, "Download SARIF"));
        btns.push(h("a", { class: "btn small", href: `/api/analyses/${aid}/log.txt` }, "Download log"));
        if (row.mode !== "static") btns.push(h("button", { class: "btn small", onclick: async (ev) => busy(ev.currentTarget, async () => {
          toast("The AI is writing tests; Receipts will run them with and without the change…", "info");
          try { const g = await api(`/api/analyses/${aid}/generate-tests`, { method: "POST" }); row.meta = row.meta || {}; row.meta.generated = g; renderGen(); toast(g.summary || "Done.", g.counts && g.counts.proves_change ? "ok" : "warn"); } catch (e) { fail(e); }
        }) }, "Generate tests with AI"));
        btns.push(h("button", { class: "btn small", onclick: async (ev) => busy(ev.currentTarget, async () => {
          try { const j = await api(`/api/analyses/${aid}/jury`, { method: "POST" }); row.meta = row.meta || {}; row.meta.jury = j; renderJury(); toast(j.summary || "Jury done.", "ok"); } catch (e) { fail(e); }
        }) }, "Run security jury"));
        if (row.source === "github") btns.push(h("button", { class: "btn small", onclick: async (ev) => {
          if (!await confirmDialog("Post to GitHub?", `This posts (or updates) a Receipts comment on ${row.repo}#${row.pr_number}, visible to everyone who can see the PR.`, "Post comment")) return;
          await busy(ev.currentTarget, async () => {
            try { const r = await api(`/api/analyses/${aid}/comment`, { method: "POST", body: { include_ai: false } }); toast("Comment posted.", "ok"); window.open(r.url, "_blank", "noopener"); } catch (e) { fail(e); }
          });
        } }, "Post comment to PR"));
      }
      btns.push(h("button", { class: "btn danger small", onclick: async () => {
        if (!await confirmDialog("Delete this analysis?", "The report and its log will be removed.", "Delete")) return;
        try { await api(`/api/analyses/${aid}`, { method: "DELETE" }); location.href = "/history"; } catch (e) { fail(e); }
      } }, "Delete analysis"));
    }
    const menu = h("details", { class: "menu" }, h("summary", { class: "btn small" }, "More ▾"),
      h("div", { class: "menu-list" }, ...btns));
    // Close the menu after any click inside it, or a click elsewhere.
    menu.addEventListener("click", (ev) => { if (ev.target.closest(".menu-list .btn")) menu.open = false; });
    document.addEventListener("click", (ev) => { if (!menu.contains(ev.target)) menu.open = false; });
    return [...primary, menu];
  }

  function header() {
    const m = row.meta || {}, pr = m.pr || {};
    const bits = [];
    if (row.author) bits.push(h("span", {}, `@${row.author}`));
    if (pr.author_association === "FIRST_TIME_CONTRIBUTOR") bits.push(h("span", { class: "badge" }, "first-time contributor"));
    if (pr.changed_files !== undefined) bits.push(h("span", {}, `+${pr.additions} −${pr.deletions} in ${pr.changed_files} files`));
    if (row.base_ref || row.head_ref) bits.push(h("span", {}, `${row.head_ref || "head"} → ${row.base_ref || "base"}`));
    bits.push(h("span", { class: "badge" }, `${row.mode} mode`));
    bits.push(h("span", {}, `started ${ago(row.created_at)}`));
    if (row.finished_at) bits.push(h("span", {}, `took ${Math.round(row.finished_at - row.created_at)}s`));
    const where = row.source === "github" ? h("a", { href: `/r/${row.repo}` }, `${row.repo} #${row.pr_number}`)
      : h("span", { title: row.repo }, shortPath(row.repo));
    $("#a-head").replaceChildren(
      h("div", { class: "a-head-top" },
        h("div", { class: "a-head-title" }, h("div", { class: "crumb muted" }, where),
          h("h1", {}, row.title || row.repo), h("div", { class: "meta" }, ...bits)),
        h("div", { class: "row wrap a-head-actions" },
          row.url ? h("a", { class: "btn ghost small", href: row.url, target: "_blank", rel: "noopener" }, "Open PR ↗") : null,
          ...actions())),
      row.error ? h("div", { class: "callout bad" }, h("strong", {}, "Analysis failed: "), row.error) : null);
  }

  // Tabs: one section of the result at a time instead of one endless page.
  function showTab(name) {
    $$("#a-tabs [role=tab]").forEach(b => { const on = b.dataset.tab === name; b.classList.toggle("active", on); b.setAttribute("aria-selected", String(on)); });
    $$(".a-panel").forEach(p => { p.hidden = p.dataset.panel !== name; });
    if (location.hash !== `#${name}`) history.replaceState(null, "", `#${name}`);
  }
  $$("#a-tabs [role=tab]").forEach(b => b.addEventListener("click", () => showTab(b.dataset.tab)));

  function progress() {
    const finished = ["done", "failed", "cancelled"].includes(row.status);
    $("#progress").classList.toggle("finished", finished);
    $("#progress-text").textContent = finished
      ? `${row.status === "done" ? "Completed" : row.status === "failed" ? "Failed" : "Cancelled"}${row.finished_at ? ` in ${Math.round(row.finished_at - row.created_at)}s` : ""}`
      : `Running: ${(STEP_LABEL[row.step] || row.step || "queued")}…`;
    if (finished && !progressTouched) { $("#log").hidden = true; $("#toggle-log").textContent = "Show log"; $("#toggle-log").setAttribute("aria-expanded", "false"); }
  }

  function renderVerdict() {
    const r = row.report;
    if (!r) { $("#verdict").hidden = true; return; }
    $("#verdict").hidden = false;
    const claims = r.claims || {};
    const said = [];
    if (claims.issue_refs && claims.issue_refs.length) said.push(`fixes ${claims.issue_refs.map(n => "#" + n).join(", ")}`);
    if (claims.conventional_type) said.push(`type "${claims.conventional_type}"`);
    const tiles = r.checks.map(c => h("button", { class: `check-tile st-bg-${c.status}`, title: c.summary,
      onclick: () => showTab(["C6", "C7", "C8"].includes(c.check_id) ? "security" : "tests") },
      h("span", { class: "tile-id" }, c.check_id), h("span", { class: "tile-name" }, CHECK_SHORT[c.check_id] || c.name),
      h("span", { class: `tile-st st-${c.status}` }, STATUS_WORD[c.status] || c.status)));
    $("#verdict").replaceChildren(h("div", { class: `verdict-hero v-${r.verdict}` },
      h("div", { class: "verdict-main" },
        h("div", { class: "eyebrow" }, `Verdict · rule ${r.rule.rule} · from executed tests, not AI`),
        h("h2", {}, VERDICT_LABEL[r.verdict]),
        h("p", { class: "why" }, r.rule.reason),
        h("p", { class: "next" }, h("strong", {}, "What next: "), WHAT_NEXT[r.verdict]),
        said.length ? h("p", { class: "muted small" }, `The PR says: ${said.join("; ")} (for comparison only).`) : null),
      h("div", { class: "check-tiles" }, ...tiles)));
    $("#a-tabs").hidden = false;
  }

  // At-a-glance summary of every section, each linking to its tab.
  function renderOverview() {
    const box = $("#overview-body");
    if (!row.report) { box.replaceChildren(); return; }
    const ev = row.security || { total: 0, categories: [] }, g = row.meta && row.meta.generated, a = row.ai;
    const risk = row.meta && row.meta.intel;
    const card = (title, tab, ...body) => h("div", { class: "card ov-card" },
      h("div", { class: "section-head" }, h("h3", {}, title), h("button", { class: "btn ghost small", onclick: () => showTab(tab) }, "Details →")), ...body);
    const sec = ev.total
      ? [h("div", { class: "ov-big" }, h("b", { class: ev.errors ? "st-fail" : "st-warn" }, String(ev.total)), ` risk(s) · ${ev.errors} blocking`,
          risk ? h("span", { class: `verdict-pill ${RISK_CLS[risk.level]}` }, `risk ${risk.score}/100`) : null),
        h("ul", { class: "ov-cats" }, ...ev.categories.map(c => h("li", {}, h("span", { class: `d ${c.errors ? "bad" : "warn"}` }), c.label, h("b", {}, String(c.count)))))]
      : [h("div", { class: "ov-big" }, h("b", { class: "st-pass" }, "0"), " security risks in the added lines")];
    const tests = g
      ? [h("p", {}, g.summary || ""), h("div", { class: "muted small" }, `AI wrote ${(g.tests || []).length} test(s) · ${g.provider || "-"}`)]
      : [h("p", {}, (row.report.checks.find(c => c.check_id === "C1") || {}).summary || "No PR tests ran.")];
    const aiBody = a && a.ok
      ? [a.quality != null ? h("div", { class: "ov-big" }, h("b", { class: a.quality >= 7 ? "st-pass" : a.quality >= 5 ? "st-warn" : "st-fail" }, `${a.quality}/10`), " code quality (AI)") : null,
        h("p", { class: "clamp" }, firstLine(a.text))]
      : [h("p", { class: "muted" }, "No AI explanation yet.")];
    box.replaceChildren(h("div", { class: "ov-grid" },
      card("Security", "security", ...sec), card("Tests", "tests", ...tests), card("AI explanation", "ai", ...aiBody)));
  }
  function firstLine(md) {
    const m = (md || "").split("\n").map(s => s.replace(/^[#>*\-\s]+/, "").trim()).filter(s => s && !/^in one line$/i.test(s));
    return m[0] || "";
  }

  function renderChecks() {
    const r = row.report;
    if (!r) { $("#checks").hidden = true; return; }
    $("#checks").hidden = false;
    $("#checks").replaceChildren(h("h2", {}, "Evidence"), ...r.checks.map(c => {
      const parts = [h("div", { class: "check-head" }, h("h3", {}, `${c.check_id} · ${c.name}`), h("strong", { class: `st-${c.status}` }, c.status.toUpperCase())),
        h("p", { class: "muted" }, c.summary)];
      if (c.findings.length) parts.push(h("ul", { class: "findings" }, ...c.findings.map(f => h("li", { class: `sev-${f.severity}` },
        h("strong", {}, f.code), " ", f.message, f.path ? h("span", { class: "muted" }, ` (${f.path}${f.line ? ":" + f.line : ""})`) : null,
        ...detailNodes(f.detail)))));
      const outs = c.outcomes || {};
      const labels = Object.keys(outs).filter(k => outs[k].length);
      if (c.check_id === "C1" && outs.head && outs.head.length) {
        const rev = Object.fromEntries((outs.reverted || []).map(o => [o.node_id, o]));
        parts.push(h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "PR test"), h("th", {}, "With the fix"), h("th", {}, "Fix removed"), h("th", {}, "Message"))),
          h("tbody", {}, ...outs.head.map(o => { const x = rev[o.node_id];
            return h("tr", {}, h("td", {}, h("code", {}, o.node_id)), h("td", { class: `o-${o.outcome}` }, o.outcome),
              h("td", { class: x ? `o-${x.outcome}` : "o-missing" }, x ? x.outcome : "not run"), h("td", { class: "muted" }, (x && x.message) || o.message || "")); }))));
      } else if (labels.length) {
        for (const l of labels) parts.push(h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, `Test (${l})`), h("th", {}, "Outcome"), h("th", {}, "Message"))),
          h("tbody", {}, ...outs[l].map(o => h("tr", {}, h("td", {}, h("code", {}, o.node_id)), h("td", { class: `o-${o.outcome}` }, o.outcome), h("td", { class: "muted" }, o.message || ""))))));
      }
      const facts = Object.entries(c.facts || {}).filter(([k]) => k !== "selected");
      if (facts.length) parts.push(h("div", { class: "row wrap muted" }, ...facts.map(([k, v]) => h("span", { class: "badge" }, `${k}: ${v}`))));
      if (c.facts && c.facts.selected) parts.push(h("details", {}, h("summary", { class: "muted" }, "Test files selected"), h("code", { class: "detail" }, c.facts.selected)));
      parts.push(h("div", { class: "muted" }, `${c.duration_seconds}s`));
      return h("div", { class: "card check" }, ...parts);
    }));
  }

  function renderAI() {
    const a = row.ai;
    if (!a) { $("#ai-panel").hidden = !row.report; if (row.report) $("#ai-body").replaceChildren(h("p", { class: "muted" }, row.status === "running" ? "Waiting for the AI explanation…" : "No AI explanation yet. Click “Re-explain with AI”.")); return; }
    $("#ai-panel").hidden = false;
    if (a.ok && a.html) {
      $("#ai-body").innerHTML = a.html;   // server-rendered, raw HTML disabled
      if (a.quality !== null && a.quality !== undefined) {
        const q = a.quality, cls = q >= 7 ? "v-verified" : q >= 5 ? "v-verified_with_warnings" : "v-contradicted";
        $("#ai-body").prepend(h("div", { class: "row" }, h("span", { class: `verdict-pill big ${cls}` }, `Code quality ${q}/10`), h("span", { class: "muted" }, "AI rating, anchored to the executed evidence")));
      }
    }
    else $("#ai-body").replaceChildren(h("div", { class: "callout warn" }, a.error || "No AI provider answered.", " ", h("a", { href: "/settings#ai" }, "Configure AI providers")));
    $("#ai-attempts").replaceChildren(...(a.attempts || []).map(t => h("li", {}, `${t.ok ? "✓" : "✗"} ${t.provider} (${t.model}) key ${t.key}: ${t.status}${t.seconds ? ` in ${t.seconds}s` : ""}${t.message ? " — " + t.message.slice(0, 160) : ""}`)));
  }

  function renderGen() {
    const g = row.meta && row.meta.generated;
    if (!g) { $("#gen-panel").hidden = true; return; }
    $("#gen-panel").hidden = false;
    const c = g.counts || {};
    const parts = [h("div", { class: `callout ${c.proves_change ? "ok" : (g.ok ? "warn" : "bad")}` }, h("strong", {}, c.proves_change ? "Behaviour change demonstrated. " : "Not demonstrated. "), g.summary || "")];
    if (g.tests && g.tests.length) parts.push(h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "AI test"), h("th", {}, "With the change"), h("th", {}, "Change removed"), h("th", {}, "What it means"))),
      h("tbody", {}, ...g.tests.map(t => h("tr", {}, h("td", {}, h("code", {}, t.node_id)), h("td", { class: `o-${t.head}` }, t.head), h("td", { class: `o-${t.reverted}` }, t.reverted),
        h("td", {}, t.meaning, t.head_message && t.kind === "fails_on_pr" ? h("div", { class: "muted" }, t.head_message) : null))))));
    if (g.code) parts.push(h("details", {}, h("summary", {}, `Show the generated test code (${g.path || ""})`), h("pre", { class: "log" }, g.code)));
    parts.push(h("div", { class: "muted" }, `Model: ${g.provider || "-"} · ${g.model || "-"} · ${(g.rounds || []).length} round(s) · ${g.seconds || 0}s`));
    $("#gen-body").replaceChildren(...parts);
  }

  function renderJury() {
    const j = row.meta && row.meta.jury;
    if (!j) { $("#jury-panel").hidden = true; return; }
    $("#jury-panel").hidden = false;
    const c = j.cost || {}, st = j.stages || {};
    const parts = [h("div", { class: "callout" }, j.summary || "")];
    if ((j.jurors || []).length) parts.push(h("div", { class: "muted" }, `Panel: jurors ${j.jurors.join(", ")}`, j.foreman ? ` · foreman ${j.foreman}` : ""));
    if (j.cost) parts.push(h("div", { class: "row wrap" },
      h("span", { class: "badge" }, `Rules: ${st.rule || 0}`), h("span", { class: "badge" }, `Cache: ${st.cache || 0}`),
      h("span", { class: "badge" }, `Jury: ${st.jury || 0}`), h("span", { class: "badge" }, `Foreman: ${st.foreman || 0}`),
      h("span", { class: "badge" }, `Calls ${c.calls}/${c.naive_calls}`), h("span", { class: "badge" }, `Tokens ${c.tokens}/${c.naive_tokens}`),
      h("strong", { class: "st-pass" }, `${c.saved_pct}% less compute`)));
    const label = { real: "Likely real", false_positive: "Likely false alarm", split: "Split", unknown: "No answer", unreviewed: "Not reviewed" };
    const cls = { real: "o-failed", false_positive: "o-passed", split: "st-warn" };
    if ((j.items || []).length) parts.push(h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "Finding"), h("th", {}, "Where"), h("th", {}, "Decision"), h("th", {}, "By"), h("th", {}, "Votes / reason"), h("th", {}, "Fix"))),
      h("tbody", {}, ...j.items.map(it => h("tr", {}, h("td", {}, h("strong", {}, it.code), h("div", { class: "muted" }, it.message)),
        h("td", {}, h("code", {}, `${it.path || ""}${it.line ? ":" + it.line : ""}`), it.text ? h("div", {}, h("code", {}, it.text)) : null),
        h("td", { class: cls[it.final] || "" }, label[it.final] || it.final), h("td", {}, it.decided_by),
        h("td", {}, (it.votes || []).map(v => h("div", { class: "muted" }, `${v.model}: ${v.verdict} (${v.severity})${v.reason ? " - " + v.reason : ""}`)), h("div", {}, it.reason || "")),
        h("td", { class: "muted" }, it.fix || ""))))));
    if ((j.ledger || []).length) parts.push(h("details", {}, h("summary", { class: "muted" }, "Model calls"),
      h("ul", {}, ...j.ledger.map(l => h("li", {}, `${l.role} ${l.model}${String(l.model).startsWith("gemini:") ? "" : " (" + l.params_b + "B)"}: ${l.ok ? "ok" : "failed"}, ${l.tokens} tokens, ${l.seconds}s`)))));
    $("#jury-body").replaceChildren(...parts);
  }

  function renderSecurity() {
    const ev = row.security;
    const n = ev ? ev.total : 0;
    $("#tab-security-count").textContent = n ? String(n) : "";
    $("#tab-security-count").className = `count ${ev && ev.errors ? "bad" : n ? "warn" : ""}`;
    $("#sec-empty").hidden = !!n || !row.report;
    if (!n) { $("#sec-panel").hidden = true; return; }
    $("#sec-panel").hidden = false;
    const summary = h("div", { class: "sec-summary" },
      h("div", { class: "sec-total" }, h("b", {}, String(ev.total)), h("span", {}, "risks"),
        h("small", {}, `${ev.errors} blocking · ${ev.warnings} to review`)),
      h("div", { class: "cat-bars" }, ...ev.categories.map(g => h("a", { class: "cat-bar", href: `#cat-${g.key}` },
        h("span", { class: "cat-name" }, g.label),
        h("span", { class: "bar" }, h("span", { class: `fill ${g.errors ? "bad" : "warn"}`, style: null, dataset: { w: String(g.count) } })),
        h("b", {}, String(g.count))))));
    const max = Math.max(...ev.categories.map(g => g.count));
    summary.querySelectorAll(".fill").forEach(f => { f.style.width = `${Math.max(8, (100 * Number(f.dataset.w)) / max)}%`; });
    const groups = ev.categories.map(g => h("div", { class: "cat-group", id: `cat-${g.key}` },
      h("div", { class: "cat-head" }, h("h3", {}, g.label), h("span", { class: `count ${g.errors ? "bad" : "warn"}` }, String(g.count))),
      h("p", { class: "hint" }, g.description),
      ...g.items.map(it => h("details", { class: `risk sev-${it.severity}`, open: it.severity === "error" || ev.total <= 6 },
        h("summary", {},
          h("span", { class: `sev ${it.severity}` }, it.severity === "error" ? "Blocking" : "Review"),
          h("span", { class: "risk-msg" }, plainMessage(it.message)),
          it.path ? codeLink(it.path, it.line, it.link) : h("span", { class: "muted" }, "whole PR")),
        h("div", { class: "risk-body" },
          h("div", { class: "row wrap tags" }, ...it.codes.map(c => h("span", { class: "badge" }, c)), it.cwe ? h("span", { class: "badge" }, it.cwe) : null),
          it.snippet && it.snippet.length ? codeBlock(it.snippet) : null,
          it.trace && it.trace.length ? h("ol", { class: "flow" }, ...it.trace.map(t => h("li", {},
            h("span", { class: "flow-note" }, t.note), codeLink(it.path, t.line, t.link, `line ${t.line}`), h("code", {}, (t.code || "").trim())))) : null,
          (it.also || []).length ? h("div", { class: "muted small" }, "Also flagged: ", it.also.join("; ")) : null,
          it.fix ? h("div", { class: "fix" }, h("strong", {}, "How to fix: "), it.fix) : null)))));
    $("#sec-body").replaceChildren(summary, ...groups);
  }

  async function renderRisk() {
    const r = row.meta && row.meta.intel;
    if (!row.report) { $("#risk-panel").hidden = true; return; }
    $("#risk-panel").hidden = false;
    const dec = row.meta && row.meta.decision;
    const decide = (d, label, cls) => h("button", { class: `btn small ${cls}`, onclick: async (ev) => {
      const note = prompt(`Note for "${label}" (optional):`) || "";
      await busy(ev.currentTarget, async () => { try { const x = await api(`/api/analyses/${aid}/security-decision`, { method: "POST", body: { decision: d, note } }); row.meta.decision = x; renderRisk(); toast(`Decision saved: ${label}.`, "ok"); } catch (e) { fail(e); } });
    } }, label);
    $("#risk-actions").replaceChildren(
      r ? h("span", { class: `verdict-pill big ${RISK_CLS[r.level]}` }, `Risk ${r.score}/100 · ${r.level}`) : null,
      decide("approve", "Approve", ""), decide("request_changes", "Request changes", ""), decide("block", "Block", "danger"));
    const parts = [h("p", { class: "hint" }, "Mark each finding. Decisions carry over to re-runs of the same PR and go to the audit log.")];
    if (dec) parts.push(h("div", { class: `callout ${dec.decision === "block" ? "bad" : dec.decision === "approve" ? "ok" : "warn"}` },
      h("strong", {}, `Moderator decision: ${dec.decision.replace("_", " ")}`), ` by ${dec.by} · ${new Date(dec.at * 1000).toLocaleString()}`, dec.note ? ` · ${dec.note}` : ""));
    try {
      const q = await api(`/api/security/queue?status=&analysis=${aid}`);
      if (!q.items.length) { $("#risk-panel").hidden = true; return; }
      parts.push(...q.items.map(it => reviewCard(it, () => renderRisk(), { compact: true })));
    } catch (e) { fail(e); }
    $("#risk-body").replaceChildren(...parts);
  }

  function renderFiles() {
    const files = (row.meta && row.meta.files) || [];
    const env = row.meta && row.meta.env;
    if (!files.length && !env) { $("#files").hidden = true; return; }
    $("#files").hidden = false;
    const parts = [h("h2", {}, "Files changed")];
    parts.push(h("ul", { class: "files" }, ...files.map(f => h("li", {}, h("span", { class: "badge" }, { A: "added", M: "modified", D: "deleted" }[f.status] || f.status), " ", h("code", {}, f.path), f.test ? h("span", { class: "muted" }, " test") : null))));
    if (env) parts.push(h("details", {}, h("summary", {}, `Test environment ${env.reused ? "(cached)" : ""}`),
      h("ul", {}, ...(env.steps || []).map(s => h("li", {}, `${s.ok ? "✓" : "✗"} ${s.label} (${s.seconds}s)`, s.output ? h("code", { class: "detail" }, s.output) : null)))));
    $("#files").replaceChildren(...parts);
  }

  async function refresh() {
    try { row = await api(`/api/analyses/${aid}`); } catch (e) { fail(e); return; }
    header(); progress(); paintSteps(); renderVerdict(); renderSecurity(); renderOverview(); renderGen(); renderRisk(); renderJury(); renderAI(); renderChecks(); renderFiles();
    if (!tabChosen && row.report) { tabChosen = true; const want = location.hash.slice(1); showTab($(`#a-tabs [data-tab="${want}"]`) ? want : "overview"); }
    document.title = `${row.verdict ? VERDICT_LABEL[row.verdict] : row.status} · ${row.title} · Receipts`;
  }

  await refresh();
  const initial = await api(`/api/analyses/${aid}/events`);
  initial.events.forEach(addLog);
  paintSteps();
  if (["queued", "running"].includes(row.status)) {
    source = new EventSource(`/api/analyses/${aid}/stream?after=${lastSeq}`);
    let pending = null;
    source.addEventListener("log", (msg) => {
      const ev = JSON.parse(msg.data);
      if (ev.seq <= lastSeq) return;
      addLog(ev);
      if (row) { row.step = order.includes(ev.step) ? ev.step : row.step; paintSteps(); }
      if (["verdict", "gentests", "jury", "ai"].includes(ev.step) || ev.level === "error") { clearTimeout(pending); pending = setTimeout(refresh, 300); }
    });
    source.addEventListener("end", async (msg) => {
      source.close();
      await refresh();
      const st = JSON.parse(msg.data).status;
      toast(st === "done" ? `Done: ${row.verdict ? VERDICT_LABEL[row.verdict] : "finished"}` : `Analysis ${st}.`, st === "done" ? "ok" : "warn");
      loadStatus();
    });
    source.onerror = () => { /* EventSource reconnects by itself; the server resumes from Last-Event-ID */ };
  }
};

// ------------------------------------------------------------------ account (hosted / public mode)
async function signOut() {
  try { await api("/auth/logout", { method: "POST" }); } catch { /* already signed out */ }
  location.href = "/login";
}

async function accountSection() {
  const box = $("#account");
  box.hidden = false;
  $("#acct-signout").addEventListener("click", signOut);
  let me = null;
  function render() {
    const u = me.user || {}, q = me.quota || {};
    $("#acct-who").replaceChildren(
      u.avatar ? h("img", { src: u.avatar, alt: "", width: 32, height: 32, class: "avatar" }) : null,
      h("strong", {}, u.name || u.login), h("span", { class: "muted" }, `@${u.login}`),
      me.admin ? h("span", { class: "badge" }, "admin") : null);
    $("#acct-quota").replaceChildren(
      h("span", { class: "chip" }, `Analyses today: ${q.analyses_used}/${q.analyses_limit}`),
      h("span", { class: "chip" }, `Platform AI calls today: ${q.ai_used}/${q.ai_limit}`),
      h("span", { class: "chip" }, `Up to ${q.max_concurrent} at once`));
    $("#acct-platform").textContent = `(${me.platform_ai})`;
    $$('input[name="acct-ai"]').forEach(r => { r.checked = r.value === (u.ai_mode || "platform"); });
    $("#acct-provider").replaceChildren(...me.byok_providers.map(p => h("option", { value: p }, p)));
    $("#acct-keys").replaceChildren(...(me.keys.length ? me.keys.map(k => h("span", { class: "chip" },
      `${k.provider} ${k.masked}`, h("button", { "aria-label": `Remove ${k.provider} key ${k.masked}`, onclick: async () => {
        try { me = await api(`/api/me/keys/${k.id}`, { method: "DELETE" }); render(); toast("Key removed.", "ok"); } catch (e) { fail(e); }
      } }, "×"))) : [h("span", { class: "muted" }, "No personal keys yet.")]));
  }
  $$('input[name="acct-ai"]').forEach(r => r.addEventListener("change", async () => {
    try { me = await api("/api/me/ai", { method: "PUT", body: { mode: r.value } }); render(); toast("AI choice saved.", "ok"); loadStatus(); } catch (e) { fail(e); }
  }));
  $("#acct-key-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    busy(ev.submitter, async () => {
      try {
        me = await api("/api/me/keys", { method: "POST", body: { provider: $("#acct-provider").value, key: $("#acct-key").value } });
        $("#acct-key").value = ""; render(); toast("Key saved (encrypted).", "ok");
      } catch (e) { fail(e); }
    });
  });
  try { me = await api("/api/me"); render(); } catch (e) { fail(e); }
}

// ------------------------------------------------------------------ settings page
pages.settings = async () => {
  let data = null, ollamaModels = [];

  async function load() {
    try { data = await api("/api/settings"); } catch (e) { fail(e); return; }
    renderGitHub(); renderProviders(); renderRun();
  }

  // GitHub ---------------------------------------------------------------
  function renderGitHub() {
    const g = data.github, s = STATUS ? STATUS.github : {};
    const parts = [];
    if (g.source === "saved" && g.user) parts.push(h("span", { class: "chip" }, h("span", { class: "d ok" }), `Connected as @${g.user.login}`), g.saved[0] ? h("span", { class: "muted" }, `token ${g.saved[0].masked}`) : null);
    else if (g.source === "environment") parts.push(h("span", { class: "chip" }, h("span", { class: "d ok" }), "Using IRTG_GITHUB_TOKEN from the environment"));
    else parts.push(h("span", { class: "chip" }, h("span", { class: "d warn" }), "Not connected: public repositories only"));
    $("#gh-status").replaceChildren(...parts);
    $("#gh-disconnect").hidden = g.source !== "saved";
    $("#gh-cli").hidden = s.gh_cli === false;
    $("#gh-device").hidden = !s.device_flow;
  }
  $("#gh-token-form").addEventListener("submit", (ev) => {
    ev.preventDefault();
    busy(ev.submitter, async () => {
      try { const r = await api("/api/github/token", { method: "POST", body: { token: $("#gh-token").value } }); $("#gh-token").value = ""; toast(`Connected as @${r.user.login}.`, "ok"); await loadStatus(); load(); } catch (e) { fail(e); }
    });
  });
  $("#gh-cli").addEventListener("click", (ev) => busy(ev.currentTarget, async () => {
    try { const r = await api("/api/github/import-gh-cli", { method: "POST" }); toast(`Connected as @${r.user.login} using your GitHub CLI login.`, "ok"); await loadStatus(); load(); } catch (e) { fail(e); }
  }));
  $("#gh-disconnect").addEventListener("click", async () => {
    if (!await confirmDialog("Disconnect GitHub?", "The saved token is deleted from this machine. Private repositories will stop working.", "Disconnect")) return;
    try { await api("/api/github/token", { method: "DELETE" }); toast("GitHub disconnected.", "ok"); await loadStatus(); load(); } catch (e) { fail(e); }
  });
  $("#gh-device").addEventListener("click", async () => {
    try {
      const d = await api("/api/github/device/start", { method: "POST" });
      const box = $("#gh-device-box"); box.hidden = false;
      box.replaceChildren(h("div", {}, "Open ", h("a", { href: d.verification_uri, target: "_blank", rel: "noopener" }, d.verification_uri), " and enter:"), h("h2", {}, d.user_code), h("div", { class: "muted" }, "Waiting for you to approve…"));
      const timer = setInterval(async () => {
        try {
          const r = await api("/api/github/device/poll", { method: "POST" });
          if (r.connected) { clearInterval(timer); box.hidden = true; toast(`Connected as @${r.user.login}.`, "ok"); await loadStatus(); load(); }
          else if (!r.pending) { clearInterval(timer); box.hidden = true; toast(r.error || "Sign-in was not completed.", "error"); }
        } catch (e) { clearInterval(timer); fail(e); }
      }, Math.max(5, d.interval || 5) * 1000);
    } catch (e) { fail(e); }
  });

  // AI providers ---------------------------------------------------------
  function renderProviders() {
    $("#ai-enabled").checked = data.ai.enabled;
    const list = data.ai.providers;
    $("#providers").replaceChildren(...list.map((p, i) => {
      const modelInput = p.name === "ollama" && ollamaModels.length
        ? h("select", { id: `m-${p.name}` }, ...[...new Set([p.model, ...ollamaModels])].map(m => h("option", { value: m, selected: m === p.model }, m)))
        : h("input", { id: `m-${p.name}`, type: "text", value: p.model });
      const fields = [h("div", {}, h("label", { for: `m-${p.name}` }, "Model"), modelInput)];
      if (p.name !== "bedrock") fields.push(h("div", {}, h("label", { for: `u-${p.name}` }, "Base URL"), h("input", { id: `u-${p.name}`, type: "text", value: p.base_url })));
      else fields.push(h("div", {}, h("label", { for: `g-${p.name}` }, "Region"), h("input", { id: `g-${p.name}`, type: "text", value: p.region })));
      if (p.needs_key) fields.push(h("form", { class: "stack", onsubmit: (ev) => { ev.preventDefault(); addKey(p.name, ev.currentTarget); } },
        h("label", { for: `k-${p.name}` }, "Add API key"),
        h("div", { class: "row" }, h("input", { id: `k-${p.name}`, type: "password", autocomplete: "off", placeholder: "paste key" }), h("button", { class: "btn small", type: "submit" }, "Add"))));
      const status = !p.needs_key ? (p.name === "ollama" ? (ollamaModels.length ? `${ollamaModels.length} local models` : "not reachable") : "no key needed")
        : p.keys.length ? `${p.keys.length} key(s)` : "no key";
      return h("div", { class: "provider", dataset: { name: p.name } },
        h("div", { class: "provider-head" },
          h("span", { class: "badge" }, `#${i + 1}`),
          h("span", { class: "name" }, p.label, " ", h("span", { class: "muted" }, `· ${status}`)),
          h("label", { class: "switch" }, h("input", { type: "checkbox", id: `e-${p.name}`, checked: p.enabled }), h("span", {}, "Enabled")),
          h("button", { class: "btn ghost small", "aria-label": `Move ${p.label} up`, disabled: i === 0, onclick: () => move(i, -1) }, "↑"),
          h("button", { class: "btn ghost small", "aria-label": `Move ${p.label} down`, disabled: i === list.length - 1, onclick: () => move(i, 1) }, "↓"),
          h("button", { class: "btn small", onclick: (ev) => testProvider(p.name, ev.currentTarget) }, "Test")),
        h("p", { class: "hint" }, p.help),
        p.keys.length ? h("div", { class: "keylist" }, ...p.keys.map(k => h("span", { class: "chip" },
          h("span", { class: `d ${k.cooldown ? "warn" : "ok"}` }), k.masked, k.cooldown ? h("span", { class: "muted" }, ` cooling ${k.cooldown}s`) : null,
          k.env ? h("span", { class: "muted" }, " (.env)") : h("button", { "aria-label": `Remove key ${k.masked}`, onclick: () => removeKey(k.id) }, "×")))) : null,
        h("div", { class: "grid3" }, ...fields));
    }));
  }
  function collect() {
    const providers = {};
    for (const p of data.ai.providers) providers[p.name] = {
      enabled: $(`#e-${p.name}`).checked, model: $(`#m-${p.name}`).value.trim(),
      base_url: $(`#u-${p.name}`) ? $(`#u-${p.name}`).value.trim() : "", region: $(`#g-${p.name}`) ? $(`#g-${p.name}`).value.trim() : "",
    };
    return { enabled: $("#ai-enabled").checked, order: data.ai.providers.map(p => p.name), providers };
  }
  function move(i, d) {
    const cur = collect();
    data.ai.providers.forEach(p => Object.assign(p, cur.providers[p.name]));
    const arr = data.ai.providers; [arr[i], arr[i + d]] = [arr[i + d], arr[i]];
    renderProviders();
  }
  async function saveAI(quiet) {
    const r = await api("/api/settings/ai", { method: "PUT", body: collect() });
    data.ai.providers = r.providers; data.ai.enabled = $("#ai-enabled").checked;
    if (!quiet) toast("AI settings saved.", "ok");
    renderProviders(); loadStatus();
  }
  async function addKey(name, form) {
    const input = $(`#k-${name}`);
    if (!input.value.trim()) { toast("Paste a key first.", "warn"); return; }
    try { await saveAI(true); const r = await api(`/api/settings/ai/${name}/keys`, { method: "POST", body: { key: input.value.trim() } }); data.ai.providers = r.providers; toast("Key saved (encrypted).", "ok"); renderProviders(); loadStatus(); }
    catch (e) { fail(e); }
  }
  async function removeKey(id) {
    if (!await confirmDialog("Remove this key?", "It is deleted from this machine.", "Remove")) return;
    try { const r = await api(`/api/settings/ai/keys/${id}`, { method: "DELETE" }); data.ai.providers = r.providers; renderProviders(); loadStatus(); } catch (e) { fail(e); }
  }
  async function testProvider(name, btn) {
    await busy(btn, async () => {
      try {
        await saveAI(true);
        const r = await api(`/api/settings/ai/${name}/test`, { method: "POST" });
        if (r.ok) toast(`${name}: working. Answered “${r.text.slice(0, 60)}” in ${r.attempts.slice(-1)[0].seconds}s.`, "ok");
        else {
          const last = r.attempts.slice(-1)[0];
          toast(`${name}: not working (${last ? last.status : "no attempt"}).`, "error", last ? last.message.slice(0, 200) : "");
        }
        data = await api("/api/settings"); renderProviders();
      } catch (e) { fail(e); }
    });
  }
  $("#ai-save").addEventListener("click", (ev) => busy(ev.currentTarget, () => saveAI(false).catch(fail)));
  $("#ai-reset").addEventListener("click", async () => { try { await api("/api/settings/ai/reset-cooldowns", { method: "POST" }); toast("Cooldowns cleared.", "ok"); data = await api("/api/settings"); renderProviders(); } catch (e) { fail(e); } });

  // Execution -------------------------------------------------------------
  function renderRun() {
    const r = data.run;
    $("#r-mode").value = r.mode; $("#r-install-from").value = r.install_from; $("#r-install").checked = r.install_deps;
    $("#r-ai").checked = r.ai_on_complete; $("#r-gen").checked = r.gen_tests !== false; $("#r-timeout").value = r.timeout; $("#r-budget").value = r.regression_budget;
    $("#r-files").value = r.max_regression_files; $("#r-parallel").value = r.parallel;
    const d = STATUS && STATUS.docker;
    $("#docker-note").textContent = d ? (d.available ? `${d.message} available. The generic image has no project dependencies, so this suits pure-Python projects.` : d.message) : "";
  }
  $("#run-save").addEventListener("click", (ev) => busy(ev.currentTarget, async () => {
    try {
      data.run = await api("/api/settings/run", { method: "PUT", body: {
        mode: $("#r-mode").value, install_from: $("#r-install-from").value, install_deps: $("#r-install").checked,
        ai_on_complete: $("#r-ai").checked, gen_tests: $("#r-gen").checked, timeout: +$("#r-timeout").value, regression_budget: +$("#r-budget").value,
        max_regression_files: +$("#r-files").value, parallel: +$("#r-parallel").value } });
      toast("Execution settings saved.", "ok"); loadStatus();
    } catch (e) { fail(e); }
  }));
  $("#sb-test").addEventListener("click", (ev) => busy(ev.currentTarget, async () => {
    try {
      const r = await api("/api/sandbox/selftest", { method: "POST" });
      const label = { internet: "Reach the internet", write_source: "Modify the PR checkout", write_system: "Write system files",
        user: "Run as", host_home_visible: "See your home folder", docker_socket: "Control Docker", fork_bomb: "Fork bomb", secrets_in_env: "Secrets in environment" };
      const good = (v) => typeof v === "string" && /blocked|not |contained|none/.test(v);
      $("#sb-result").replaceChildren(h("div", { class: "callout ok" }, h("strong", {}, `Sandbox ${r.image} on ${r.docker}. `), "Code inside the sandbox tried to:"),
        h("table", {}, h("tbody", {}, ...Object.entries(r.checks).map(([k, v]) => h("tr", {}, h("td", {}, label[k] || k),
          h("td", { class: good(String(v)) ? "o-passed" : "o-failed" }, Array.isArray(v) ? v.join(", ") : String(v)))))));
      toast("Sandbox escape test finished.", "ok");
    } catch (e) { fail(e); }
  }));
  $("#clear-all").addEventListener("click", async () => {
    if (!await confirmDialog("Clear history?", "Every finished analysis will be deleted.", "Clear")) return;
    try { await api("/api/history", { method: "DELETE" }); toast("History cleared.", "ok"); loadStatus(); } catch (e) { fail(e); }
  });

  const st = await loadStatus();
  if (st && st.public) {
    await accountSection();
    if (!st.public.admin) { $$(".admin-only").forEach(el => { el.hidden = true; }); return; }
  }
  try { ollamaModels = (await api("/api/ai/ollama/models")).models; } catch { ollamaModels = []; }
  await load();
  if (location.hash) { const t = $(location.hash); if (t) t.scrollIntoView(); }
};

pages.rules = async () => {};

pages.security = async () => {
  let timer = null;
  async function load() {
    try {
      const q = new URLSearchParams({ status: $("#sq-status").value });
      if ($("#sq-repo").value.trim()) q.set("repo", $("#sq-repo").value.trim());
      const d = await api(`/api/security/queue?${q}`);
      const st = d.stats || {};
      $("#sq-stats").replaceChildren(...[["Open", st.open || 0, "v-inconclusive"], ["Confirmed", st.confirmed || 0, "v-contradicted"],
        ["False alarm", st.dismissed || 0, "v-verified"], ["Accepted risk", st.accepted_risk || 0, "v-unproven"], ["Fixed", st.fixed || 0, "v-verified"]]
        .map(([l, n, c], i) => {
          const value = ["open", "confirmed", "dismissed", "accepted_risk", "fixed"][i];
          return h("button", { class: `stat ${c} ${$("#sq-status").value === value ? "selected" : ""}`, title: `Show ${l.toLowerCase()}`,
            onclick: () => { $("#sq-status").value = value; load(); } }, h("b", {}, n), h("span", {}, l));
        }));
      $("#sq-list").replaceChildren(...(d.items.length ? d.items.map(r => reviewCard(r, load))
        : [empty("Nothing to review", "No findings with this status. Analyze a PR to fill the queue.")]));
    } catch (e) { fail(e); }
  }
  $("#sq-status").addEventListener("change", load);
  $("#sq-repo").addEventListener("input", () => { clearTimeout(timer); timer = setTimeout(load, 300); });
  load();
};

pages.activity = async () => {
  try {
    const [a, r] = await Promise.all([api("/api/audit?limit=200"), api("/api/requests?limit=100")]);
    const s = r.last_24h || {};
    $("#act-stats").replaceChildren(...[["Requests (24 h)", s.n || 0, ""], ["Avg ms", Math.round(s.avg_ms || 0), ""],
      ["Slowest ms", Math.round(s.max_ms || 0), "v-inconclusive"], ["Errors", s.errors || 0, "v-contradicted"], ["Audit entries", a.entries.length, "v-verified"]]
      .map(([l, n, c]) => h("div", { class: `stat ${c}` }, h("b", {}, n), h("span", {}, l))));
    const t = (ts) => new Date(ts * 1000).toLocaleString();
    $("#audit-list").replaceChildren(a.entries.length ? h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "When"), h("th", {}, "Who"), h("th", {}, "Action"), h("th", {}, "Target"), h("th", {}, "Detail"))),
      h("tbody", {}, ...a.entries.map(e => h("tr", {}, h("td", {}, t(e.ts)), h("td", {}, e.actor), h("td", {}, h("code", {}, e.action)),
        h("td", {}, e.target.match(/^[0-9a-f]{12}/) ? h("a", { href: `/a/${e.target.slice(0, 12)}` }, e.target) : e.target), h("td", { class: "muted" }, e.detail.slice(0, 200))))))
      : empty("No audit entries yet", "Actions appear here as soon as you analyze or review."));
    $("#req-list").replaceChildren(h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "When"), h("th", {}, "Request id"), h("th", {}, "Method"), h("th", {}, "Path"), h("th", {}, "Status"), h("th", {}, "ms"))),
      h("tbody", {}, ...r.recent.map(q => h("tr", {}, h("td", {}, t(q.ts)), h("td", {}, h("code", {}, q.request_id)), h("td", {}, q.method), h("td", {}, h("code", {}, q.path)),
        h("td", { class: q.status >= 400 ? "o-failed" : "o-passed" }, q.status), h("td", {}, q.ms))))));
  } catch (e) { fail(e); }
};

// ------------------------------------------------------------------ boot
function initThemeSwitch() {
  const buttons = $$("[data-theme-choice]");
  const paint = () => buttons.forEach(b => {
    const on = window.receiptsTheme && window.receiptsTheme.get() === b.dataset.themeChoice;
    b.classList.toggle("on", on); b.setAttribute("aria-checked", String(on));
  });
  buttons.forEach(b => b.addEventListener("click", () => { window.receiptsTheme.set(b.dataset.themeChoice); paint(); }));
  paint();
}

document.addEventListener("DOMContentLoaded", async () => {
  initThemeSwitch();
  const name = document.body.dataset.page;
  await loadStatus();
  if (pages[name]) pages[name]().catch(fail);
  setInterval(loadStatus, 15000);
});
