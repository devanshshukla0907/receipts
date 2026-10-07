"""Declutter the user-edited deck in place (keeps the user's slides, order and title slide).

Reads  Receipts_MidTerm_Evaluation.backup-before-declutter.pptx
Writes Receipts_MidTerm_Evaluation.pptx (or *_clean.pptx if PowerPoint has it locked).
Only the body of selected slides is redrawn; header bar, kicker, title and page number stay.
"""

from __future__ import annotations

import json
from pathlib import Path

from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Emu, Inches, Pt

HERE = Path(__file__).parent
SRC = HERE / "Receipts_MidTerm_Evaluation.backup-before-declutter.pptx"
DST = HERE / "Receipts_MidTerm_Evaluation.pptx"

NAVY = RGBColor(0x0B, 0x10, 0x20)
INK = RGBColor(0x11, 0x18, 0x27)
MUTED = RGBColor(0x5B, 0x64, 0x75)
LIGHT = RGBColor(0xF3, 0xF5, 0xF9)
LINE = RGBColor(0xDD, 0xE3, 0xEE)
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
BLUE = RGBColor(0x3B, 0x82, 0xF6)
GREEN = RGBColor(0x16, 0xA3, 0x4A)
RED = RGBColor(0xDC, 0x26, 0x26)
AMBER = RGBColor(0xD9, 0x77, 0x06)
PURPLE = RGBColor(0x93, 0x33, 0xEA)
GREY = RGBColor(0x94, 0xA3, 0xB8)

# ---------------------------------------------------------------- measured data
study = [json.loads(x) for x in (HERE.parent / "report" / "study_results.jsonl").read_text(
    encoding="utf-8").splitlines() if x.strip()]


def _b(r):
    v = r["verdict"]
    return "verified" if v in ("verified", "verified_with_warnings") else v


def _grp(label):
    rows = [r for r in study if r["label"] == label and _b(r) in ("verified", "unproven", "contradicted")]
    return {k: sum(_b(r) == k for r in rows) for k in ("verified", "unproven", "contradicted")}, len(rows)


GM, NM = _grp("merged")
GR, NR = _grp("rejected_ai")
N_MERGED = sum(r["label"] == "merged" for r in study)
N_REJ = sum(r["label"] == "rejected_ai" for r in study)

prs = Presentation(str(SRC))
W = prs.slide_width
KEEP = {"Rectangle 1", "TextBox 2", "TextBox 3"}


# ---------------------------------------------------------------- helpers
def clear(slide):
    """Remove everything except the header bar, kicker, title and the page number."""
    for sh in list(slide.shapes):
        is_page_no = sh.has_text_frame and sh.text_frame.text.strip().isdigit() and sh.top > Inches(6)
        if sh.name in KEEP or is_page_no:
            continue
        sh._element.getparent().remove(sh._element)


def set_text(slide, name, value):
    for sh in slide.shapes:
        if sh.name == name and sh.has_text_frame:
            p = sh.text_frame.paragraphs[0]
            runs = p.runs
            runs[0].text = value
            for r in runs[1:]:
                r.text = ""
            for extra in sh.text_frame.paragraphs[1:]:
                extra._p.getparent().remove(extra._p)
            if name == "TextBox 3":
                runs[0].font.size = Pt(30 if len(value) <= 52 else 26)


def rect(s, x, y, w, h, fill, line=None, shape=MSO_SHAPE.ROUNDED_RECTANGLE, radius=0.06):
    r = s.shapes.add_shape(shape, x, y, w, h)
    r.fill.solid()
    r.fill.fore_color.rgb = fill
    if line is None:
        r.line.fill.background()
    else:
        r.line.color.rgb = line
        r.line.width = Pt(1)
    r.shadow.inherit = False
    if shape == MSO_SHAPE.ROUNDED_RECTANGLE:
        r.adjustments[0] = radius
    return r


def text(s, x, y, w, h, paras, size=18, color=INK, bold=False, align=PP_ALIGN.LEFT,
         anchor=MSO_ANCHOR.TOP):
    box = s.shapes.add_textbox(x, y, w, h)
    tf = box.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = anchor
    paras = paras if isinstance(paras, list) else [paras]
    for i, para in enumerate(paras):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = align
        p.space_after = Pt(6)
        runs = para if isinstance(para, list) else [(para, {})]
        for chunk, st in runs:
            r = p.add_run()
            r.text = chunk
            r.font.name = "Segoe UI"
            r.font.size = Pt(st.get("size", size))
            r.font.bold = st.get("bold", bold)
            r.font.color.rgb = st.get("color", color)
    return box


def card(s, x, y, w, h, title, points, accent=BLUE, size=17):
    rect(s, x, y, w, h, WHITE, LINE)
    rect(s, x, y + Inches(0.12), Inches(0.08), h - Inches(0.24), accent, shape=MSO_SHAPE.RECTANGLE)
    text(s, x + Inches(0.25), y + Inches(0.12), w - Inches(0.4), Inches(0.5), title, size=19, bold=True)
    paras = [[("•  ", {"color": accent, "bold": True}), (p, {"color": MUTED})] if isinstance(p, str) else p
             for p in points]
    text(s, x + Inches(0.25), y + Inches(0.7), w - Inches(0.4), h - Inches(0.8), paras, size=size)


def banner(s, y, paras, h=1.0, size=19):
    rect(s, Inches(0.6), y, Inches(12.15), Inches(h), NAVY, radius=0.1)
    text(s, Inches(0.9), y, Inches(11.6), Inches(h), paras, size=size, color=WHITE, anchor=MSO_ANCHOR.MIDDLE)


def big(s, x, y, w, value, label, color):
    text(s, x, y, w, Inches(0.9), value, size=44, bold=True, color=color)
    text(s, x, y + Inches(0.85), w, Inches(0.7), label, size=15, color=MUTED)


def table(s, x, y, w, rows, widths, size=15, row_h=0.55, colors=None):
    t = s.shapes.add_table(len(rows), len(rows[0]), x, y, w, Inches(row_h * len(rows))).table
    for i, cw in enumerate(widths):
        t.columns[i].width = Emu(int(w * cw / sum(widths)))
    for r, row in enumerate(rows):
        t.rows[r].height = Inches(row_h)
        for c, val in enumerate(row):
            cell = t.cell(r, c)
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            cell.fill.solid()
            cell.fill.fore_color.rgb = NAVY if r == 0 else (WHITE if r % 2 else LIGHT)
            p = cell.text_frame.paragraphs[0]
            p.text = ""
            run = p.add_run()
            run.text = str(val)
            run.font.name, run.font.size, run.font.bold = "Segoe UI", Pt(size), r == 0
            run.font.color.rgb = WHITE if r == 0 else INK
            if colors and (r, c) in colors:
                run.font.color.rgb, run.font.bold = colors[(r, c)], True


def notes(s, body):
    s.notes_slide.notes_text_frame.text = body.strip()


S = prs.slides

# ---------------------------------------------------------------- 2 problem
s = S[1]
clear(s)
card(s, Inches(0.6), Inches(1.6), Inches(3.95), Inches(2.9), "AI made PRs cheap",
     ["Plausible PRs now cost ~0 to write", "Review still costs hours"], RED)
card(s, Inches(4.7), Inches(1.6), Inches(3.95), Inches(2.9), "Green CI ≠ proof",
     ["CI checks tests pass, not that they test the fix", "A test that passes either way proves nothing"], AMBER)
card(s, Inches(8.8), Inches(1.6), Inches(3.95), Inches(2.9), "We measured it",
     [f"Last 100 closed pallets/click PRs:", f"{N_MERGED + 1} merged · {N_REJ} “[rejected AI]” · 3 spam"], BLUE)
banner(s, Inches(4.9), [[("Our idea: ", {"bold": True, "color": RGBColor(0x86, 0xEF, 0xAC)}),
                         ("remove the PR's change and re-run its tests. A real fix's test must now FAIL.", {})]],
       h=1.3, size=21)
notes(s, """AI tools make a convincing PR almost free to write, but a maintainer still spends hours checking it
(curl ended its bug bounty over this; GitHub added PR-restriction settings in 2026).
CI only tells you the tests pass, not that they would have caught the bug.
Our own count on pallets/click: of the last 100 closed PRs, 30 were tagged "[rejected AI]" by the maintainers.
The idea in one line is the banner: take the change out, rerun the tests; a real fix's test must fail.""")

# ---------------------------------------------------------------- 3 RQs
s = S[2]
clear(s)
set_text(s, "TextBox 3", "Research questions")
rqs = [("RQ1 · Does it work?", GREEN,
        "Does “remove the change, re-run the PR's tests” catch bad PRs that green CI misses, without false alarms?"),
       ("RQ2 · Real PRs", BLUE,
        "Do PRs that maintainers reject as AI-generated prove their own fix less often than merged PRs?"),
       ("RQ3 · Can AI fill the gap?", PURPLE,
        "When a PR has no proving test, can an LLM write one? Does retrieval (RAG) help?")]
for i, (t, col, q) in enumerate(rqs):
    card(s, Inches(0.6 + i * 4.1), Inches(1.6), Inches(3.95), Inches(3.0), t, [[(q, {"color": INK})]], col, size=18)
banner(s, Inches(4.95), [[("One definition for all three:  ", {"bold": True}),
                          ("a test proves a change if it ", {}),
                          ("FAILS without it", {"bold": True, "color": RGBColor(0xFC, 0xA5, 0xA5)}),
                          (" and ", {}), ("PASSES with it.", {"bold": True, "color": RGBColor(0x86, 0xEF, 0xAC)})]],
       h=1.2, size=20)
notes(s, """Three questions, one idea.
RQ1 checks our measuring method on cases where we know the answer (10 controlled PRs, 9 genuine click fixes).
RQ2 uses that method on 62 real click PRs labelled by the maintainers: merged vs rejected as AI.
RQ3 asks whether an AI can produce the missing proof: our IRTG experiment (with and without retrieval) and the
live test generation now built into Receipts.
All three use the same yardstick: fail without the change, pass with it.""")

# ---------------------------------------------------------------- 4 alignment
s = S[3]
clear(s)
set_text(s, "TextBox 3", "How each question is answered")
table(s, Inches(0.6), Inches(1.6), Inches(12.15), [
    ["Question", "Method", "Data", "Metric"],
    ["RQ1 Does it work?", "Revert-and-rerun + 5 checks", "10 controlled PRs, 9 genuine fixes", "Bad PRs caught, false alarms"],
    ["RQ2 Real PRs", "Receipts on every PR", f"{len(study)} click PRs (maintainer labels)", "% Verified, % Contradicted"],
    ["RQ3 Can AI fill the gap?", "LLM writes tests, we run them", "9 real bugs × 3 setups", "% bugs with a proving test"],
], [2.6, 3.2, 3.6, 2.8], size=17, row_h=0.85)
banner(s, Inches(5.3), [[("Baselines:  ", {"bold": True}), ("RQ1 → “CI is green”    RQ3 → LLM without retrieval", {})]],
       h=0.9, size=19)
notes(s, """Read across one row: question, how we test it, on what data, and what number answers it.
The baselines are what people do today: trust green CI (RQ1) and use an LLM without extra context (RQ3).""")

# ---------------------------------------------------------------- 5 method
s = S[4]
clear(s)
set_text(s, "TextBox 3", "Method: three copies of the code, five checks")
for i, (name, what, col) in enumerate([("base", "code before the PR", GREY),
                                       ("head", "the PR as submitted", BLUE),
                                       ("reverted", "PR tests, change removed", RED)]):
    x = Inches(0.6 + i * 2.75)
    rect(s, x, Inches(1.6), Inches(2.55), Inches(1.35), WHITE, col)
    text(s, x + Inches(0.2), Inches(1.7), Inches(2.2), Inches(0.5), name, size=22, bold=True, color=col)
    text(s, x + Inches(0.2), Inches(2.25), Inches(2.2), Inches(0.6), what, size=15, color=MUTED)
checks = [("C1 Gate", "PR tests must fail on reverted, pass on head", GREEN),
          ("C2 Regression", "old tests that passed must still pass", RED),
          ("C3 Weakening", "no deleted / skipped / weaker tests", AMBER),
          ("C4 Imports", "every new import must exist", PURPLE),
          ("C6 Security", "no eval, shell=True, secrets, verify=False…", BLUE)]
for i, (n, d, col) in enumerate(checks):
    y = Inches(3.25 + i * 0.62)
    rect(s, Inches(0.6), y, Inches(0.09), Inches(0.48), col, shape=MSO_SHAPE.RECTANGLE)
    text(s, Inches(0.8), y, Inches(2.2), Inches(0.5), n, size=17, bold=True)
    text(s, Inches(2.9), y, Inches(5.4), Inches(0.5), d, size=16, color=MUTED)
rect(s, Inches(8.85), Inches(1.6), Inches(3.9), Inches(4.8), NAVY, radius=0.05)
text(s, Inches(9.1), Inches(1.75), Inches(3.5), Inches(0.5), "Verdict (fixed rules)", size=18, bold=True, color=WHITE)
for i, (lab, why, col) in enumerate([("Verified", "a PR test proves the fix", GREEN),
                                     ("Unproven", "no test proves it", PURPLE),
                                     ("Contradicted", "something broke", RED),
                                     ("Inconclusive", "our setup failed", AMBER)]):
    y = Inches(2.45 + i * 0.95)
    text(s, Inches(9.1), y, Inches(3.5), Inches(0.45), lab, size=19, bold=True, color=col)
    text(s, Inches(9.1), y + Inches(0.42), Inches(3.5), Inches(0.4), why, size=14, color=GREY)
notes(s, """We make three copies of the repository with git worktrees: before the PR, the PR, and the PR with its code
change taken out (tests kept). Five checks run on them. Fixed rules, not AI, turn the results into one verdict.
If no PR test proves the fix, Receipts now also asks the AI to write tests and runs them the same way (RQ3).
Inconclusive is checked before Contradicted, so our own environment problems are never blamed on the author.""")

# ---------------------------------------------------------------- 6 architecture
s = S[5]
clear(s)
cols = [("You use it via", BLUE, ["Web app (FastAPI)", "CLI · GitHub Action", "REST API"]),
        ("Receipts core", GREEN, ["git worktrees + pytest", "Checks C1–C6", "Rule-based verdict"]),
        ("Platform", AMBER, ["Public + private GitHub", "Job queue, saved logs", "Encrypted keys"]),
        ("AI layer", PURPLE, ["Writes + runs missing tests", "Explains + rates quality /10", "Ollama → Gemini → Bedrock"])]
for i, (t, col, pts) in enumerate(cols):
    card(s, Inches(0.6 + i * 3.08), Inches(1.6), Inches(2.95), Inches(2.9), t, pts, col, size=16)
rect(s, Inches(0.6), Inches(4.8), Inches(12.15), Inches(1.75), LIGHT)
text(s, Inches(0.85), Inches(4.9), Inches(11), Inches(0.4), "Pipeline for one PR", size=17, bold=True)
flow = ["Fetch PR", "Clone", "Diff", "Checks", "Verdict", "AI tests", "Explain"]
for i, step in enumerate(flow):
    x = Inches(0.85 + i * 1.7)
    b = rect(s, x, Inches(5.45), Inches(1.45), Inches(0.75), WHITE, LINE, radius=0.15)
    tf = b.text_frame
    p = tf.paragraphs[0]
    p.alignment = PP_ALIGN.CENTER
    r = p.add_run()
    r.text = step
    r.font.size, r.font.bold, r.font.color.rgb, r.font.name = Pt(15), True, INK, "Segoe UI"
    if i < len(flow) - 1:
        a = s.shapes.add_shape(MSO_SHAPE.RIGHT_ARROW, x + Inches(1.48), Inches(5.72), Inches(0.2), Inches(0.22))
        a.fill.solid()
        a.fill.fore_color.rgb = BLUE
        a.line.fill.background()
notes(s, """Left to right: how a user reaches it, the deterministic core, the platform, and the AI layer.
The verdict is decided before any AI is called. AI only writes extra tests (which we then run) and explains the result.
If every AI provider fails (Bedrock hit its daily quota during testing), the analysis still completes.
Every step is logged and the full report downloads as one HTML file.""")

# ---------------------------------------------------------------- 7 data
s = S[6]
clear(s)
set_text(s, "TextBox 3", "Data and setup")
table(s, Inches(0.6), Inches(1.6), Inches(12.15), [
    ["Dataset", "Size", "Who decides the right answer", "For"],
    ["D1 Controlled PRs", "10", "Built by us: 5 bad, 5 good", "RQ1"],
    ["D2 Genuine click fixes", "9", "Merged upstream + bug reproduced", "RQ1, RQ3"],
    ["D3 Labelled click PRs", str(len(study)), f"Maintainers: {N_MERGED} merged, {N_REJ} rejected-AI", "RQ2"],
], [3.3, 1.2, 5.6, 2.0], size=17, row_h=0.8)
banner(s, Inches(5.1), [[("Setup:  ", {"bold": True}),
                         ("Python 3.13 · pytest · 300 s per run · Ollama qwen2.5:7b locally · Bedrock Qwen3-Coder for RQ3", {})]],
       h=1.0, size=17)
notes(s, """D1 has a known answer because we built it. D2 are real bug fixes, so any alarm on them is a false alarm.
D3 is the real-world test: 62 recent pallets/click PRs, and the label is what the maintainers actually did.
Spam PRs were excluded for safety, because local mode runs the PR's code.""")

# ---------------------------------------------------------------- 8 metrics
s = S[7]
clear(s)
for i, (t, col, pts) in enumerate([
        ("RQ1", GREEN, ["Bad PRs caught", "False alarms on good PRs"]),
        ("RQ2", BLUE, ["% Verified (own test proves fix)", "% Contradicted (broke something)"]),
        ("RQ3", PURPLE, ["% bugs with an AI test that proves the fix", "Compile rate · cost"])]):
    card(s, Inches(0.6 + i * 4.1), Inches(1.6), Inches(3.95), Inches(2.7), t, pts, col, size=18)
banner(s, Inches(4.7), [[("Every number comes from running tests, ", {"bold": True}),
                         ("not from human labels or AI scores.", {})]], h=1.1, size=20)
notes(s, """Each RQ has one or two numbers. Detection without false alarms (RQ1); how often each group proves or breaks
(RQ2, with Fisher's exact test for significance); how often the AI writes a test that really catches the bug (RQ3).""")

# ---------------------------------------------------------------- 10 real PRs -> RQ2
s = S[9]
clear(s)
set_text(s, "TextBox 2", f"RESULTS · {len(study)} REAL PALLETS/CLICK PRS")
set_text(s, "TextBox 3", "RQ2 · Rejected-AI PRs prove their fix as often")
data = CategoryChartData()
data.categories = ["Verified", "Unproven", "Contradicted"]
data.add_series(f"Merged (n={NM})", [GM[k] / NM for k in ("verified", "unproven", "contradicted")])
data.add_series(f"Rejected AI (n={NR})", [GR[k] / NR for k in ("verified", "unproven", "contradicted")])
ch = s.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, Inches(0.5), Inches(1.5), Inches(7.4), Inches(4.9), data).chart
ch.has_legend = True
ch.legend.position = XL_LEGEND_POSITION.BOTTOM
ch.legend.include_in_layout = False
ch.legend.font.size = Pt(14)
ch.font.name, ch.font.size = "Segoe UI", Pt(14)
va = ch.value_axis
va.maximum_scale, va.minimum_scale, va.major_unit = 1.0, 0, 0.25
va.tick_labels.number_format, va.tick_labels.number_format_is_linked = "0%", False
va.major_gridlines.format.line.color.rgb = LINE
plot = ch.plots[0]
plot.gap_width = 60
plot.has_data_labels = True
plot.data_labels.number_format, plot.data_labels.number_format_is_linked = "0%", False
plot.data_labels.position = XL_LABEL_POSITION.OUTSIDE_END
plot.data_labels.font.size, plot.data_labels.font.bold = Pt(14), True
for ser, col in zip(plot.series, [GREEN, RED], strict=False):
    ser.format.fill.solid()
    ser.format.fill.fore_color.rgb = col
big(s, Inches(8.3), Inches(1.6), Inches(4.4), f"{GR['verified'] / NR:.0%} = {GM['verified'] / NM:.0%}",
    "Verified: rejected-AI vs merged", GREEN)
big(s, Inches(8.3), Inches(3.2), Inches(4.4), f"{GR['contradicted']} vs {GM['contradicted']}",
    "PRs that broke something (p = 0.25, not significant)", RED)
big(s, Inches(8.3), Inches(4.8), Inches(4.4), "9/9", "genuine fixes Verified (0 false alarms, RQ1)", BLUE)
notes(s, f"""Code-changing PRs only ({NM} merged, {NR} rejected-AI; docs/test-only PRs excluded).
Rejected-AI PRs were Verified as often as merged ones ({GR['verified']}/{NR} vs {GM['verified']}/{NM}).
Only rejected-AI PRs broke something ({GR['contradicted']} vs {GM['contradicted']}), but with these sample sizes that could be chance (Fisher p = 0.25).
Meaning: maintainers mostly reject AI PRs for review load and policy, not because the code fails. So the useful
thing to give them is fast, objective evidence per PR, not a ban.
Unproven merged PRs are mostly refactors, which should not change behaviour.""")

# ---------------------------------------------------------------- 12 RQ3
s = S[11]
for sh in list(s.shapes):
    if sh.name in ("Table 8", "TextBox 9"):
        sh._element.getparent().remove(sh._element)
set_text(s, "TextBox 2", "RESULTS · AI-WRITTEN TESTS")
set_text(s, "TextBox 3", "RQ3 · AI wrote a proving test for 3 of 9 bugs")
card(s, Inches(6.6), Inches(1.5), Inches(6.15), Inches(2.35), "Research run (IRTG, 9 real bugs)",
     ["LLM alone: 3/9 bugs caught", "+ retrieval: 3/9 · + history: 2/9 → RAG did not help"], PURPLE, size=16)
card(s, Inches(6.6), Inches(4.05), Inches(6.15), Inches(2.35), "Live in Receipts now",
     ["Demo PR without tests: 1 of 3 AI tests proved the fix", "Real click refactor: 0 of 3 → reported honestly"], BLUE, size=16)
notes(s, """Chart: share of the 9 real bugs where the AI wrote at least one test that fails before and passes after the fix.
Run 2 (after fixing our harness): LLM only 33%, with code retrieval 33%, with code + history 22%.
So retrieval did not help on this data; 9 bugs is too few to claim more.
Receipts now uses this live: when a PR proves nothing, the AI writes tests and we run them with and without the
change. They are shown separately and never change the verdict, because the PR author did not write them.""")

# ---------------------------------------------------------------- 13 interpretation
s = S[12]
clear(s)
set_text(s, "TextBox 3", "What we can conclude")
card(s, Inches(0.6), Inches(1.6), Inches(3.95), Inches(3.3), "RQ1 · Yes", ["Caught 5/5 bad PRs (CI: 2/5)", "0 false alarms on 9 real fixes"], GREEN)
card(s, Inches(4.7), Inches(1.6), Inches(3.95), Inches(3.3), "RQ2 · No difference", ["Verified 71% vs 71%", "“Rejected as AI” ≠ “broken”"], BLUE)
card(s, Inches(8.8), Inches(1.6), Inches(3.95), Inches(3.3), "RQ3 · Partly", ["AI proves ~1 in 3 bugs", "Retrieval gave no gain"], PURPLE)
banner(s, Inches(5.25), [[("Takeaway: ", {"bold": True}),
                          ("judge the evidence, not the author. Running it is cheap, fair and needs no AI.", {})]],
       h=1.1, size=20)
notes(s, """RQ1 supported. RQ2: our hypothesis that AI PRs prove their fix less often was NOT supported; that is a finding:
maintainers reject them for other reasons, so evidence helps them accept the good ones quickly.
RQ3 partly: the AI can help, but only for about a third of bugs, and retrieval did not improve it.""")

# ---------------------------------------------------------------- 14 limitations
s = S[13]
clear(s)
table(s, Inches(0.6), Inches(1.6), Inches(12.15), [
    ["Limitation", "What we do about it"],
    ["One repository (click), small samples", "Next: more repos, SWE-bench Lite (300)"],
    ["“Rejected AI” is a policy label", "We measure evidence, never authorship"],
    ["C2 only runs related tests (300 s budget)", "Uncovered files are reported, not hidden"],
    ["Local mode runs PR code", "Static-only and Docker modes; spam excluded"],
    ["AI tests / explanations can be wrong", "Always run; never change the verdict"],
], [6.0, 6.1], size=17, row_h=0.78)
notes(s, """Biggest limits: one repository and moderate sample sizes, so no strong statistical claims.
Failures we hit and fixed: tests hanging on stdin, a slow stress suite timing out C2, Bedrock's daily quota (fell back
to local Ollama), and an AI answer that printed 'N/10' instead of a score (now computed from its own table).""")

# ---------------------------------------------------------------- 15 conclusion
s = S[14]
for sh in s.shapes:
    if not sh.has_text_frame:
        continue
    t = sh.text_frame.text
    if t.strip() == "17":
        sh.text_frame.paragraphs[0].runs[0].text = "15"
    repl = {
        "• C1–C4 checks": ["Checks C1–C6 + fixed rules", "Web app, CLI, GitHub Action", "AI writes & runs missing tests"],
        "• C5: issue": ["Issue → reproduction test", "More languages (JS, Go)", "GitHub App"],
        "• SWE-bench Lite": ["More repos, 300+ PRs", "Measure review time saved"],
    }
    for key, pts in repl.items():
        if t.startswith(key):
            paras = sh.text_frame.paragraphs
            for extra in paras[1:]:
                extra._p.getparent().remove(extra._p)
            first = paras[0]
            runs = first.runs
            runs[0].text = "• "
            runs[1].text = pts[0] if len(runs) > 1 else ""
            for r in runs[2:]:
                r.text = ""
            for ptxt in pts[1:]:
                np = sh.text_frame.add_paragraph()
                r0 = np.add_run()
                r0.text = "• "
                r0.font.size, r0.font.bold, r0.font.color.rgb = runs[0].font.size, True, runs[0].font.color.rgb
                r1 = np.add_run()
                r1.text = ptxt
                r1.font.size, r1.font.color.rgb = runs[1].font.size, runs[1].font.color.rgb
                r1.font.name = runs[1].font.name
                np.space_after = first.space_after

try:
    prs.save(str(DST))
    print("saved", DST)
except PermissionError:
    alt = HERE / "Receipts_MidTerm_Evaluation_clean.pptx"
    prs.save(str(alt))
    print("LOCKED; saved", alt)
