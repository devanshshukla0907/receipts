"""Shareable exports: one self-contained HTML file and a plain-text log.

The HTML report has no external assets (inline CSS, no JavaScript), so it can be
emailed, attached to an issue, or opened offline. All PR-controlled text is
HTML-escaped; the AI explanation is markdown rendered with raw HTML disabled.
"""

from __future__ import annotations

import html
import time
from typing import Any

from markdown_it import MarkdownIt

from irtg.receipts.models import Verdict

_MD = MarkdownIt("commonmark", {"html": False}).enable("table")
E = html.escape
COLORS = {"verified": "#16a34a", "verified_with_warnings": "#d97706", "unproven": "#9333ea",
          "contradicted": "#dc2626", "inconclusive": "#ca8a04", "not_applicable": "#64748b"}


def _ts(t: float | None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t)) if t else ""


def log_text(row: dict[str, Any], events: list[dict[str, Any]]) -> str:
    head = [f"Receipts analysis {row['id']}", f"Target: {row['repo']}"
            + (f" #{row['pr_number']}" if row.get("pr_number") else ""),
            f"Title: {row.get('title', '')}", f"Status: {row['status']}  Verdict: {row.get('verdict')}",
            f"Started: {_ts(row['created_at'])}  Finished: {_ts(row.get('finished_at'))}", "-" * 72]
    body = [f"{_ts(e['ts'])}  {e['level']:5}  {e['step']:10}  {e['message']}" for e in events]
    return "\n".join(head + body) + "\n"


def _where(it: dict[str, Any]) -> str:
    text = E(f"{it.get('path') or ''}{':' + str(it['line']) if it.get('line') else ''}")
    return f'<a href="{E(it["link"])}"><code>{text}</code></a>' if it.get("link") else f"<code>{text}</code>"


def _security_html(ev: dict[str, Any]) -> list[str]:
    """Security risks grouped by category; each one shows the code it points at."""
    if not ev.get("total"):
        return []
    out = [f"<h2>Security risks by category</h2><p><span class='badge'>{ev['total']} risk(s): "
           f"{ev['errors']} blocking, {ev['warnings']} to review</span></p>"
           "<table><tr><th>Category</th><th>Blocking</th><th>To review</th></tr>"]
    out += [f"<tr><td><a href='#cat-{E(g['key'])}'>{E(g['label'])}</a></td><td>{g['errors']}</td>"
            f"<td>{g['warnings']}</td></tr>" for g in ev["categories"]]
    out.append("</table>")
    for g in ev["categories"]:
        out.append(f"<h3 id='cat-{E(g['key'])}'>{E(g['label'])} ({g['count']})</h3>"
                   f"<p class='muted'>{E(g['description'])}</p>")
        for it in g["items"]:
            sev = "<span class='bad'>BLOCKING</span>" if it["severity"] == "error" else "<b>review</b>"
            tags = " ".join(f"<code>{E(c)}</code>" for c in it["codes"]) + (f" {E(it['cwe'])}" if it["cwe"] else "")
            out.append(f"<div class='risk'><p>{sev} {_where(it)} {tags}<br>{E(it['message'])}</p>")
            if it["snippet"]:
                rows = "\n".join(
                    f"<span class='{'hit' if s['hit'] else ''}'>{s['n']:>4}{'&gt;' if s['hit'] else ' '} "
                    f"{E(s['code'])}</span>" for s in it["snippet"])
                out.append(f"<pre class='code'>{rows}</pre>")
            if it["trace"]:
                steps = " → ".join(f"line {t['line']}: <code>{E(t['code'].strip())}</code> ({E(t['note'])})"
                                   for t in it["trace"])
                out.append(f"<p><b>Data flow:</b> {steps}</p>")
            if it.get("also"):
                out.append("<p class='muted'>Also flagged: " + "; ".join(E(a) for a in it["also"]) + "</p>")
            if it["fix"]:
                out.append(f"<p><b>Fix:</b> {E(it['fix'])}</p>")
            out.append("</div>")
    return out


def report_html(row: dict[str, Any], events: list[dict[str, Any]]) -> str:
    rep = row.get("report") or {}
    v = rep.get("verdict")
    label = Verdict(v).label if v else row["status"]
    gen = (row.get("meta") or {}).get("generated") or {}
    ai = row.get("ai") or {}
    out = [f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Receipts: {E(label)} · {E(row.get('title') or row['repo'])}</title><style>
body{{font:15px/1.55 system-ui,Segoe UI,sans-serif;max-width:980px;margin:30px auto;padding:0 18px;color:#111827}}
h1{{font-size:24px;margin:0}} h2{{font-size:18px;border-bottom:2px solid #3b82f6;padding-bottom:3px;margin-top:28px}}
.v{{border-left:6px solid {COLORS.get(v, '#64748b')};background:#f8fafc;padding:14px 18px;border-radius:8px}}
.v b.l{{font-size:22px;color:{COLORS.get(v, '#64748b')}}} table{{border-collapse:collapse;width:100%;font-size:13.5px}}
th{{background:#0b1020;color:#fff;text-align:left;padding:6px}} td{{border-bottom:1px solid #e2e8f0;padding:6px;vertical-align:top}}
code,pre{{font-family:Consolas,monospace;font-size:12.5px}} pre{{background:#0b1020;color:#e2e8f0;padding:12px;border-radius:8px;overflow:auto;white-space:pre-wrap}}
.muted{{color:#64748b}} .ok{{color:#15803d;font-weight:700}} .bad{{color:#dc2626;font-weight:700}}
.badge{{display:inline-block;padding:2px 9px;border-radius:9px;background:#eef2ff;font-weight:700}}
.risk{{border-left:4px solid #d97706;padding:2px 12px;margin:10px 0}} pre.code .hit{{background:#7f1d1d;color:#fff;display:inline-block;min-width:100%}}
</style></head><body>
<div class="muted">Receipts report · analysis {E(row['id'])} · generated {_ts(time.time())}</div>
<h1>{E(row.get('title') or row['repo'])}</h1>
<p class="muted">{E(row['repo'])}{(' #' + str(row['pr_number'])) if row.get('pr_number') else ''} ·
{E(row.get('author') or '')} · {E(row.get('url') or '')}</p>"""]
    if rep:
        out.append(f"""<div class="v"><b class="l">{E(label)}</b> <span class="muted">rule {rep['rule']['rule']} ·
decided from executed tests, not AI</span><p><b>Why:</b> {E(rep['rule']['reason'])}</p></div>""")
        if ai.get("quality") is not None:
            out.append(f'<p><span class="badge">AI code-quality rating: {ai["quality"]:g}/10</span></p>')
        out.append("<h2>Checks</h2><table><tr><th>Check</th><th>Result</th><th>Summary</th></tr>")
        for c in rep.get("checks", []):
            out.append(f"<tr><td>{E(c['check_id'])} {E(c['name'])}</td><td>{E(c['status'])}</td>"
                       f"<td>{E(c['summary'])}</td></tr>")
        out.append("</table>")
        for c in rep.get("checks", []):
            if not c.get("findings") and not any((c.get("outcomes") or {}).values()):
                continue
            out.append(f"<h3>{E(c['check_id'])} evidence</h3><ul>")
            for f in c.get("findings", []):
                where = f" ({E(f['path'])}{':' + str(f['line']) if f.get('line') else ''})" if f.get("path") else ""
                out.append(f"<li><b>{E(f['code'])}</b> {E(f['message'])}{where}"
                           + (f"<br><code>{E(f['detail'][:300])}</code>" if f.get("detail") else "") + "</li>")
            for lbl, outs in (c.get("outcomes") or {}).items():
                for o in outs:
                    out.append(f"<li>on <b>{E(lbl)}</b>: <code>{E(o['node_id'])}</code> → {E(o['outcome'])}"
                               + (f" <span class='muted'>{E(o.get('message', '')[:200])}</span>" if o.get("message") else "") + "</li>")
            out.append("</ul>")
    if gen:
        out.append(f"<h2>AI-written tests (run by Receipts)</h2><p>{E(gen.get('summary', ''))}</p>"
                   f"<p class='muted'>Model: {E(str(gen.get('provider')))} / {E(str(gen.get('model')))}. "
                   "These tests were written by the AI, not by the PR author, and do not change the verdict.</p>")
        if gen.get("tests"):
            out.append("<table><tr><th>Test</th><th>With change</th><th>Without change</th><th>Meaning</th></tr>")
            for t in gen["tests"]:
                out.append(f"<tr><td><code>{E(t['node_id'])}</code></td><td>{E(t['head'])}</td>"
                           f"<td>{E(t['reverted'])}</td><td>{E(t['meaning'])}</td></tr>")
            out.append("</table>")
        if gen.get("code"):
            out.append(f"<pre>{E(gen['code'])}</pre>")
    out += _security_html(row.get("security") or ((row.get("meta") or {}).get("intel") or {}).get("evidence") or {})
    risk = (row.get("meta") or {}).get("intel") or {}
    decision = (row.get("meta") or {}).get("decision") or {}
    if risk:
        out.append(f"<h2>Security audit</h2><p><span class='badge'>Risk {risk['score']}/100 · {E(risk['level'])}</span>"
                   + (f" &nbsp; Moderator: <b>{E(decision['decision'])}</b> by {E(decision['by'])}"
                      f" {E(decision.get('note', ''))}" if decision else "") + "</p><table><tr><th>Finding</th>"
                   "<th>Where</th><th>Risk</th><th>Real incident it resembles</th><th>Fix</th></tr>")
        for it in risk.get("items", []):
            inc = "; ".join(f"{i['title']}" for i in it.get("incidents", []))
            out.append(f"<tr><td><b>{E(it['code'])}</b> {E(it['message'])}</td><td><code>{E(str(it.get('path') or ''))}"
                       f":{it.get('line') or ''}</code></td><td>{it['points']}</td><td>{E(inc)}</td>"
                       f"<td>{E(it.get('fix') or '')}</td></tr>")
        out.append("</table>")
    jury = (row.get("meta") or {}).get("jury") or {}
    if jury.get("items"):
        c = jury.get("cost", {})
        out.append(f"<h2>Security jury</h2><p>{E(jury.get('summary', ''))}</p>"
                   f"<p class='muted'>Jurors: {E(', '.join(jury.get('jurors') or []))} · foreman: "
                   f"{E(str(jury.get('foreman')))} · {c.get('calls', 0)} call(s) vs {c.get('naive_calls', 0)} naive · "
                   f"{c.get('saved_pct', 0)}% less compute</p>"
                   "<table><tr><th>Finding</th><th>Where</th><th>Decision</th><th>By</th><th>Reason</th><th>Fix</th></tr>")
        for it in jury["items"]:
            out.append(f"<tr><td><b>{E(it['code'])}</b><br>{E(it['message'])}</td>"
                       f"<td><code>{E(str(it.get('path') or ''))}:{it.get('line') or ''}</code></td>"
                       f"<td>{E(it['final'])}</td><td>{E(it['decided_by'])}</td><td>{E(it.get('reason', ''))}</td>"
                       f"<td>{E(it.get('fix', ''))}</td></tr>")
        out.append("</table>")
    if ai.get("text"):
        out.append(f"<h2>AI explanation <span class='muted' style='font-size:13px'>({E(str(ai.get('provider')))} · "
                   f"{E(str(ai.get('model')))} · does not change the verdict)</span></h2>{_MD.render(ai['text'])}")
    out.append(f"<h2>Full log</h2><pre>{E(log_text(row, events))}</pre></body></html>")
    return "\n".join(out)
