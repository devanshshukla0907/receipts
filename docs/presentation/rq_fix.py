"""Reframe the research questions on the current deck (in place, backup kept).

RQ1  Do the tests in real PRs actually check the change?      (62 click PRs)
RQ2  Does checking this catch bad PRs green CI misses?          (10 controlled + 9 real fixes)
RQ3  When a PR proves nothing, can an LLM write the proof?      (9 bugs, live generation)
"""

from __future__ import annotations

import json
from pathlib import Path

from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION
from pptx.util import Inches, Pt

HERE = Path(__file__).parent
DECK = HERE / "Receipts_MidTerm_Evaluation.pptx"

# reuse the drawing helpers from declutter.py (everything above `S = prs.slides`)
src = (HERE / "declutter.py").read_text(encoding="utf-8").split("\nS = prs.slides")[0]
ns: dict = {"__file__": str(HERE / "declutter.py")}
exec(compile(src, "declutter_helpers", "exec"), ns)  # noqa: S102 - our own file
g = ns
prs = Presentation(str(DECK))
S = prs.slides
RGB = g["RGBColor"]
GREEN, RED, BLUE, PURPLE, AMBER, GREY = (g[k] for k in ("GREEN", "RED", "BLUE", "PURPLE", "AMBER", "GREY"))
INK, MUTED, LINE = g["INK"], g["MUTED"], g["LINE"]
clear, set_text, card, banner, big, table, text, notes = (
    g[k] for k in ("clear", "set_text", "card", "banner", "big", "table", "text", "notes"))

rows = [json.loads(x) for x in (HERE.parent / "report" / "study_results.jsonl").read_text(
    encoding="utf-8").splitlines() if x.strip()]
facts = [r["c1_facts"] for r in rows if r["c1_facts"]]
T = sum(int(f.get("pr_tests") or 0) for f in facts)
REV = sum(int(f.get("revealing_behavioural") or 0) for f in facts)
IMP = sum(int(f.get("revealing_import_level") or 0) for f in facts)
VAC = sum(int(f.get("pass_without_fix") or 0) for f in facts)
OTHER = T - REV - IMP - VAC
code = [r for r in rows if r["verdict"] in ("verified", "verified_with_warnings", "unproven", "contradicted")]
UNP = sum(r["verdict"] == "unproven" for r in code)
NOT = sum("C1.no_tests" in r["findings"] for r in rows)
NC = len(code)

GOLD = RGB(0x86, 0xEF, 0xAC)
PINK = RGB(0xFC, 0xA5, 0xA5)

# ---------------------------------------------------------------- 2 problem banner
s = S[1]
for sh in list(s.shapes):
    if sh.has_text_frame and sh.text_frame.text.startswith("Our idea"):
        sh._element.getparent().remove(sh._element)
for sh in list(s.shapes):  # the banner background is the last rounded rect at y≈4.9in
    if sh.shape_type == 1 and abs(sh.top - Inches(4.9)) < Inches(0.05):
        sh._element.getparent().remove(sh._element)
banner(s, Inches(4.9), [[("Our idea: ", {"bold": True, "color": GOLD}),
                         ("run the PR's NEW tests on the OLD (buggy) code. A real fix's test must ", {}),
                         ("FAIL there", {"bold": True, "color": PINK}), (".", {})]], h=1.3, size=20)

# ---------------------------------------------------------------- 3 RQs
s = S[2]
clear(s)
set_text(s, "TextBox 3", "Research questions")
for i, (t, col, q) in enumerate([
        ("RQ1 · Do PR tests test the change?", GREEN,
         "In real PRs, how many tests actually catch the bug the PR claims to fix?"),
        ("RQ2 · Better than CI?", BLUE,
         "Does this check flag bad PRs that pass CI, without flagging genuine fixes?"),
        ("RQ3 · Can AI fill the gap?", PURPLE,
         "When a PR proves nothing, can an LLM write a test that does? Does RAG help?")]):
    card(s, Inches(0.6 + i * 4.1), Inches(1.6), Inches(3.95), Inches(3.0), t, [[(q, {"color": INK})]], col, size=18)
banner(s, Inches(4.95), [[("A test catches the bug if it ", {}),
                          ("FAILS on the old code", {"bold": True, "color": PINK}), (" and ", {}),
                          ("PASSES on the new code.", {"bold": True, "color": GOLD})]], h=1.2, size=21)
notes(s, """Old code = the code before the PR, which still has the bug. New code = the PR.
We keep the PR's tests and run them on both. If a test fails on the old code and passes on the new code,
it really catches the bug and the fix really removes it. If it passes on both, it never touched the bug.
RQ1: how often is that true for real PRs? RQ2: does this beat 'CI is green'? RQ3: when it is not true,
can an AI write a test that is?""")

# ---------------------------------------------------------------- 4 alignment
s = S[3]
clear(s)
table(s, Inches(0.6), Inches(1.6), Inches(12.15), [
    ["Question", "Data", "Metric (from running tests)"],
    ["RQ1 Do PR tests test the change?", f"{len(rows)} real click PRs, {T} PR tests", "% tests that fail on old code"],
    ["RQ2 Better than CI?", "10 controlled PRs + 9 genuine fixes", "Bad PRs caught · false alarms"],
    ["RQ3 Can AI fill the gap?", "9 real bugs, 3 setups", "% bugs with an AI test that fails on old code"],
], [3.6, 4.0, 4.5], size=17, row_h=0.85)
banner(s, Inches(5.3), [[("Baselines:  ", {"bold": True}),
                         ("RQ2 → “CI is green”      RQ3 → LLM without retrieval", {})]], h=0.9, size=19)
notes(s, "One row per question: the data and the single number that answers it. No human labels, no AI scores.")

# ---------------------------------------------------------------- 5 method boxes
s = S[4]
for sh in s.shapes:
    if not sh.has_text_frame:
        continue
    t = sh.text_frame.text
    if t == "code before the PR":
        sh.text_frame.paragraphs[0].runs[0].text = "old code (has the bug)"
    elif t == "the PR as submitted":
        sh.text_frame.paragraphs[0].runs[0].text = "new code + PR tests → must PASS"
    elif t.startswith("PR tests, change"):
        sh.text_frame.paragraphs[0].runs[0].text = "old code + PR tests → must FAIL"
        for r in sh.text_frame.paragraphs[0].runs[1:]:
            r.text = ""
    elif t == "base":
        sh.text_frame.paragraphs[0].runs[0].text = "old"
    elif t == "head":
        sh.text_frame.paragraphs[0].runs[0].text = "new"
    elif t == "reverted":
        sh.text_frame.paragraphs[0].runs[0].text = "old + new tests"
    elif t.startswith("PR tests must fail on reverted"):
        sh.text_frame.paragraphs[0].runs[0].text = "PR tests fail on old code, pass on new"
notes(s, """Three copies of the repo: old code, new code, and old code with the PR's new tests copied in.
C1 is the key check: the PR's tests must fail on the old code (they catch the bug) and pass on the new code.
C2 makes sure existing tests still pass, C3 that tests were not weakened, C4 that imports exist, C6 security.
Fixed rules turn this into one verdict.""")

# ---------------------------------------------------------------- swap slides 9 and 10 (RQ1 before RQ2)
lst = prs.slides._sldIdLst
ids = list(lst)
lst.remove(ids[9])
lst.insert(8, ids[9])
S = prs.slides

# ---------------------------------------------------------------- new 9: RQ1 results
s = S[8]
clear(s)
set_text(s, "TextBox 2", f"RESULTS · {len(rows)} REAL PALLETS/CLICK PRS")
set_text(s, "TextBox 3", f"RQ1 · Only {REV / T:.0%} of PR tests catch the bug")
data = CategoryChartData()
data.categories = ["Fail on old code\n(catch the bug)", "Fail only at import", "Pass on old code too\n(prove nothing)", "Other"]
data.add_series("PR tests", [REV, IMP, VAC, OTHER])
ch = s.shapes.add_chart(XL_CHART_TYPE.BAR_CLUSTERED, Inches(0.5), Inches(1.5), Inches(7.6), Inches(4.8), data).chart
ch.has_legend = False
ch.font.name, ch.font.size = "Segoe UI", Pt(14)
plot = ch.plots[0]
plot.gap_width = 50
plot.vary_by_categories = True
plot.has_data_labels = True
plot.data_labels.font.size, plot.data_labels.font.bold = Pt(16), True
plot.data_labels.position = XL_LABEL_POSITION.OUTSIDE_END
for pt, col in zip(plot.series[0].points, [GREEN, AMBER, RED, GREY], strict=False):
    pt.format.fill.solid()
    pt.format.fill.fore_color.rgb = col
ch.category_axis.reverse_order = True
ch.value_axis.has_major_gridlines = False
ch.value_axis.visible = False
big(s, Inches(8.4), Inches(1.6), Inches(4.3), f"{VAC / T:.0%}", f"of {T} PR tests pass on the old code too", RED)
big(s, Inches(8.4), Inches(3.2), Inches(4.3), f"{UNP}/{NC}", f"code PRs prove nothing at all ({NOT} had no tests)", PURPLE)
big(s, Inches(8.4), Inches(4.8), Inches(4.3), "71% = 71%", "proven: merged vs “rejected AI” PRs", BLUE)
notes(s, f"""We ran every test touched by {len(rows)} real pallets/click PRs on the old and the new code: {T} tests.
{REV} ({REV / T:.0%}) fail on the old code and pass on the new one: they really catch the bug.
{VAC} ({VAC / T:.0%}) pass on the old code too: they never touch what the PR changed.
{UNP} of {NC} code-changing PRs have no test that catches anything ({NOT} had no tests at all).
And this is the same for PRs maintainers merged and PRs they rejected as AI (71% proven in both),
so 'AI or not' is the wrong question; 'does the evidence hold' is the right one.""")

# ---------------------------------------------------------------- new 10: RQ2 (was RQ1 CI slide; content untouched)
s = S[9]
set_text(s, "TextBox 3", "RQ2 · Receipts catches 5/5 bad PRs; CI catches 2/5")
notes(s, """Ten PRs where we know the right answer. 'CI is green' only fails PRs whose tests fail, so it misses a test
that proves nothing, a PR with no test, and a fake import: 2 of 5 caught. Receipts catches all 5 and flags none
of the 5 good ones. On 9 genuine click fixes it also raised 0 false alarms.""")

# ---------------------------------------------------------------- 13 conclusions
s = S[12]
clear(s)
card(s, Inches(0.6), Inches(1.6), Inches(3.95), Inches(3.3), "RQ1 · Often not",
     [f"{VAC / T:.0%} of PR tests prove nothing", f"{UNP}/{NC} PRs prove nothing at all"], GREEN)
card(s, Inches(4.7), Inches(1.6), Inches(3.95), Inches(3.3), "RQ2 · Yes",
     ["5/5 bad PRs caught (CI: 2/5)", "0 false alarms on 9 real fixes"], BLUE)
card(s, Inches(8.8), Inches(1.6), Inches(3.95), Inches(3.3), "RQ3 · Partly",
     ["AI test catches 1 in 3 bugs", "Retrieval gave no gain"], PURPLE)
banner(s, Inches(5.25), [[("Takeaway: ", {"bold": True}),
                          ("a green tick is not proof. Run the PR's tests on the old code: it is cheap and needs no AI.", {})]],
       h=1.1, size=19)
notes(s, "RQ1: real PR tests often do not test the change. RQ2: checking it beats CI with no false alarms. RQ3: AI helps sometimes.")

# ---------------------------------------------------------------- 8 metrics card text
s = S[7]
for sh in s.shapes:
    if sh.has_text_frame and sh.text_frame.text.startswith("•  % Verified"):
        ps = sh.text_frame.paragraphs
        ps[0].runs[1].text = "% PR tests that fail on old code"
        ps[1].runs[1].text = "% PRs with no catching test"
    elif sh.has_text_frame and sh.text_frame.text.startswith("•  Bad PRs caught"):
        pass
for sh in s.shapes:  # swap RQ1/RQ2 card titles so they match the new questions
    if sh.has_text_frame and sh.text_frame.text in ("RQ1", "RQ2"):
        sh.text_frame.paragraphs[0].runs[0].text = "RQ2" if sh.text_frame.text == "RQ1" else "RQ1"

prs.save(str(DECK))
print("saved", DECK, f"| tests={T} catch={REV} vacuous={VAC} import={IMP}")
