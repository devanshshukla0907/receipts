"""Small layout/consistency fixes after rq_fix.py."""

from pathlib import Path

from pptx import Presentation
from pptx.util import Pt

DECK = Path(__file__).parent / "Receipts_MidTerm_Evaluation.pptx"
prs = Presentation(str(DECK))
S = prs.slides


def runs_of(sh):
    return [r for p in sh.text_frame.paragraphs for r in p.runs]


# slide 3: shorter RQ1 card title
for sh in S[2].shapes:
    if sh.has_text_frame and sh.text_frame.text.startswith("RQ1 · Do PR tests"):
        runs_of(sh)[0].text = "RQ1 · Real PR tests"

# slide 5: the third box label fits on one line
for sh in S[4].shapes:
    if sh.has_text_frame and sh.text_frame.text == "old + new tests":
        r = runs_of(sh)[0]
        r.text = "old + PR tests"
        r.font.size = Pt(18)

# slide 7: dataset -> RQ mapping for the new numbering
fix = {"D1 Controlled PRs": "RQ2", "D2 Genuine click fixes": "RQ2, RQ3", "D3 Labelled click PRs": "RQ1"}
for sh in S[6].shapes:
    if sh.has_table:
        for row in sh.table.rows:
            name = row.cells[0].text
            if name in fix:
                row.cells[3].text_frame.paragraphs[0].runs[0].text = fix[name]

# slide 8: cards in order RQ1, RQ2, RQ3 with the matching metrics
cards = [sh for sh in S[7].shapes if sh.has_text_frame]
titles = [sh for sh in cards if sh.text_frame.text in ("RQ1", "RQ2")]
bodies = [sh for sh in cards if sh.text_frame.text.startswith("•  ") and "Compile" not in sh.text_frame.text]
titles.sort(key=lambda s: s.left)
bodies.sort(key=lambda s: s.left)
titles[0].text_frame.paragraphs[0].runs[0].text = "RQ1"
titles[1].text_frame.paragraphs[0].runs[0].text = "RQ2"
texts = [["% PR tests that fail on old code", "% PRs with no catching test"],
         ["Bad PRs caught vs CI", "False alarms on good PRs"]]
for body, pts in zip(bodies, texts, strict=False):
    for p, t in zip(body.text_frame.paragraphs, pts, strict=False):
        p.runs[1].text = t

# slides 9/10 page numbers + chart label
for idx, num in ((8, "9"), (9, "10")):
    for sh in S[idx].shapes:
        if sh.has_text_frame and sh.text_frame.text.strip() in ("9", "10") and sh.top > 5_500_000:
            runs_of(sh)[0].text = num
for sh in S[8].shapes:
    if sh.has_chart:
        cd = sh.chart.plots[0].categories
        from pptx.chart.data import CategoryChartData

        data = CategoryChartData()
        data.categories = ["Fail on old code\n(catch the bug)", "Fail only at import",
                           "Pass on old code too\n(prove nothing)", "Skipped / not run"]
        data.add_series("PR tests", list(sh.chart.plots[0].series[0].values))
        sh.chart.replace_data(data)
        sh.chart.has_title = False
        _ = cd

prs.save(str(DECK))
print("saved")
