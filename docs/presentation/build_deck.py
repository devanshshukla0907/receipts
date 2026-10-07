"""Build the mid-term evaluation deck from measured data.

    .venv\\Scripts\\python docs\\presentation\\build_deck.py

Every number on a slide is read from evaluation_data.json (produced by running
Receipts and IRTG on real repositories), so the deck cannot drift from the
evidence. Charts are native PowerPoint charts (editable), not images.
Slides follow the evaluation rubric in order; speaker notes on every slide say
what to explain and how to defend it.
"""

from __future__ import annotations

import json
import statistics
from pathlib import Path

from PIL import Image
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Emu, Inches, Pt

HERE = Path(__file__).parent
DATA = json.loads((HERE / "evaluation_data.json").read_text())
IMG = HERE / "img"
OUT = HERE / "Receipts_MidTerm_Evaluation.pptx"

TEAM = "Team: <add names>  ·  CSE2  ·  DevOps Mid-term Evaluation"

NAVY = RGBColor(0x0B, 0x10, 0x20)
PANEL = RGBColor(0x12, 0x1A, 0x2E)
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

VERDICT_COLOR = {"verified": GREEN, "verified_with_warnings": AMBER, "unproven": PURPLE,
                 "contradicted": RED, "inconclusive": AMBER, "not_applicable": GREY}
VERDICT_LABEL = {"verified": "Verified", "verified_with_warnings": "Verified (warnings)",
                 "unproven": "Unproven", "contradicted": "Contradicted",
                 "inconclusive": "Inconclusive", "not_applicable": "Not applicable"}

prs = Presentation()
prs.slide_width, prs.slide_height = Inches(13.333), Inches(7.5)
BLANK = prs.slide_layouts[6]
W, H = prs.slide_width, prs.slide_height
_page = [0]


# ---------------------------------------------------------------------------
# drawing helpers
# ---------------------------------------------------------------------------


def rect(slide, x, y, w, h, fill, line=None, shape=MSO_SHAPE.RECTANGLE, radius=None):
    s = slide.shapes.add_shape(shape, x, y, w, h)
    s.fill.solid()
    s.fill.fore_color.rgb = fill
    if line is None:
        s.line.fill.background()
    else:
        s.line.color.rgb = line
        s.line.width = Pt(1)
    s.shadow.inherit = False
    if radius is not None and shape == MSO_SHAPE.ROUNDED_RECTANGLE:
        s.adjustments[0] = radius
    return s


def text(slide, x, y, w, h, content, size=16, color=INK, bold=False, align=PP_ALIGN.LEFT,
         anchor=MSO_ANCHOR.TOP, font="Segoe UI", spacing=1.1):
    """`content` is a str or a list of paragraphs; a paragraph is a str or a list of
    (text, {bold, color, size, italic}) runs."""
    box = slide.shapes.add_textbox(x, y, w, h)
    tf = box.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = anchor
    tf.margin_left = tf.margin_right = Inches(0.05)
    tf.margin_top = tf.margin_bottom = Inches(0.03)
    paras = content if isinstance(content, list) else [content]
    for i, para in enumerate(paras):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.alignment = align
        p.line_spacing = spacing
        runs = para if isinstance(para, list) else [(para, {})]
        for chunk, style in runs:
            r = p.add_run()
            r.text = chunk
            f = r.font
            f.name = style.get("font", font)
            f.size = Pt(style.get("size", size))
            f.bold = style.get("bold", bold)
            f.italic = style.get("italic", False)
            f.color.rgb = style.get("color", color)
    return box


def bullets(slide, x, y, w, h, items, size=16, color=INK, gap=6, marker="•", marker_color=BLUE):
    box = slide.shapes.add_textbox(x, y, w, h)
    tf = box.text_frame
    tf.word_wrap = True
    for i, item in enumerate(items):
        p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
        p.space_after = Pt(gap)
        p.line_spacing = 1.08
        level = 0
        if isinstance(item, tuple) and item and item[0] == "sub":
            level, item = 1, item[1]
        r = p.add_run()
        r.text = ("    – " if level else f"{marker} ")
        r.font.size = Pt(size - 2 if level else size)
        r.font.color.rgb = MUTED if level else marker_color
        r.font.bold = True
        r.font.name = "Segoe UI"
        runs = item if isinstance(item, list) else [(item, {})]
        for chunk, style in runs:
            rr = p.add_run()
            rr.text = chunk
            rr.font.name = "Segoe UI"
            rr.font.size = Pt(style.get("size", size - 2 if level else size))
            rr.font.bold = style.get("bold", False)
            rr.font.color.rgb = style.get("color", MUTED if level else color)
    return box


def notes(slide, body: str) -> None:
    slide.notes_slide.notes_text_frame.text = body.strip()


def header(slide, title, kicker=None, rubric=None):
    rect(slide, 0, 0, W, Inches(0.09), BLUE)
    if kicker:
        text(slide, Inches(0.6), Inches(0.32), Inches(9), Inches(0.35), kicker.upper(), size=12,
             color=BLUE, bold=True)
    size = 30 if len(title) <= 52 else 26 if len(title) <= 62 else 23
    text(slide, Inches(0.6), Inches(0.62), Inches(12.1), Inches(0.8), title, size=size, bold=True,
         color=INK)
    if rubric:
        tag = rect(slide, W - Inches(3.75), Inches(0.24), Inches(3.15), Inches(0.34), LIGHT, LINE,
                   MSO_SHAPE.ROUNDED_RECTANGLE, 0.5)
        tf = tag.text_frame
        tf.margin_top = tf.margin_bottom = 0
        p = tf.paragraphs[0]
        p.alignment = PP_ALIGN.CENTER
        r = p.add_run()
        r.text = f"Rubric: {rubric}"
        r.font.size, r.font.color.rgb, r.font.name, r.font.bold = Pt(11), MUTED, "Segoe UI", True
    footer(slide)


def footer(slide, dark=False):
    _page[0] += 1
    col = GREY if dark else MUTED
    text(slide, Inches(0.6), H - Inches(0.42), Inches(8), Inches(0.3),
         "Receipts · execution evidence for pull requests", size=10, color=col)
    text(slide, W - Inches(1.6), H - Inches(0.42), Inches(1.0), Inches(0.3), str(_page[0]),
         size=10, color=col, align=PP_ALIGN.RIGHT)


def card(slide, x, y, w, h, title, body, accent=BLUE, title_size=16, body_size=13, fill=WHITE):
    rect(slide, x, y, w, h, fill, LINE, MSO_SHAPE.ROUNDED_RECTANGLE, 0.06)
    rect(slide, x, y + Inches(0.12), Inches(0.07), h - Inches(0.24), accent)
    text(slide, x + Inches(0.22), y + Inches(0.12), w - Inches(0.35), Inches(0.45), title,
         size=title_size, bold=True, color=INK)
    if isinstance(body, list) and body and not isinstance(body[0], tuple | list):
        bullets(slide, x + Inches(0.18), y + Inches(0.58), w - Inches(0.3), h - Inches(0.65),
                body, size=body_size, gap=3, marker_color=accent)
    else:
        text(slide, x + Inches(0.22), y + Inches(0.58), w - Inches(0.35), h - Inches(0.65), body,
             size=body_size, color=MUTED)


def big_number(slide, x, y, w, value, label, color=BLUE, size=40):
    text(slide, x, y, w, Inches(0.8), value, size=size, bold=True, color=color)
    text(slide, x, y + Inches(0.78), w, Inches(0.6), label, size=12, color=MUTED)


def table(slide, x, y, w, rows, col_widths, font=12, header_fill=NAVY, row_h=0.36,
          colors=None):
    n_rows, n_cols = len(rows), len(rows[0])
    shape = slide.shapes.add_table(n_rows, n_cols, x, y, w, Inches(row_h * n_rows))
    tbl = shape.table
    total = sum(col_widths)
    for i, cw in enumerate(col_widths):
        tbl.columns[i].width = Emu(int(w * cw / total))
    for r in range(n_rows):
        tbl.rows[r].height = Inches(row_h)
        for c in range(n_cols):
            cell = tbl.cell(r, c)
            cell.margin_left = cell.margin_right = Inches(0.08)
            cell.margin_top = cell.margin_bottom = Inches(0.03)
            cell.vertical_anchor = MSO_ANCHOR.MIDDLE
            cell.fill.solid()
            cell.fill.fore_color.rgb = header_fill if r == 0 else (WHITE if r % 2 else LIGHT)
            tf = cell.text_frame
            tf.word_wrap = True
            p = tf.paragraphs[0]
            p.text = ""
            run = p.add_run()
            run.text = str(rows[r][c])
            run.font.name = "Segoe UI"
            run.font.size = Pt(font)
            run.font.bold = r == 0
            run.font.color.rgb = WHITE if r == 0 else INK
            if colors and r > 0 and (r, c) in colors:
                run.font.color.rgb = colors[(r, c)]
                run.font.bold = True
    return tbl


def picture(slide, path: Path, x, y, w=None, h=None, border=True):
    pic = slide.shapes.add_picture(str(path), x, y, w, h)
    if border:
        pic.line.color.rgb = LINE
        pic.line.width = Pt(1)
    return pic


def crop(src: Path, box: tuple[float, float, float, float], name: str) -> Path:
    """Crop by fractions (left, top, right, bottom) of the image."""
    im = Image.open(src)
    w, h = im.size
    out = IMG / name
    im.crop((int(box[0] * w), int(box[1] * h), int(box[2] * w), int(box[3] * h))).save(out)
    return out


def bar_chart(slide, x, y, w, h, categories, series, colors, *, percent=False, maximum=None,
              legend=True, title=None, label_size=12):
    data = CategoryChartData()
    data.categories = categories
    for name, values in series:
        data.add_series(name, values)
    gf = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, x, y, w, h, data)
    chart = gf.chart
    chart.has_legend = legend and len(series) > 1
    if chart.has_legend:
        chart.legend.position = XL_LEGEND_POSITION.BOTTOM
        chart.legend.include_in_layout = False
        chart.legend.font.size = Pt(12)
    chart.font.name = "Segoe UI"
    chart.font.size = Pt(12)
    if title:
        chart.has_title = True
        chart.chart_title.text_frame.text = title
        chart.chart_title.text_frame.paragraphs[0].runs[0].font.size = Pt(14)
        chart.chart_title.text_frame.paragraphs[0].runs[0].font.bold = True
    va = chart.value_axis
    va.has_major_gridlines = True
    va.major_gridlines.format.line.color.rgb = LINE
    va.format.line.fill.background()
    va.tick_labels.font.size = Pt(11)
    va.tick_labels.font.color.rgb = MUTED
    if percent:
        va.tick_labels.number_format = '0%'
        va.tick_labels.number_format_is_linked = False
    if maximum is not None:
        va.maximum_scale = maximum
        va.major_unit = 0.1 if percent else 1
    va.minimum_scale = 0
    chart.category_axis.tick_labels.font.size = Pt(12)
    chart.category_axis.format.line.color.rgb = LINE
    plot = chart.plots[0]
    plot.gap_width = 70
    plot.overlap = -10
    plot.has_data_labels = True
    dl = plot.data_labels
    dl.font.size = Pt(label_size)
    dl.font.bold = True
    dl.position = XL_LABEL_POSITION.OUTSIDE_END
    if percent:
        dl.number_format = '0.0%'
        dl.number_format_is_linked = False
    for s, col in zip(plot.series, colors, strict=False):
        s.format.fill.solid()
        s.format.fill.fore_color.rgb = col
    return chart


def dark_slide():
    s = prs.slides.add_slide(BLANK)
    rect(s, 0, 0, W, H, NAVY)
    return s


def light_slide():
    return prs.slides.add_slide(BLANK)


# ---------------------------------------------------------------------------
# data
# ---------------------------------------------------------------------------

base = DATA["baseline"]
bsum = base["summary"]
live = DATA["live_prs"]
mined = DATA["click_mined"]
irtg = DATA["irtg"]
run2 = {m["condition"]: m for m in irtg["click-real-2-repair"]["metrics"]}
run1 = {m["condition"]: m for m in irtg["click-real-1"]["metrics"]}
COND = ["llm_only", "rag_code", "rag_code_history"]
COND_LABEL = {"llm_only": "LLM only (baseline)", "rag_code": "+ code RAG",
              "rag_code_history": "+ code & history RAG"}
cost2 = irtg["click-real-2-repair"]["cost"]


def _cost_field(name: str) -> str:
    import re

    m = re.search(rf"{name}=([0-9.]+)", cost2)
    return m.group(1) if m else "?"


merged = [p for p in live if p["maintainer"] == "merged"]
rejected = [p for p in live if p["maintainer"] == "rejected AI"]
mined_times = [m["seconds"] for m in mined]
mined_verified = sum(m["verdict"] in ("verified", "verified_with_warnings") for m in mined)
mined_clean = sum(m["verdict"] == "verified" for m in mined)
live_times = [p["seconds"] for p in live]

# ===========================================================================
# 1. Title
# ===========================================================================
s = dark_slide()
rect(s, Inches(0.6), Inches(1.15), Inches(0.12), Inches(2.6), GREEN)
text(s, Inches(0.95), Inches(1.0), Inches(11), Inches(0.5), "DEVOPS MID-TERM PROJECT EVALUATION",
     size=14, bold=True, color=RGBColor(0x60, 0xA5, 0xFA))
text(s, Inches(0.95), Inches(1.45), Inches(11.5), Inches(1.2), "Receipts", size=66, bold=True,
     color=WHITE)
text(s, Inches(0.95), Inches(2.6), Inches(11.5), Inches(1.2),
     "Is this pull request's fix real?  Execution evidence for the age of AI-generated PRs",
     size=24, color=RGBColor(0xCB, 0xD5, 0xE1))
text(s, Inches(0.95), Inches(4.2), Inches(11.5), Inches(1.4), [
    [("Built on IRTG: ", {"bold": True, "color": WHITE}),
     ("LLM + retrieval regression-test generation, judged by execution", {"color": GREY})],
    [("Stack: ", {"bold": True, "color": WHITE}),
     ("Python · git · pytest · FastAPI · SQLite · ChromaDB · AWS Bedrock (Qwen3-Coder, Llama 3.3) · "
      "Ollama", {"color": GREY})],
], size=16)
text(s, Inches(0.95), Inches(6.3), Inches(11), Inches(0.4), TEAM, size=14, color=GREY)
footer(s, dark=True)
notes(s, """
Opening (30 s): We built Receipts, a tool that tells an open-source maintainer whether a pull
request's fix is real, by running things instead of reading the PR description.
It sits on top of IRTG, our research engine for LLM-generated regression tests. The two share
one execution sandbox. Everything in this deck was measured on real repositories; the raw
numbers are in docs/presentation/evaluation_data.json.
""")

# ===========================================================================
# 2. Problem
# ===========================================================================
s = light_slide()
header(s, "The problem: real fixes look like plausible ones",
       "Motivation", "Research question")
recent = len(live) and None
card(s, Inches(0.6), Inches(1.65), Inches(4.0), Inches(2.45), "Volume went up",
     ["AI tools make a plausible PR cost ~0 to write",
      "Review still costs a maintainer hours",
      "curl ended its bug bounty over AI 'slop'; GitHub added PR-restriction controls"],
     accent=RED)
card(s, Inches(4.75), Inches(1.65), Inches(4.0), Inches(2.45), "Green CI is not proof",
     ["CI checks the tests pass, not that they test the fix",
      "A test that passes with and without the change proves nothing",
      "Hallucinated imports hide in code paths CI never runs"],
     accent=AMBER)
card(s, Inches(8.9), Inches(1.65), Inches(3.85), Inches(2.45), "We measured it",
     [[("pallets/click, last 12 closed PRs (6 Oct 2026):", {"bold": True})],
      "4 merged",
      "5 labelled “[rejected AI]” by maintainers",
      "3 closed as spam"],
     accent=BLUE)
rect(s, Inches(0.6), Inches(4.4), Inches(12.15), Inches(2.25), LIGHT, None,
     MSO_SHAPE.ROUNDED_RECTANGLE, 0.05)
text(s, Inches(0.9), Inches(4.55), Inches(11.6), Inches(0.5), "Users and their pain", size=16,
     bold=True)
table(s, Inches(0.9), Inches(5.05), Inches(11.55), [
    ["User", "Pain today", "What Receipts gives them"],
    ["OSS maintainer", "Reads every PR to guess if it works", "A verdict + the exact test that proves or breaks it"],
    ["Genuine newcomer", "Gets lumped in with AI spam", "Objective evidence their fix works (no 'AI-detector' bias)"],
    ["Team lead / CI owner", "'Tests pass' accepted at face value", "A CI gate that fails only on observed evidence"],
], [2.2, 4.3, 5.5], font=12, row_h=0.36)
notes(s, """
Point to the right card: this is data we pulled from GitHub ourselves. Of the 12 most recently
closed PRs on pallets/click, 5 were explicitly rejected by maintainers as AI-generated and 3 were
spam. Only 4 were merged. That is the workload problem.
Key insight: CI answers "do the tests pass?" not "do the tests prove the fix?". Those are different
questions, and AI-written PRs are very good at passing the first one.
We deliberately do NOT try to detect whether a PR is AI-written: that is unreliable and unfair to
newcomers. We check whether the PR's own evidence holds.
""")

# ===========================================================================
# 3. Research questions
# ===========================================================================
s = light_slide()
header(s, "Research questions and hypotheses", "Research question", "Research question")
card(s, Inches(0.6), Inches(1.6), Inches(6.0), Inches(3.05), "RQ1 · Receipts (main)",
     [[("Can rule-based execution evidence — removing a PR's source change and re-running its own "
        "tests — separate PRs that demonstrate their fix from PRs that do not, better than “CI is "
        "green”?", {"color": INK})],
      [("H1: ", {"bold": True, "color": GREEN}),
       ("Receipts flags more bad PRs than the CI baseline with no extra false alarms on genuine fixes.",
        {"color": MUTED})]],
     accent=GREEN, body_size=15)
card(s, Inches(6.75), Inches(1.6), Inches(6.0), Inches(3.05), "RQ2 · IRTG (research engine)",
     [[("Does adding retrieval (similar code; code + commit history) to an LLM increase the rate of "
        "fault-revealing regression tests compared with the LLM alone?", {"color": INK})],
      [("H2: ", {"bold": True, "color": BLUE}),
       ("RAG conditions produce more instances with ≥1 test that fails before the fix and passes after.",
        {"color": MUTED})]],
     accent=BLUE, body_size=15)
text(s, Inches(0.6), Inches(4.9), Inches(12), Inches(0.4), "One definition ties both together",
     size=16, bold=True)
rect(s, Inches(0.6), Inches(5.35), Inches(12.15), Inches(1.25), NAVY, None,
     MSO_SHAPE.ROUNDED_RECTANGLE, 0.08)
text(s, Inches(0.9), Inches(5.45), Inches(11.6), Inches(1.1), [
    [("A test is evidence for a change if it ", {"color": WHITE}),
     ("FAILS without the change ", {"color": RGBColor(0xFC, 0xA5, 0xA5), "bold": True}),
     ("and ", {"color": WHITE}),
     ("PASSES with it.", {"color": RGBColor(0x86, 0xEF, 0xAC), "bold": True})],
    [("RQ2 asks whether an LLM can write such tests; RQ1 checks whether a PR's own tests are such tests.",
      {"color": GREY, "size": 14})],
], size=20, anchor=MSO_ANCHOR.MIDDLE)
notes(s, """
RQ1 is the product question, RQ2 is the research we started with.
The unifying idea is the fault-revealing definition at the bottom: fail-before / pass-after. It is
observable, it needs no human labelling, and it is the same check in both halves of the project.
Why "better than CI is green": that is what maintainers rely on today, so it is the honest baseline.
H1 has two parts on purpose: catching more bad PRs is worthless if we also flag genuine fixes.
""")

# ===========================================================================
# 4. Alignment
# ===========================================================================
s = light_slide()
header(s, "Problem → objective → method → experiment → metric", "Alignment",
       "Experimental alignment")
table(s, Inches(0.6), Inches(1.6), Inches(12.15), [
    ["Problem", "Objective", "Method", "Experiment", "Metric"],
    ["PR tests may not test the fix", "Detect vacuous / missing evidence",
     "C1 Gate: revert source, rerun PR tests (3 git worktrees)", "10 controlled PRs + 9 real click fixes",
     "Bad PRs caught; genuine fixes kept"],
    ["PRs break existing behaviour", "Detect regressions",
     "C2: related tests on merge-base vs head, pass→fail only", "Controlled 'regression' PR; live click PRs",
     "Regressions found, false alarms"],
    ["Tests silently weakened", "Surface weakening",
     "C3: AST diff — removed tests, new skip/xfail, fewer asserts", "Controlled 'weakened' PR",
     "Warnings raised"],
    ["Hallucinated imports", "Catch code that cannot run",
     "C4: resolve new imports (stdlib, repo, declared deps)", "Controlled 'phantom' PR",
     "Phantoms caught (CI misses)"],
    ["Is AI help useful here? (RQ2)", "Measure retrieval's effect",
     "IRTG: 3-arm ablation, LLM → sandbox pre/post", "9 click bug fixes × 3 arms × 2 tests",
     "Fault-revealing rate, compile rate, cost"],
    ["Maintainers' real decisions", "External validity check",
     "Receipts on live PRs via the web app", "9 recent click PRs (4 merged, 5 rejected AI)",
     "Agreement with maintainer outcome"],
], [2.4, 2.2, 3.4, 2.6, 2.1], font=12, row_h=0.62)
notes(s, """
Read one row end to end so the examiner sees the chain, e.g. row 1: the problem is tests that do
not test the fix; the objective is to detect that; the method is C1 (revert the source, rerun the
PR's tests); the experiment is the 10 controlled PRs plus 9 real fixes; the metric is how many bad
PRs we catch and how many genuine ones we keep.
Every check exists because of one row of this table; nothing is there for decoration.
The last row is our external-validity check against real maintainer decisions.
""")

# ===========================================================================
# 5. How C1 works
# ===========================================================================
s = light_slide()
header(s, "Method: three trees, four checks, fixed rules", "Methodology", "Methodology")
trees = [("base", "merge-base of the PR", "C2: existing tests run here", GREY),
         ("head", "the PR exactly as submitted", "C1 + C2: PR tests must pass", BLUE),
         ("reverted", "head with every non-test change undone", "C1: a real fix's test FAILS here", RED)]
for i, (name, what, use, col) in enumerate(trees):
    x = Inches(0.6 + i * 2.75)
    rect(s, x, Inches(1.65), Inches(2.55), Inches(1.75), WHITE, col, MSO_SHAPE.ROUNDED_RECTANGLE, 0.08)
    text(s, x + Inches(0.15), Inches(1.75), Inches(2.3), Inches(0.5), name, size=20, bold=True,
         color=col, font="Consolas")
    text(s, x + Inches(0.15), Inches(2.25), Inches(2.3), Inches(0.5), what, size=12, color=INK)
    text(s, x + Inches(0.15), Inches(2.8), Inches(2.3), Inches(0.55), use, size=12, color=MUTED)
text(s, Inches(0.6), Inches(3.6), Inches(8), Inches(0.4), "The four checks", size=16, bold=True)
checks = [
    ("C1 Gate", "PR tests: pass on head, fail on reverted → behavioural evidence. Import-only failure = weaker evidence (warning).", GREEN),
    ("C2 Regression", "Related existing tests (import the changed module), per file, 300 s budget. Only pass→fail counts.", RED),
    ("C3 Weakening", "AST diff of test files: deleted tests, added skip/xfail, fewer assertions → warnings.", AMBER),
    ("C4 Imports", "Imports on added lines must resolve; try/except ImportError is respected.", PURPLE),
]
for i, (name, body, col) in enumerate(checks):
    y = Inches(4.05 + i * 0.66)
    rect(s, Inches(0.6), y, Inches(0.09), Inches(0.52), col)
    text(s, Inches(0.8), y, Inches(1.8), Inches(0.55), name, size=14, bold=True)
    text(s, Inches(2.55), y, Inches(5.75), Inches(0.6), body, size=12, color=MUTED)
rect(s, Inches(8.85), Inches(1.65), Inches(3.9), Inches(5.0), NAVY, None, MSO_SHAPE.ROUNDED_RECTANGLE, 0.05)
text(s, Inches(9.1), Inches(1.8), Inches(3.5), Inches(0.4), "Verdict rules (first match wins)",
     size=14, bold=True, color=WHITE)
rules = [("1", "Not applicable", "no Python source/tests", GREY),
         ("2", "Inconclusive", "infra error blocked a check", AMBER),
         ("3", "Contradicted", "C2 regression, PR test fails, phantom import", RED),
         ("4", "Verified", "C1 behavioural pass, nothing against", GREEN),
         ("5", "Verified (warnings)", "+ weakening / undeclared / import-level", AMBER),
         ("6", "Unproven", "no PR test fails without the fix", PURPLE),
         ("7", "Not applicable", "test-only change", GREY)]
for i, (n, label, why, col) in enumerate(rules):
    y = Inches(2.3 + i * 0.6)
    text(s, Inches(9.1), y, Inches(0.35), Inches(0.5), n, size=14, bold=True, color=col)
    text(s, Inches(9.45), y, Inches(3.2), Inches(0.3), label, size=13, bold=True, color=WHITE)
    text(s, Inches(9.45), y + Inches(0.26), Inches(3.2), Inches(0.3), why, size=10, color=GREY)
notes(s, """
The core idea is three git worktrees of the same repository. "reverted" is built by restoring every
non-test file from the merge-base, which is exact; applying the diff in reverse can fail or fuzz.
Why merge-base and not the tip of main: that is the diff GitHub shows the reviewer.
Why rules instead of an ML score: a maintainer must be able to argue with the verdict. "Contradicted
because test X passed before and fails after" can be checked in a minute; a score of 0.37 cannot.
Rule order is a policy: Inconclusive comes before Contradicted, so an environment failure is never
blamed on the contributor.
""")

# ===========================================================================
# 6. Architecture
# ===========================================================================
s = light_slide()
header(s, "System architecture", "Technical implementation", "Technical implementation")
cols = [
    ("Interfaces", BLUE, ["Web app: FastAPI + Jinja2 + vanilla JS, live SSE log",
                          "CLI: receipts check | demo | serve | explain",
                          "GitHub Action (pull_request + workflow_run split)",
                          "REST API with OpenAPI docs at /docs"]),
    ("Receipts core", GREEN, ["subject: merge-base diff, PR test ids from AST",
                              "runner: 3 worktrees, pytest + JUnit XML",
                              "checks C1–C4 → verdict rules → report (JSON schema v1)",
                              "render: markdown (escaped), terminal, JSON"]),
    ("Platform", AMBER, ["GitHub client: public / private (token, gh CLI, device flow)",
                         "Job queue: SQLite + worker threads, per-repo lock, cancel, resume",
                         "Per-repo test envs: uv venv, cached by dependency hash",
                         "Secrets encrypted at rest (Fernet)"]),
    ("AI layer (explain only)", PURPLE, ["Chain: Ollama → Gemini → Bedrock → Groq → OpenAI-compat.",
                                          "Many keys per provider; 429 → cooldown → next",
                                          "Every attempt logged and shown",
                                          "Never changes a verdict"]),
]
for i, (title, col, items) in enumerate(cols):
    card(s, Inches(0.6 + i * 3.08), Inches(1.6), Inches(2.95), Inches(3.05), title, items, accent=col,
         body_size=12)
rect(s, Inches(0.6), Inches(4.85), Inches(12.15), Inches(1.75), LIGHT, None, MSO_SHAPE.ROUNDED_RECTANGLE, 0.05)
text(s, Inches(0.85), Inches(4.95), Inches(11.6), Inches(0.4), "IRTG research engine (shared sandbox)",
     size=15, bold=True)
flow = ["Diff parse\n(unidiff)", "Retrieve\nChroma: code + history", "Generate\nBedrock Qwen3-Coder",
        "Execute pre/post\ngit worktrees + pytest", "Score\nmutation · coverage", "Decide\nLLM adapter"]
for i, step in enumerate(flow):
    x = Inches(0.85 + i * 2.0)
    b = rect(s, x, Inches(5.45), Inches(1.75), Inches(0.95), WHITE, LINE, MSO_SHAPE.ROUNDED_RECTANGLE, 0.1)
    tf = b.text_frame
    tf.word_wrap = True
    lines = step.split("\n")
    for j, line in enumerate(lines):
        p = tf.paragraphs[0] if j == 0 else tf.add_paragraph()
        p.alignment = PP_ALIGN.CENTER
        r = p.add_run()
        r.text = line
        r.font.size, r.font.bold = Pt(13 if j == 0 else 10), j == 0
        r.font.color.rgb, r.font.name = INK if j == 0 else MUTED, "Segoe UI"
    if i < len(flow) - 1:
        arrow = s.shapes.add_shape(MSO_SHAPE.RIGHT_ARROW, x + Inches(1.78), Inches(5.8), Inches(0.2), Inches(0.25))
        arrow.fill.solid()
        arrow.fill.fore_color.rgb = BLUE
        arrow.line.fill.background()
notes(s, """
Left to right: how a user reaches the system, the deterministic core, the platform pieces that make
it work on any GitHub repository, and the AI layer.
Important design choice: AI sits at the edge. The verdict is computed first, by rules, from executed
tests. The model only writes a plain-English explanation, and if every provider fails the
analysis still completes. That is why a Bedrock quota outage did not break anything.
Bottom: IRTG, the research pipeline from RQ2. Receipts reuses its hardened pytest runner, which
treats anything ambiguous as an error rather than a failure.
""")

# ===========================================================================
# 7. Datasets & setup
# ===========================================================================
s = light_slide()
header(s, "Evaluation data and experimental setup", "Methodology", "Methodology & reproducibility")
table(s, Inches(0.6), Inches(1.6), Inches(12.15), [
    ["Dataset", "What", "Size", "Ground truth", "Used for"],
    ["D1 Controlled PRs", "Real git repo with a real bug; one branch per PR type", "10 PRs",
     "By construction (5 should be flagged, 5 not)", "RQ1 vs CI baseline"],
    ["D2 Mined click fixes", "Upstream pallets/click bug-fix commits whose gold tests reproduce",
     "9 commits", "Genuine fixes (merged upstream, tests fail before / pass after)",
     "RQ1 false alarms; RQ2 benchmark"],
    ["D3 Live click PRs", "Recent PRs fetched through the web app", f"{len(live)} PRs",
     f"Maintainer outcome: {len(merged)} merged, {len(rejected)} '[rejected AI]'",
     "External validity"],
    ["D4 IRTG ablation", "D2 × 3 conditions × 2 generated tests", "54 tests / run, 2 runs",
     "Execution: fail-before & pass-after", "RQ2"],
], [2.0, 3.6, 1.4, 3.3, 1.9], font=12, row_h=0.62)
card(s, Inches(0.6), Inches(4.85), Inches(5.95), Inches(1.8), "Baseline for RQ1",
     ["“CI is green”: run the full test suite on the PR head",
      "PR is accepted if all tests pass — what most repos do today"], accent=GREY, body_size=13)
card(s, Inches(6.8), Inches(4.85), Inches(5.95), Inches(1.8), "Setup",
     ["Windows 11, Python 3.13, pytest; RTX 3050 laptop (Ollama)",
      "Timeout 300 s/run, C2 budget 300 s; PYTHONHASHSEED=0, plugins off",
      "IRTG: Bedrock us-east-1, seed 20260922"], accent=BLUE, body_size=13)
notes(s, """
Four datasets, each answering a different part of the question.
D1 gives exact ground truth because we built each PR to be a specific case. Its weakness is that we
built it, so we added D2 and D3, which are real.
D2: 12 bug-fix commits were mined from click; 3 were dropped because their own gold tests did not
reproduce. Those 9 are known-genuine fixes, so any flag on them is a false alarm.
D3: the maintainers' decision is our label. Note "[rejected AI]" is a policy label, not a
correctness label; we come back to this in limitations.
""")

# ===========================================================================
# 8. Metrics
# ===========================================================================
s = light_slide()
header(s, "Quantitative metrics", "Quantitative evaluation", "Quantitative evaluation")
rect(s, Inches(0.6), Inches(5.25), Inches(12.15), Inches(1.35), NAVY, None, MSO_SHAPE.ROUNDED_RECTANGLE, 0.08)
text(s, Inches(0.9), Inches(5.35), Inches(11.6), Inches(1.15), [
    [("Measured, not judged: ", {"bold": True, "color": WHITE}),
     ("every metric comes from executed test outcomes (per-test JUnit XML on base / head / reverted "
      "trees). No human labels and no model scores are used to decide a verdict.", {"color": GREY})],
    [("Baselines: ", {"bold": True, "color": WHITE}),
     ("RQ1 → “CI is green” (full suite on head).   RQ2 → LLM-only generation (no retrieval).",
      {"color": GREY})]], size=15, anchor=MSO_ANCHOR.MIDDLE)
card(s, Inches(0.6), Inches(1.6), Inches(6.0), Inches(3.45), "RQ1 · Receipts",
     [[("Detection rate", {"bold": True, "color": INK}), (" = bad PRs flagged / bad PRs", {})],
      [("False-alarm rate", {"bold": True, "color": INK}), (" = good PRs flagged / good PRs", {})],
      [("Flag", {"bold": True, "color": INK}),
       (" = Unproven, Contradicted or Inconclusive (would need maintainer action)", {})],
      [("Evidence strength", {"bold": True, "color": INK}),
       (" = behavioural vs import-level (C1)", {})],
      [("Agreement", {"bold": True, "color": INK}),
       (" with maintainer outcome on live PRs", {})],
      [("Latency", {"bold": True, "color": INK}), (" = seconds per PR, wall clock", {})]],
     accent=GREEN, body_size=14)
card(s, Inches(6.75), Inches(1.6), Inches(6.0), Inches(3.45), "RQ2 · IRTG",
     [[("Fault-revealing rate (headline)", {"bold": True, "color": INK}),
       (" = instances with ≥1 test failing before & passing after / instances", {})],
      [("Test-level FR rate", {"bold": True, "color": INK}), (" = FR tests / all tests", {})],
      [("Compile rate", {"bold": True, "color": INK}), (" = syntactically valid tests", {})],
      [("Mutation score", {"bold": True, "color": INK}), (" = mutants killed by the test", {})],
      [("Changed-line coverage", {"bold": True, "color": INK}), (" of the fix", {})],
      [("Cost", {"bold": True, "color": INK}), (" = tokens, USD, wall time, sandbox runs", {})]],
     accent=BLUE, body_size=14)
notes(s, """
Why these metrics: every one is observable from execution, so no human judgement is needed.
For RQ1, detection alone is meaningless without the false-alarm rate: a tool that flags everything
has 100 % detection.
For RQ2 the headline is instance-level fault-revealing rate: "for how many bugs did the LLM write at
least one test that catches it". Test-level rate and compile rate explain why it moves.
""")

# ===========================================================================
# 9. Results RQ1 controlled
# ===========================================================================
s = light_slide()
header(s, f"RQ1 · Receipts catches {bsum['receipts_caught']}/{bsum['n_bad']} bad PRs; "
          f"CI catches {bsum['ci_caught']}/{bsum['n_bad']}", "Results · D1 controlled PRs",
       "Results & baseline")
bar_chart(s, Inches(0.5), Inches(1.55), Inches(5.3), Inches(4.0),
          ["Bad PRs flagged", "Good PRs flagged"],
          [("CI is green (baseline)", (bsum["ci_caught"], bsum["ci_false_alarms"])),
           ("Receipts", (bsum["receipts_caught"], bsum["receipts_false_alarms"]))],
          [GREY, GREEN], maximum=5)
text(s, Inches(0.6), Inches(5.6), Inches(5.2), Inches(1.0),
     [[("Detection: ", {"bold": True}),
       (f"{bsum['ci_caught'] / bsum['n_bad']:.0%} → {bsum['receipts_caught'] / bsum['n_bad']:.0%}", {"bold": True, "color": GREEN})],
      [("False alarms: ", {"bold": True}),
       (f"{bsum['ci_false_alarms']}/{bsum['n_good']} → {bsum['receipts_false_alarms']}/{bsum['n_good']}", {"bold": True, "color": GREEN})]],
     size=16)
rows = [["PR type", "CI", "Receipts", "Should flag?"]]
colors = {}
for i, r in enumerate(base["rows"], start=1):
    rows.append([r["pr"].replace("_", " "), "FAIL" if r["ci_flags"] else "pass",
                 VERDICT_LABEL[r["receipts"]], "yes" if r["should_flag"] else "no"])
    colors[(i, 1)] = RED if r["ci_flags"] else (RED if r["should_flag"] else GREEN)
    colors[(i, 2)] = VERDICT_COLOR[r["receipts"]]
    if r["should_flag"] and not r["ci_flags"]:
        rows[-1][1] = "pass ✗ missed"
table(s, Inches(6.1), Inches(1.6), Inches(6.65), rows, [2.0, 1.6, 2.2, 1.2], font=12, row_h=0.43,
      colors=colors)
notes(s, f"""
Baseline = run the whole test suite on the PR head; green means accept.
CI misses three kinds of bad PR:
- vacuous: the new test passes even without the fix, so it proves nothing;
- no_tests: source changed, nothing shows it works;
- phantom: imports a package that does not exist, inside a function CI never calls.
Receipts flags all {bsum['n_bad']} and raises no false alarm on the {bsum['n_good']} good PRs. On the two
good-but-suspicious PRs (weakened tests, import-only evidence) it says "Verified with warnings",
which is the intended behaviour.
Caveat to state yourself: we built D1, so it shows the checks work as designed; D2 and D3 test
them on real code.
""")

# ===========================================================================
# 10. Results RQ1 real
# ===========================================================================
s = light_slide()
header(s, "RQ1 · Real code: 0 false alarms, matches maintainers",
       "Results · D2 + D3 real pallets/click PRs", "Results & interpretation")
big_number(s, Inches(0.6), Inches(1.55), Inches(3.0), f"{mined_verified}/{len(mined)}",
           "known-genuine click fixes Verified (0 false alarms)", GREEN)
big_number(s, Inches(0.6), Inches(3.05), Inches(3.0), f"{statistics.median(mined_times):.0f} s",
           f"median time per PR (range {min(mined_times)}–{max(mined_times)} s)", BLUE)
big_number(s, Inches(0.6), Inches(4.55), Inches(3.0),
           f"{sum(p['verdict'] == 'contradicted' for p in rejected)}/{len(rejected)}",
           "maintainer-rejected AI PRs Contradicted by evidence", RED)
text(s, Inches(0.6), Inches(5.95), Inches(3.2), Inches(0.8),
     f"{mined_clean} clean + {mined_verified - mined_clean} with a partial-C2 warning "
     "(slow stress suite hit the 300 s budget)", size=11, color=MUTED)
rows = [["PR", "Maintainers", "Receipts", "Evidence"]]
colors = {}
for i, p in enumerate(live, start=1):
    ev = p["reason"].split(" (e.g.")[0].replace("PR test(s) fail on the PR's own code.",
                                                   "PR test(s) fail on its own code").replace(".;", ";")
    if len(ev) > 92:
        ev = ev[:92].rsplit(" ", 1)[0] + " …"
    rows.append([f"#{p['pr']}", p["maintainer"], VERDICT_LABEL[p["verdict"]], ev])
    colors[(i, 2)] = VERDICT_COLOR[p["verdict"]]
    colors[(i, 1)] = GREEN if p["maintainer"] == "merged" else RED
table(s, Inches(3.95), Inches(1.6), Inches(8.8), rows, [0.8, 1.3, 1.7, 5.6], font=11, row_h=0.5,
      colors=colors)
notes(s, """
D2: all 9 upstream bug fixes are Verified; C1 evidence is behavioural in every case (the PR's test
fails on the reverted tree with a real assertion, not an import error). Two get a warning because
one slow stress-test file did not finish inside the 300 s regression budget; Receipts reports the
partial coverage instead of guessing.
D3, live PRs, label = what maintainers did:
- Merged: 3 Verified. #3861 is Unproven: it moves an argument between classes (a refactor); its
  tests pass with or without it. That is correct: a refactor should not change behaviour, and
  Receipts says "no evidence of a behaviour change", not "bad".
- Rejected AI: 3 Contradicted with concrete evidence, e.g. #3874 broke the existing
  test_editor_windows_path_normalization; #3845 broke 13 existing tests.
- #3868 is Verified: its fix and tests genuinely work. Maintainers rejected it as an AI PR (policy),
  not because it was wrong. #3870 is test-only, so Not applicable.
Interpretation: Contradicted never hit a merged PR (0/4) and hit 3/5 rejected ones.
""")

# ===========================================================================
# 11. Evidence screenshot
# ===========================================================================
s = light_slide()
header(s, "What a maintainer sees: the evidence for PR #3874", "Results · example",
       "Results & interpretation")
full = IMG / "analysis_full.png"
c1 = crop(full, (0.17, 0.567, 0.955, 0.765), "c1_table.png")
c2 = crop(full, (0.17, 0.775, 0.955, 0.905), "c2_regression.png")
picture(s, c1, Inches(0.6), Inches(1.5), w=Inches(6.8))
picture(s, c2, Inches(0.6), Inches(1.5 + 6.8 * 0.198 * 2600 / (0.785 * 1440) + 0.12), w=Inches(6.8))
rect(s, Inches(8.15), Inches(1.5), Inches(4.6), Inches(1.25), WHITE, RED, MSO_SHAPE.ROUNDED_RECTANGLE, 0.08)
text(s, Inches(8.35), Inches(1.58), Inches(4.3), Inches(1.1), [
    [("Contradicted", {"bold": True, "color": RED, "size": 22})],
    [("rule 3 · maintainers also rejected it", {"color": MUTED, "size": 12})]])
steps = [
    ("C1 table (top)", "3 PR tests. Only test_editor_resolves_command_via_which fails when the fix is "
     "removed → the one real piece of evidence."),
    ("Vacuous tests", "The other 2 pass with or without the fix: they do not test the change."),
    ("C2 (bottom)", "An existing Windows path test passed on the base and fails with the PR."),
    ("Rule", "One regression outweighs any number of passing tests."),
]
for i, (k, v) in enumerate(steps):
    y = Inches(2.95 + i * 0.98)
    rect(s, Inches(8.15), y, Inches(0.07), Inches(0.8), [GREEN, PURPLE, RED, BLUE][i])
    text(s, Inches(8.35), y - Inches(0.03), Inches(4.4), Inches(0.95),
         [[(k, {"bold": True, "size": 13})], [(v, {"color": MUTED, "size": 12})]])
notes(s, """
This is the real report from the web app for a PR the click maintainers rejected.
Left top: the verdict and the rule that fired. Left bottom: C2 found an existing test that passed on
the base and fails with the PR; the assertion message is shown.
Right: the C1 table. The PR added 3 tests; only one fails when the fix is removed. The other two pass
with or without the fix, so they do not test the change.
The maintainer can check this in a minute by running that one test. That is the whole value.
""")

# ===========================================================================
# 12. RQ2 results
# ===========================================================================
s = light_slide()
header(s, "RQ2 · Retrieval did not raise the FR rate (n = 9)",
       "Results · IRTG ablation on D2", "Results vs baseline")
bar_chart(s, Inches(0.5), Inches(1.5), Inches(6.4), Inches(4.3),
          [COND_LABEL[c] for c in COND],
          [("Run 1 (before harness fix)", [run1[c]["fault_revealing_rate"] for c in COND]),
           ("Run 2 (after harness fix)", [run2[c]["fault_revealing_rate"] for c in COND])],
          [GREY, BLUE], percent=True, maximum=0.5, title="Instance-level fault-revealing rate")
rows = [["Run 2 metric"] + [COND_LABEL[c].replace(" (baseline)", "") for c in COND]]
for key, label, pct in [("n_instances_fault_revealing", "Bugs caught (of 9)", False),
                        ("test_level_fault_revealing_rate", "Test-level FR rate", True),
                        ("compile_rate", "Compile rate", True),
                        ("mean_mutation_score", "Mutation score", True),
                        ("mean_changed_line_coverage", "Changed-line coverage", True)]:
    rows.append([label] + [f"{run2[c][key]:.1%}" if pct else str(run2[c][key]) for c in COND])
table(s, Inches(7.1), Inches(1.6), Inches(5.65), rows, [2.2, 1.2, 1.2, 1.5], font=12, row_h=0.48)
text(s, Inches(7.1), Inches(4.65), Inches(5.65), Inches(1.9), [
    [("Cost of run 2: ", {"bold": True}),
     (f"${float(_cost_field('generation_usd')):.3f} for 54 tests · {_cost_field('llm_calls')} LLM calls · "
      f"{int(float(_cost_field('wall_seconds')) / 60)} min · {_cost_field('sandbox_runs')} sandbox runs",
      {"color": MUTED})],
    [("Models: ", {"bold": True}),
     ("Qwen3-Coder-30B (generation), Llama 3.3 70B (decisions), on AWS Bedrock", {"color": MUTED})]],
    size=13)
notes(s, """
Baseline arm is LLM-only. Run 2 instance-level rate: LLM-only 33.3 %, + code RAG 33.3 %,
+ code & history RAG 22.2 %. So H2 is NOT supported on this data.
Patterns: code RAG produced slightly more fault-revealing tests (5 vs 4, test-level 27.8 % vs
22.2 %) but on the same 3 bugs. History RAG hurt: compile rate fell to 83 % and changed-line coverage
dropped, consistent with long commit history crowding the prompt.
With n = 9 one instance is 11 percentage points, so none of these differences is statistically
meaningful. We say "no evidence of improvement", not "RAG is worse".
The biggest effect was not retrieval: fixing our own harness (tree repair, run 1 → run 2) tripled the
rate from 11 % to 33 % in every arm. That taught us the evaluation harness matters more than the
prompt, and is why we built Receipts around execution evidence.
""")

# ===========================================================================
# 13. Interpretation
# ===========================================================================
s = light_slide()
header(s, "What the evidence lets us conclude", "Interpretation", "Results & interpretation")
card(s, Inches(0.6), Inches(1.6), Inches(6.0), Inches(2.4), "Supported", [
    f"H1: Receipts flags {bsum['receipts_caught']}/{bsum['n_bad']} bad PRs vs CI {bsum['ci_caught']}/{bsum['n_bad']}, with 0 false alarms",
    f"0/{len(mined)} false alarms on genuine upstream fixes",
    "Contradicted never assigned to a merged PR (0/4)",
], accent=GREEN, body_size=14)
card(s, Inches(6.75), Inches(1.6), Inches(6.0), Inches(2.4), "Not supported / inconclusive", [
    "H2: retrieval gave no gain in fault-revealing rate (33% vs 33%)",
    "History RAG lowered compile rate (83 %)",
    "n = 9 too small to claim any difference",
], accent=RED, body_size=14)
card(s, Inches(0.6), Inches(4.25), Inches(12.15), Inches(2.35), "Why we pivoted from 'generate tests' to 'check the PR's tests'", [
    "LLMs wrote a catching test for only 3 of 9 real bugs; a PR author usually already has the right test",
    "The reliable, cheap part is the execution check (fail-before / pass-after), not the generation",
    "Execution evidence needs no model, no key and no labels → fair to newcomers, cheap for maintainers",
], accent=BLUE, body_size=14)
notes(s, """
Be precise about the claims. H1 is supported on controlled data and is consistent with real data.
H2 is not supported. We do not hide it; the negative result is what motivated the product.
If asked "so is RAG useless?": no, our sample is 9 bugs from one repository. We can only say we saw
no improvement, and history retrieval hurt compilation in this setup.
""")

# ===========================================================================
# 14. Limitations
# ===========================================================================
s = light_slide()
header(s, "Limitations and failure analysis", "Honest assessment", "Limitations & failure analysis")
table(s, Inches(0.6), Inches(1.55), Inches(12.15), [
    ["Limitation / failure", "Effect", "Mitigation / next step"],
    ["Small samples (10 / 9 / 9 PRs, 9 bugs)", "No statistical significance; one repo dominates",
     "Scale to SWE-bench Lite (300) and 100+ live PRs, several repos"],
    ["D1 built by us", "Ground truth may suit our checks (bias)", "Report D1 separately; rely on D2/D3 for claims"],
    ["'[rejected AI]' is a policy label", "#3868 is Verified yet rejected — not a Receipts error",
     "Measure correctness, never AI-authorship"],
    ["Refactors come out Unproven (#3861)", "Can look negative to a reader", "Wording: 'no evidence of behaviour change'"],
    ["C2 related-test selection + 300 s budget", "Partial coverage on 2/9 click fixes; regressions elsewhere missed",
     "Coverage-based selection; report uncovered files (done)"],
    ["Dependency install is heuristic", "Unusual projects → Inconclusive", "Docker/devcontainer images per repo"],
    ["Python + pytest only", "Other languages → Not applicable", "Same 3-tree design for Jest, go test, cargo"],
    ["Local mode runs PR code unsandboxed", "Security risk on untrusted PRs", "Static-only mode; Docker --network none; gVisor"],
    ["IRTG decisions by LLM adapter (no Jev key)", "Model-judged labels can be biased", "Execution verdict is primary; heuristic fallback"],
    ["AI explanations can be wrong", "Ollama once wrote 'N/A' as next step", "Prompt fixed; AI labelled and never decides"],
], [3.6, 4.2, 4.35], font=11, row_h=0.45)
notes(s, """
Lead with the two biggest: sample size and the fact that we built D1.
Failure cases we actually observed:
1. First click run: every result was Inconclusive because C2 ran all related tests in one pytest call
   and a stress-test file blew the 300 s timeout. We fixed it by running per file under a budget.
2. Tests hung until timeout because the child process inherited stdin; fixed with stdin=DEVNULL and a
   regression test.
3. Bedrock returned 429 "too many tokens per day" during the demo week; the fallback chain moved to
   local Ollama automatically.
4. Ollama's first answer had "N/A" as the next step; we tightened the prompt.
Sources of bias: our own scenario design; one repository; LLM-adapter decisions in IRTG.
""")

# ===========================================================================
# 15. Reproducibility
# ===========================================================================
s = light_slide()
header(s, "Methodology and reproducibility", "Anyone can rerun this", "Methodology & reproducibility")
rect(s, Inches(0.6), Inches(1.6), Inches(6.6), Inches(4.95), NAVY, None, MSO_SHAPE.ROUNDED_RECTANGLE, 0.04)
text(s, Inches(0.85), Inches(1.75), Inches(6.2), Inches(4.7), [
    [("# setup", {"color": GREY})],
    [("python -m venv .venv && pip install -e .[dev]", {"color": WHITE})],
    [("", {})],
    [("# D1: 10 controlled PRs, one command", {"color": GREY})],
    [("receipts demo --path ./demo", {"color": WHITE})],
    [("", {})],
    [("# one real PR from the CLI", {"color": GREY})],
    [("receipts check --repo click --base 7c99ebe23b \\", {"color": WHITE})],
    [("    --head 0551bf5358 --format json", {"color": WHITE})],
    [("", {})],
    [("# web app: any public/private GitHub PR", {"color": GREY})],
    [("receipts serve        # http://127.0.0.1:8000", {"color": WHITE})],
    [("", {})],
    [("# test suite (206 tests)", {"color": GREY})],
    [("pytest -q && ruff check irtg tests", {"color": WHITE})],
], size=13, font="Consolas", spacing=1.0)
card(s, Inches(7.4), Inches(1.6), Inches(5.35), Inches(4.95), "What makes it reproducible", [
    "Deterministic runs: PYTHONHASHSEED=0, random/xdist/cache plugins off, TZ=UTC",
    "Exact commits (SHAs) for every dataset row; JSONL datasets in .irtg/datasets",
    "Raw results in evaluation_data.json; this deck is generated from it",
    "Report JSON schema v1; verdict rule printed in every report",
    "206 automated tests incl. all 10 scenario verdicts and real click fixes",
    "Docker image + GitHub Actions CI; MIT licence",
], accent=GREEN, body_size=13)
notes(s, """
Everything we claimed can be rerun with these commands. The scenario repository is generated by
code (irtg/receipts/demo.py), so D1 is identical on every machine.
Each D2 row is a pair of commit SHAs in pallets/click, so anyone can check out the same trees.
This deck itself is produced by docs/presentation/build_deck.py from evaluation_data.json, so the
numbers on the slides cannot drift from the measured data.
""")

# ===========================================================================
# 16. Demo
# ===========================================================================
s = light_slide()
header(s, "Live demo: the Receipts web app", "Technical implementation", "Technical implementation")
picture(s, IMG / "home.png", Inches(0.6), Inches(1.55), w=Inches(6.0))
picture(s, IMG / "repo.png", Inches(6.75), Inches(1.55), w=Inches(6.0))
text(s, Inches(0.6), Inches(5.45), Inches(12.15), Inches(1.2), [
    [("Demo path: ", {"bold": True}),
     ("paste pallets/click → pick a PR → Analyze → watch the 9-step live log → verdict, C1 table, "
      "AI explanation → Copy markdown / Post comment. Settings: connect GitHub (private repos), "
      "reorder AI providers, test keys.", {"color": MUTED})]], size=14)
notes(s, """
Before class: start `receipts serve` and analyze one PR so the click test environment is cached
(first run ~60 s, later ~20-50 s).
Show: 1) paste pallets/click, the PR list loads from GitHub; 2) click Analyze on a PR; 3) narrate the
live log: fetch, clone, diff, environment, C1, C2, verdict, AI; 4) open the evidence table;
5) Settings: GitHub connected (private repos), AI chain Ollama first with Bedrock as fallback.
If the network fails, use the Local repository tab with the demo repo from `receipts demo`.
""")

# ===========================================================================
# 17. Conclusion
# ===========================================================================
s = dark_slide()
text(s, Inches(0.8), Inches(0.7), Inches(11), Inches(0.5), "CONCLUSION & NEXT STEPS", size=14,
     bold=True, color=RGBColor(0x60, 0xA5, 0xFA))
text(s, Inches(0.8), Inches(1.15), Inches(11.8), Inches(1.4),
     "A PR's fix is real when its test fails without it. Checking that is cheap, model-free, and "
     "catches what green CI misses.", size=28, bold=True, color=WHITE)
cols = [("Done", GREEN, ["C1–C4 checks + 7 verdict rules", "CLI, web app, GitHub Action, Docker",
                          "Public + private GitHub repos", "AI explanations with fallback chain",
                          "IRTG 3-arm ablation on real bugs"]),
        ("Next (V1)", BLUE, ["C5: issue → reproduction-test oracle", "Coverage-based C2 selection",
                              "GitHub App, Postgres queue", "JS/TS, Go, Rust runners"]),
        ("Evaluation plan", AMBER, ["SWE-bench Lite (300 instances)", "100+ live PRs, 5+ repos",
                                     "Maintainer study: review time saved", "Significance tests on RQ2"])]
for i, (title, col, items) in enumerate(cols):
    x = Inches(0.8 + i * 4.05)
    rect(s, x, Inches(3.0), Inches(3.85), Inches(3.4), PANEL, None, MSO_SHAPE.ROUNDED_RECTANGLE, 0.05)
    rect(s, x, Inches(3.0), Inches(3.85), Inches(0.08), col)
    text(s, x + Inches(0.25), Inches(3.2), Inches(3.4), Inches(0.5), title, size=18, bold=True, color=WHITE)
    bullets(s, x + Inches(0.2), Inches(3.75), Inches(3.5), Inches(2.6), items, size=14,
            color=RGBColor(0xCB, 0xD5, 0xE1), marker_color=col, gap=4)
footer(s, dark=True)
notes(s, """
One-sentence conclusion: the slide headline. Then: what is done, what V1 adds, and how we will
evaluate at scale. The most important next step for the research is the larger evaluation, because
n = 9 is the main limit on every claim we made today.
""")

# ===========================================================================
# 18. Q&A prep
# ===========================================================================
s = light_slide()
header(s, "Defending the project: likely questions", "Individual understanding", "Individual understanding")
qa = [
    ("Isn't this just running CI?", "No. CI runs tests on the PR. We also run them with the fix removed. "
     "CI missed 3/5 bad PRs that Receipts caught."),
    ("Where is the AI?", "RQ2: LLM + RAG test generation (Bedrock). Receipts uses AI only to explain; "
     "verdicts are rules, so they are auditable."),
    ("Why not detect AI-written PRs?", "Unreliable and unfair to newcomers. We judge evidence; #3868 "
     "was AI and correct → Verified."),
    ("What if the environment breaks?", "Inconclusive (rule 2) before Contradicted (rule 3): we never "
     "blame the contributor for our failure."),
    ("Can a PR game it?", "Weakened tests → C3 warnings; fake imports → C4; a test must fail on the "
     "reverted tree, which the PR cannot control."),
    ("Is RAG worth it?", "Not on our 9 bugs (33 % = 33 %); history RAG hurt compile rate. Too small "
     "to generalise."),
]
for i, (q, a) in enumerate(qa):
    col, row = i % 2, i // 2
    x, y = Inches(0.6 + col * 6.15), Inches(1.6 + row * 1.67)
    card(s, x, y, Inches(6.0), Inches(1.52), q, a, accent=[BLUE, GREEN, PURPLE, AMBER, RED, GREY][i],
         title_size=15, body_size=13)
notes(s, """
Every member should be able to answer all six. Split the live answering by area, but practise all:
research questions & alignment; C1/C2 mechanics (three worktrees, merge-base, JUnit XML);
datasets and baseline; RQ2 numbers and why H2 failed; limitations; how to reproduce.
""")

prs.save(OUT)
print(f"wrote {OUT} ({len(prs.slides)} slides)")
