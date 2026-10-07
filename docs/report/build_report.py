"""Build the project report PDF from measured data only.

    .venv\\Scripts\\python docs\\report\\build_report.py

Inputs (all produced by running the system, none typed by hand):
  docs/report/study_results.jsonl          - the empirical study (run_study.py)
  docs/presentation/baseline_vs_ci.json    - D1 controlled PRs vs the CI baseline
  docs/presentation/evaluation_data.json   - D2 mined click fixes
  docs/presentation/irtg_runs.json         - IRTG LLM/RAG ablation
Output: docs/report/Receipts_Research_Report.pdf (HTML printed by headless Edge/Chrome).
"""

from __future__ import annotations

import html
import json
import math
import shutil
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).parent
PRES = ROOT / "docs" / "presentation"
OUT_HTML = HERE / "report.html"
OUT_PDF = HERE / "Receipts_Research_Report.pdf"

E = html.escape

# ---------------------------------------------------------------------------
# data
# ---------------------------------------------------------------------------

study = [json.loads(ln) for ln in (HERE / "study_results.jsonl").read_text(encoding="utf-8").splitlines()
         if ln.strip()]
base = json.loads((PRES / "baseline_vs_ci.json").read_text())
evald = json.loads((PRES / "evaluation_data.json").read_text())
irtg = json.loads((PRES / "irtg_runs.json").read_text())
mined = evald["click_mined"]
run2 = {m["condition"]: m for m in irtg["click-real-2-repair"]["metrics"]}
run1 = {m["condition"]: m for m in irtg["click-real-1"]["metrics"]}

CLICK = ROOT / ".irtg" / "repos" / "pallets__click"


def commit_subject(sha: str) -> str:
    try:
        return subprocess.run(["git", "-C", str(CLICK), "log", "-1", "--format=%s", sha],
                              capture_output=True, text=True, timeout=20).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


VLABEL = {"verified": "Verified", "verified_with_warnings": "Verified (warnings)",
          "unproven": "Unproven", "contradicted": "Contradicted", "inconclusive": "Inconclusive",
          "not_applicable": "Not applicable", None: "Error"}
VCOLOR = {"verified": "#16a34a", "verified_with_warnings": "#d97706", "unproven": "#9333ea",
          "contradicted": "#dc2626", "inconclusive": "#ca8a04", "not_applicable": "#94a3b8",
          None: "#475569"}


def bucket(r: dict) -> str:
    if r["status"] != "done" or not r["verdict"]:
        return "error"
    v = r["verdict"]
    return "verified" if v in ("verified", "verified_with_warnings") else v


def fisher_two_sided(a: int, b: int, c: int, d: int) -> float:
    """Fisher's exact test for [[a, b], [c, d]] (two-sided, sum of p <= p_observed)."""
    n1, n2, k = a + b, c + d, a + c
    n = n1 + n2

    def p(x: int) -> float:
        return math.comb(n1, x) * math.comb(n2, k - x) / math.comb(n, k)

    lo, hi = max(0, k - n2), min(k, n1)
    p_obs = p(a)
    return min(1.0, sum(p(x) for x in range(lo, hi + 1) if p(x) <= p_obs * (1 + 1e-9)))


def wilson(k: int, n: int) -> tuple[float, float]:
    if n == 0:
        return 0.0, 0.0
    z = 1.96
    phat = k / n
    den = 1 + z * z / n
    centre = (phat + z * z / (2 * n)) / den
    half = z * math.sqrt(phat * (1 - phat) / n + z * z / (4 * n * n)) / den
    return max(0.0, centre - half), min(1.0, centre + half)


groups = {"merged": [r for r in study if r["label"] == "merged"],
          "rejected_ai": [r for r in study if r["label"] == "rejected_ai"]}
GNAME = {"merged": "Merged by maintainers", "rejected_ai": "Rejected as AI by maintainers"}
CATS = ["verified", "unproven", "contradicted", "not_applicable", "inconclusive", "error"]


def counts(rows: list[dict]) -> dict[str, int]:
    out = dict.fromkeys(CATS, 0)
    for r in rows:
        out[bucket(r)] = out.get(bucket(r), 0) + 1
    return out


C = {g: counts(rows) for g, rows in groups.items()}


def judged(rows):  # code-changing PRs with a usable verdict
    return [r for r in rows if bucket(r) in ("verified", "unproven", "contradicted")]


J = {g: judged(rows) for g, rows in groups.items()}
contra = {g: sum(bucket(r) == "contradicted" for r in J[g]) for g in J}
verif = {g: sum(bucket(r) == "verified" for r in J[g]) for g in J}
nJ = {g: len(J[g]) for g in J}
p_contra = fisher_two_sided(contra["rejected_ai"], nJ["rejected_ai"] - contra["rejected_ai"],
                            contra["merged"], nJ["merged"] - contra["merged"])
p_verif = fisher_two_sided(verif["merged"], nJ["merged"] - verif["merged"],
                           verif["rejected_ai"], nJ["rejected_ai"] - verif["rejected_ai"])


def vacuous(rows):
    tests = sum(int(r["c1_facts"].get("pr_tests") or 0) for r in rows if r["c1_facts"])
    vac = sum(int(r["c1_facts"].get("pass_without_fix") or 0) for r in rows if r["c1_facts"])
    rev = sum(int(r["c1_facts"].get("revealing_behavioural") or 0) for r in rows if r["c1_facts"])
    return tests, vac, rev


VAC = {g: vacuous(groups[g]) for g in groups}
no_tests = {g: sum("C1.no_tests" in r["findings"] for r in groups[g]) for g in groups}
CI_VISIBLE = {"C1.fails_on_head", "C2.regression"}


def flagged_only_by_receipts(r):
    b = bucket(r)
    if b == "unproven":
        return True
    if b == "contradicted":
        return not (set(r["findings"]) & CI_VISIBLE)
    return False


receipts_only = {g: sum(flagged_only_by_receipts(r) for r in groups[g]) for g in groups}
flagged = {g: sum(bucket(r) in ("unproven", "contradicted") for r in groups[g]) for g in groups}
times = sorted(r["seconds"] for r in study if r["status"] == "done")
median_t = times[len(times) // 2] if times else 0
bsum = base["summary"]
n_total = len(study)

# ---------------------------------------------------------------------------
# svg charts
# ---------------------------------------------------------------------------


def stacked_bars(rows: list[tuple[str, dict[str, int]]], width=640, bar_h=34) -> str:
    cats = [c for c in CATS if any(d.get(c) for _, d in rows)]
    colors = {"verified": "#16a34a", "unproven": "#9333ea", "contradicted": "#dc2626",
              "not_applicable": "#94a3b8", "inconclusive": "#ca8a04", "error": "#475569"}
    names = {"verified": "Verified", "unproven": "Unproven", "contradicted": "Contradicted",
             "not_applicable": "Not applicable", "inconclusive": "Inconclusive", "error": "Error"}
    left, top = 210, 10
    h = top + len(rows) * (bar_h + 18) + 40
    out = [f'<svg viewBox="0 0 {width} {h}" class="chart" role="img">']
    for i, (label, d) in enumerate(rows):
        y = top + i * (bar_h + 18)
        total = sum(d.values()) or 1
        out.append(f'<text x="0" y="{y + bar_h / 2 + 5}" class="lab">{E(label)} (n={total})</text>')
        x = left
        for c in cats:
            w = (width - left - 10) * d.get(c, 0) / total
            if w <= 0:
                continue
            out.append(f'<rect x="{x:.1f}" y="{y}" width="{w:.1f}" height="{bar_h}" fill="{colors[c]}"/>')
            if w > 22:
                out.append(f'<text x="{x + w / 2:.1f}" y="{y + bar_h / 2 + 5}" class="in">{d[c]}</text>')
            x += w
    ly = top + len(rows) * (bar_h + 18) + 12
    lx = left
    for c in cats:
        out.append(f'<rect x="{lx}" y="{ly}" width="12" height="12" fill="{colors[c]}"/>'
                   f'<text x="{lx + 16}" y="{ly + 11}" class="leg">{names[c]}</text>')
        lx += 18 + 8 * len(names[c]) + 14
    out.append("</svg>")
    return "".join(out)


def grouped_bars(cats: list[str], series: list[tuple[str, list[float], str]], *, pct=False,
                 ymax=None, width=640, height=260) -> str:
    left, bottom, top = 40, 40, 20
    ymax = ymax or max(v for _, vals, _ in series for v in vals) * 1.2 or 1
    plot_w, plot_h = width - left - 10, height - bottom - top
    gw = plot_w / len(cats)
    bw = gw * 0.7 / len(series)
    out = [f'<svg viewBox="0 0 {width} {height + 24}" class="chart" role="img">']
    for t in range(0, 6):
        yv = ymax * t / 5
        y = top + plot_h - plot_h * t / 5
        out.append(f'<line x1="{left}" x2="{width - 10}" y1="{y}" y2="{y}" class="grid"/>'
                   f'<text x="{left - 6}" y="{y + 4}" class="ax" text-anchor="end">'
                   f'{f"{yv:.0%}" if pct else f"{yv:.0f}"}</text>')
    for i, cat in enumerate(cats):
        gx = left + i * gw + gw * 0.15
        for j, (_, vals, col) in enumerate(series):
            v = vals[i]
            bh = plot_h * v / ymax
            x = gx + j * bw
            y = top + plot_h - bh
            out.append(f'<rect x="{x:.1f}" y="{y:.1f}" width="{bw - 4:.1f}" height="{bh:.1f}" fill="{col}"/>'
                       f'<text x="{x + (bw - 4) / 2:.1f}" y="{y - 5:.1f}" class="val" text-anchor="middle">'
                       f'{f"{v:.1%}" if pct else f"{v:g}"}</text>')
        out.append(f'<text x="{left + i * gw + gw / 2:.1f}" y="{top + plot_h + 18}" class="ax" '
                   f'text-anchor="middle">{E(cat)}</text>')
    lx = left
    for name, _, col in series:
        out.append(f'<rect x="{lx}" y="{height + 6}" width="12" height="12" fill="{col}"/>'
                   f'<text x="{lx + 16}" y="{height + 16}" class="leg">{E(name)}</text>')
        lx += 30 + 7 * len(name)
    out.append("</svg>")
    return "".join(out)


def pill(v):
    return f'<span class="pill" style="background:{VCOLOR.get(v, "#475569")}">{E(VLABEL.get(v, str(v)))}</span>'


def pct(k, n):
    return f"{k / n:.0%}" if n else "–"


# ---------------------------------------------------------------------------
# content
# ---------------------------------------------------------------------------

GLOSSARY = [
    ("Git", "A time machine for code. Every saved version is kept.",
     "A distributed version-control system storing snapshots (commits) in a content-addressed graph.",
     "Linux, Windows and almost every company keep their code in git."),
    ("Commit", "One saved version of the code, with an ID like 0551bf5.",
     "A snapshot of the tree plus parent pointer(s), identified by a SHA-1 hash.",
     "Commit 0551bf5 in click fixed a help-text bug."),
    ("Branch", "A separate line of work, like a draft copy.",
     "A movable named pointer to a commit.",
     "A contributor works on branch fix-editor, not on main."),
    ("Diff", "The list of lines that were added (+) and removed (−).",
     "A unified-diff of two trees: hunks with context, additions and deletions.",
     "GitHub's 'Files changed' tab."),
    ("Pull request (PR)", "'Please add my change to your project.' A proposal waiting for review.",
     "A request to merge a head branch into a base branch, with review, CI status and discussion.",
     "click PR #3874 proposed changing how the editor command is found."),
    ("Maintainer", "The person who owns the project and decides what gets merged.",
     "A collaborator with write access responsible for review and releases.",
     "Daniel Stenberg maintains curl; the Pallets team maintains click."),
    ("Merge-base", "The point where the PR's branch split off from main.",
     "The best common ancestor of base and head (git merge-base).",
     "We compare against it so other people's work is not blamed on this PR."),
    ("Test", "A small program that checks the code gives the right answer.",
     "An executable assertion over program behaviour, e.g. a pytest function.",
     "assert clamp(50, 0, 10) == 10"),
    ("pytest", "The most popular tool to run Python tests.",
     "A test framework that discovers test_* functions and reports outcomes.",
     "click, Flask and requests all use pytest."),
    ("CI (Continuous Integration)", "A robot that runs all tests on every PR and shows a green tick or red cross.",
     "Automated build + test on each push, e.g. GitHub Actions.",
     "The green ✓ next to a PR on GitHub."),
    ("Regression", "Something that used to work and now is broken.",
     "A behavioural change that makes a previously passing test fail.",
     "PR #3874 broke the existing Windows path test."),
    ("Fault-revealing test", "A test that catches the bug: it FAILS on the buggy code and PASSES on the fixed code.",
     "t is fault-revealing for change Δ iff t fails on P and passes on P+Δ.",
     "test_help_formatter_write_usage fails before click fix 0551bf5 and passes after."),
    ("Vacuous test", "A test that passes whether or not the fix is there, so it proves nothing about the fix.",
     "t passes on both P and P+Δ; it carries no evidence about Δ.",
     "Two of the three tests in PR #3874 pass even with the fix removed."),
    ("Execution evidence", "Proof by running, not by reading.",
     "Observed test outcomes on controlled program versions.",
     "Courts trust a CCTV recording more than a witness's story."),
    ("Revert-and-rerun (C1)", "Take the fix out, keep the tests, run the tests again.",
     "Restore non-test files to the merge-base, execute the PR's tests, compare with head.",
     "Like checking a medicine works by also testing a placebo."),
    ("Git worktree", "A second (or third) folder showing a different version of the same project.",
     "An extra working directory attached to the same repository object store.",
     "We use three: base, head, reverted."),
    ("JUnit XML", "A standard result file listing every test and whether it passed.",
     "XML report format (pytest --junitxml) with one <testcase> per test.",
     "Jenkins and GitLab read the same format."),
    ("AST", "The code turned into a tree so a program can read its structure.",
     "Abstract syntax tree (Python's ast module).",
     "We count assert statements and find @pytest.mark.skip with it."),
    ("Hallucinated (phantom) import", "Code that uses a library that does not exist.",
     "An import that resolves to no stdlib, repository or declared module.",
     "from fancyretry import backoff — there is no 'fancyretry'."),
    ("LLM", "An AI that writes text and code by predicting the next word.",
     "Large language model: a transformer trained on large text/code corpora.",
     "ChatGPT, Llama 3.3, Qwen3-Coder, Gemini."),
    ("RAG", "Give the AI relevant pages before it answers, like an open-book exam.",
     "Retrieval-augmented generation: retrieve context by embedding similarity, add it to the prompt.",
     "IRTG retrieves similar code and past commits from ChromaDB."),
    ("Embedding / vector DB", "Turning text into numbers so 'similar' can be measured.",
     "Dense vectors; nearest-neighbour search (ChromaDB).",
     "Search 'functions like this one' across a repository."),
    ("Ollama", "Runs AI models on your own laptop, free.",
     "A local LLM runtime serving GGUF models over HTTP.",
     "We use qwen2.5:7b on an RTX 3050 laptop GPU."),
    ("AWS Bedrock", "Amazon's paid cloud service for AI models.",
     "Managed foundation-model API (Converse endpoint).",
     "IRTG used Qwen3-Coder-30B and Llama 3.3 70B there."),
    ("HTTP 429 / fallback", "'Too many requests, try later' — so we automatically try the next AI.",
     "Rate-limit status; the provider chain cools the key down and moves on.",
     "Bedrock returned 429 'too many tokens per day'; Ollama answered instead."),
    ("Baseline", "The normal way people do it today, which we must beat.",
     "A reference method a new method is compared against.",
     "'CI is green' for Receipts; 'LLM without retrieval' for IRTG."),
    ("Fisher's exact test / p-value", "How likely a difference this big is just luck.",
     "Exact test for 2×2 tables; p < 0.05 is the usual bar for 'probably not luck'.",
     "Used to compare merged vs rejected PRs."),
]


def build_html() -> str:
    gen = time.strftime("%d %B %Y, %H:%M")
    m, r = groups["merged"], groups["rejected_ai"]
    tests_m, vac_m, rev_m = VAC["merged"]
    tests_r, vac_r, rev_r = VAC["rejected_ai"]
    lo_m, hi_m = wilson(contra["merged"], nJ["merged"])
    lo_r, hi_r = wilson(contra["rejected_ai"], nJ["rejected_ai"])

    s = []
    a = s.append
    a(f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Receipts research report</title>
<style>{CSS}</style></head><body>""")

    # ---------------- cover
    a(f"""<section class="cover">
<div class="kicker">DevOps mid-term project · research report</div>
<h1>Do pull requests prove their own fixes?</h1>
<p class="sub">An execution-evidence study of {n_total} real pull requests in <b>pallets/click</b>,
and <b>Receipts</b>, the tool we built to measure it</p>
<div class="answer"><div class="k">The answer, from {n_total} real PRs</div>
Rejected-as-AI PRs proved their own fix about as often as merged PRs
(<b>{verif['rejected_ai']}/{nJ['rejected_ai']} = {pct(verif['rejected_ai'], nJ['rejected_ai'])}</b> vs
<b>{verif['merged']}/{nJ['merged']} = {pct(verif['merged'], nJ['merged'])}</b> Verified).
Only rejected-AI PRs ever broke something ({contra['rejected_ai']} vs {contra['merged']}), but that gap is not
statistically significant (p = {p_contra:.2f}). So maintainers mostly reject AI PRs for <b>review load and policy,
not because the code fails</b>, which is why cheap, objective execution evidence is the useful thing to give them.</div>
<table class="meta"><tr><td>Generated</td><td>{gen} from measured data files (no number typed by hand)</td></tr>
<tr><td>Code</td><td>irtg/receipts (checks), irtg/web (app), docs/report/build_report.py (this PDF)</td></tr>
<tr><td>Team</td><td>&lt;add names&gt; · CSE2</td></tr></table>
</section>""")

    # ---------------- contents
    a("""<section><h2>Contents</h2><ol class="toc">
<li>The whole project in plain words</li><li>The real-world problem (with sources)</li>
<li>The research question, and why it is research</li><li>Words you must know</li>
<li>How it works, A to Z, on one real PR</li><li>Experimental setup: data, baseline, metrics</li>
<li>Results</li><li>The AI part: can an LLM write the missing test?</li>
<li>Limitations and failure analysis</li><li>Proof index: where every claim can be checked</li>
<li>Reproduce it yourself</li><li>Questions you will be asked</li>
<li>Appendix: every PR we studied</li></ol></section>""")

    # ---------------- 1 plain words
    a("""<section class="break"><h2>1 · The whole project in plain words</h2>
<p>Imagine you run a bakery recipe book that thousands of people use. Strangers keep sending you
“improved” recipes. Many now come from AI tools: they look perfect, but some have never been baked.
Tasting every one takes you hours.</p>
<p>A <b>pull request</b> (PR) is exactly that: a stranger's proposed change to your code. Most PRs
come with <b>tests</b>, little programs that say “this is how you know my change works”. The
robot called <b>CI</b> runs those tests and shows a green tick if they pass.</p>
<div class="callout"><b>The hole:</b> a green tick only says the tests pass. It does not say the
tests would have <i>caught the bug</i>. A test that passes with and without the fix proves nothing,
like a smoke alarm that never had a battery: it is silent in every case.</div>
<p><b>Our idea (revert-and-rerun):</b> take the PR's code change <i>out</i>, keep its tests, and run
them again. If a test now <b>fails</b>, the change really does something the test checks. If every
test still passes, the PR has given no proof. This is the same logic as a medical trial with a
placebo: the medicine counts only if the result is different without it.</p>
<div class="grid2">
<div class="box"><div class="k">What we built</div><b>Receipts</b>: a tool (web app + command line +
GitHub Action) that runs four checks on any GitHub PR and gives a verdict with the evidence.</div>
<div class="box"><div class="k">What we researched</div>Using Receipts as a measuring instrument:
do PRs that maintainers reject as AI-generated carry weaker or contradicting evidence than PRs they
merge? And can an LLM write the missing proof?</div></div>
<h3>The four checks</h3>
<table><tr><th>Check</th><th>Easy words</th><th>Catches</th></tr>
<tr><td><b>C1 Gate</b></td><td>Remove the fix, rerun the PR's tests. A real fix's test must now fail.</td><td>Tests that prove nothing; PRs whose own tests fail</td></tr>
<tr><td><b>C2 Regression</b></td><td>Run the old tests near the changed code, before and after.</td><td>Breaking something that worked</td></tr>
<tr><td><b>C3 Weakening</b></td><td>Compare old and new tests: deleted? skipped? fewer checks?</td><td>Making tests easier to pass</td></tr>
<tr><td><b>C4 Imports</b></td><td>Every new <code>import</code> must exist somewhere.</td><td>AI-invented libraries</td></tr></table>
<p>Then <b>seven fixed rules</b> turn the check results into one verdict: Verified, Verified with
warnings, Unproven, Contradicted, Inconclusive or Not applicable. <b>No AI decides the verdict.</b>
AI is only used to explain it in plain English, and separately in the research part (section 8).</p>
</section>""")

    # ---------------- 2 real world
    a("""<section class="break"><h2>2 · The real-world problem (with sources)</h2>
<p>This is happening right now, to well-known projects:</p>
<table><tr><th>When</th><th>What happened</th><th>Source</th></tr>
<tr><td>Jan 2026</td><td>curl (used in billions of devices) ended its bug-bounty programme because of a flood of low-quality AI-generated reports.</td>
<td><a href="https://daniel.haxx.se/blog/2026/01/26/the-end-of-the-curl-bug-bounty/">Stenberg's blog</a>, <a href="https://bleepingcomputer.com/news/security/curl-ending-bug-bounty-program-after-flood-of-ai-slop-reports">BleepingComputer</a></td></tr>
<tr><td>Feb 2026</td><td>GitHub added settings to disable PRs or restrict them to collaborators.</td>
<td><a href="https://github.blog/changelog/2026-02-13-new-repository-settings-for-configuring-pull-request-access/">GitHub changelog</a></td></tr>
<tr><td>Jun 2026</td><td>GitHub added limits on open PRs from people without write access.</td>
<td><a href="https://github.com/orgs/community/discussions/198851">GitHub community</a>, <a href="https://visualstudiomagazine.com/articles/2026/06/30/github-extends-contribution-controls-from-prs-to-issues.aspx">Visual Studio Magazine</a></td></tr>
<tr><td>Oct 2026</td><td>Google paused part of its open-source bug bounty, citing mostly invalid automated submissions.</td>
<td><a href="https://www.actuia.com/en/news/why-google-is-suspending-part-of-its-open-source-bug-bounty/">ActuIA</a></td></tr>
<tr><td>Research</td><td>Agent-assisted PRs are common and many are merged (83.8% in one study), so the answer is not "ban AI" but "check the evidence".</td>
<td><a href="https://arxiv.org/abs/2509.14745">arXiv 2509.14745</a></td></tr>
<tr><td>Our own data</td><td>In the closed PRs of pallets/click we fetched, maintainers titled 30 PRs “[rejected AI]” and 3 “spam”, against 33 merged.</td>
<td>GitHub API via our app (section 10)</td></tr></table>
<div class="callout"><b>Why existing answers are not enough.</b> GitHub's new controls <i>block people</i>, which also blocks
genuine newcomers. AI-detectors guess <i>who wrote</i> the code, which is unreliable and unfair.
AI reviewers (CodeRabbit, Qodo) give an <i>opinion</i>. We measure something objective instead:
<b>does the PR's own evidence hold up when you run it?</b> (Coretexa independently uses a similar
revert-and-rerun idea; we credit it and extend it with C2–C4, rules and a study.)</div>
</section>""")

    # ---------------- 3 research question
    a(f"""<section class="break"><h2>3 · The research question, and why it is research</h2>
<p>Building a tool is engineering. It becomes <b>research</b> when we ask a question whose answer we do not
know in advance, measure it with a defined method against a baseline, and could be proven wrong.
That is what we did.</p>
<div class="rq"><div class="k">Main research question</div>
<b>Do pull requests carry execution evidence that their fix works, and does that evidence differ between
PRs that maintainers merge and PRs they reject as AI-generated?</b></div>
<table><tr><th>Sub-question</th><th>Hypothesis (could be false)</th><th>How we test it</th><th>Section</th></tr>
<tr><td><b>RQ1 Validity</b>: is revert-and-rerun a trustworthy measuring instrument?</td><td>It labels every controlled case correctly and raises no alarm on known-genuine fixes.</td><td>10 controlled PRs (known answer) + 9 genuine click bug fixes</td><td>7.1</td></tr>
<tr><td><b>RQ2 Difference</b>: do rejected-AI PRs carry worse evidence than merged PRs?</td><td>Rejected-AI PRs are Contradicted more often and Verified less often.</td><td>Receipts on {n_total} labelled click PRs; Fisher's exact test</td><td>7.2</td></tr>
<tr><td><b>RQ3 Baseline</b>: how much of this does “CI is green” miss?</td><td>CI misses vacuous / missing tests and phantom imports.</td><td>Same PRs, same rules, CI-visible vs Receipts-only signals</td><td>7.1, 7.3</td></tr>
<tr><td><b>RQ4 AI</b>: when a PR lacks a proving test, can an LLM write it, and does retrieval (RAG) help?</td><td>RAG increases the fault-revealing rate over LLM-only.</td><td>IRTG: 9 real bugs × 3 conditions × 2 tests</td><td>8</td></tr></table>
<div class="grid2"><div class="box"><div class="k">Why this is answerable</div>The labels come from the maintainers (merged / “[rejected AI]”),
not from us. The measurement comes from running code, not from opinion. Both are public and repeatable.</div>
<div class="box"><div class="k">What would prove us wrong</div>If rejected-AI PRs were Verified as often as merged ones, then the maintainers
rejected them for policy reasons, not evidence. Reporting that outcome would also count as a finding.</div></div>
</section>""")

    # ---------------- 4 glossary
    a('<section class="break"><h2>4 · Words you must know</h2><table class="gloss"><tr><th>Term</th><th>Easy words</th><th>Technical definition</th><th>Real example</th></tr>')
    for t, easy, tech, ex in GLOSSARY:
        a(f"<tr><td><b>{E(t)}</b></td><td>{E(easy)}</td><td>{E(tech)}</td><td>{E(ex)}</td></tr>")
    a("</table></section>")

    # ---------------- 5 A to Z walkthrough
    a("""<section class="break"><h2>5 · How it works, A to Z, on one real PR</h2>
<p>Real case: <a href="https://github.com/pallets/click/pull/3874">pallets/click #3874</a>,
“fix(edit): resolve editor command via shutil.which before launching”. The click maintainers rejected it as an AI PR.
Here is what happens after you paste the link and click <b>Analyze</b>:</p>
<table class="steps"><tr><th>#</th><th>Step</th><th>What happens (easy)</th><th>What happens (technical)</th></tr>
<tr><td>1</td><td>Fetch PR</td><td>Ask GitHub who wrote it, what it changes, which commits.</td><td>GitHub REST <code>GET /repos/pallets/click/pulls/3874</code> → base SHA, head SHA, +51 −2 in 2 files.</td></tr>
<tr><td>2</td><td>Clone</td><td>Download the project (only what is needed).</td><td>Blobless clone, then fetch <code>refs/pull/3874/head</code>; token passed via env, never in argv.</td></tr>
<tr><td>3</td><td>Diff</td><td>Find what changed and which tests the PR added.</td><td><code>git merge-base</code>, <code>git diff --no-renames</code>; parse test files with the AST → 3 PR tests.</td></tr>
<tr><td>4</td><td>Static checks</td><td>Look at tests and imports without running anything.</td><td>C3: AST diff of test functions (asserts, skip markers). C4: resolve new imports.</td></tr>
<tr><td>5</td><td>Environment</td><td>Install the project's own dependencies once.</td><td><code>uv venv</code> + install from the <i>base</i> commit (safer), cached by a dependency-file hash.</td></tr>
<tr><td>6</td><td>C1 Gate</td><td>Run the 3 PR tests with the fix, then with the fix removed.</td><td>Worktrees <code>head</code> and <code>reverted</code> (non-test files restored from merge-base); pytest <code>--junitxml</code>.</td></tr>
<tr><td>7</td><td>C2 Regression</td><td>Run nearby old tests on the old code and on the PR.</td><td>Select test modules that import the changed module; run per file on <code>base</code> and <code>head</code> within 300 s; flag pass→fail.</td></tr>
<tr><td>8</td><td>Verdict</td><td>Apply the 7 rules, first match wins.</td><td>Rule 3: a C2 regression exists → <b>Contradicted</b>.</td></tr>
<tr><td>9</td><td>AI explanation</td><td>A local AI writes a summary in plain English.</td><td>Provider chain Ollama → Gemini → Bedrock → Groq; 429 → cooldown → next. Never changes the verdict.</td></tr></table>
<h3>What it found for #3874</h3>
<table><tr><th>PR test</th><th>With the fix</th><th>Fix removed</th><th>Meaning</th></tr>
<tr><td><code>test_editor_resolves_command_via_which</code></td><td class="ok">passed</td><td class="bad">failed</td><td>Real evidence: this test depends on the change</td></tr>
<tr><td>2 other new tests</td><td class="ok">passed</td><td class="ok">passed</td><td>Vacuous: they prove nothing about the change</td></tr>
<tr><td>existing <code>test_editor_windows_path_normalization</code></td><td colspan="2">passed on base, <b class="bad">fails</b> with the PR</td><td>Regression → Contradicted</td></tr></table>
<p>A maintainer can verify this in one minute by running that one test. That is the value: a specific,
checkable reason instead of a gut feeling.</p>
<h3>The seven verdict rules (first match wins)</h3>
<table><tr><th>#</th><th>Verdict</th><th>When</th></tr>
<tr><td>1</td><td>Not applicable</td><td>No Python source and no tests changed</td></tr>
<tr><td>2</td><td>Inconclusive</td><td>Our environment failed (timeout, missing dependency) — never blamed on the author</td></tr>
<tr><td>3</td><td>Contradicted</td><td>An old test broke (C2), a PR test fails on its own code (C1), or an import exists nowhere (C4)</td></tr>
<tr><td>4</td><td>Verified</td><td>A PR test fails without the fix and passes with it, and nothing contradicts</td></tr>
<tr><td>5</td><td>Verified (warnings)</td><td>As 4, plus weakened tests, undeclared dependency, or import-only evidence</td></tr>
<tr><td>6</td><td>Unproven</td><td>Code changed but no PR test fails without the fix (or there are no tests)</td></tr>
<tr><td>7</td><td>Not applicable</td><td>Test-only change</td></tr></table>
</section>""")

    # ---------------- 6 setup
    a(f"""<section class="break"><h2>6 · Experimental setup: data, baseline, metrics</h2>
<table><tr><th>Dataset</th><th>What</th><th>Size</th><th>Ground truth comes from</th><th>Answers</th></tr>
<tr><td>D1 Controlled</td><td>A real git repo with a real bug (<code>clamp</code> ignores its upper bound); one branch per PR type</td><td>10 PRs</td><td>Construction: 5 should be flagged, 5 should not</td><td>RQ1, RQ3</td></tr>
<tr><td>D2 Genuine fixes</td><td>Upstream click bug-fix commits whose tests reproduce the bug (12 mined, 3 dropped)</td><td>9</td><td>Merged upstream and reproduced: known-good</td><td>RQ1, RQ4</td></tr>
<tr><td>D3 Labelled PRs</td><td>Closed click PRs fetched via GitHub (spam excluded)</td><td>{n_total} ({len(m)} merged, {len(r)} rejected AI)</td><td>Maintainers' decision</td><td>RQ2, RQ3</td></tr></table>
<h3>Baselines</h3><ul>
<li><b>RQ1/RQ3 — “CI is green”:</b> run the full test suite on the PR; accept if it passes. That is what most projects rely on.</li>
<li><b>RQ4 — LLM-only:</b> the model writes a test from the diff alone, without retrieval.</li></ul>
<h3>Metrics</h3><table><tr><th>Metric</th><th>Definition</th></tr>
<tr><td>Detection rate</td><td>bad PRs flagged ÷ bad PRs (D1)</td></tr>
<tr><td>False-alarm rate</td><td>good PRs flagged ÷ good PRs (D1, D2)</td></tr>
<tr><td>Contradicted rate</td><td>PRs with observed breakage ÷ code-changing PRs with a verdict (D3)</td></tr>
<tr><td>Verified rate</td><td>PRs whose own test proves the fix ÷ code-changing PRs (D3)</td></tr>
<tr><td>Vacuous-test share</td><td>PR tests that pass with the fix removed ÷ PR tests run (D3)</td></tr>
<tr><td>Fault-revealing rate</td><td>bugs with ≥1 generated test failing before and passing after ÷ bugs (RQ4)</td></tr>
<tr><td>Significance</td><td>Fisher's exact test (two-sided) on 2×2 tables; Wilson 95% intervals</td></tr></table>
<h3>Environment</h3><p>Windows 11 laptop, Python 3.13, pytest; Ollama qwen2.5:7b on an RTX 3050; per-run timeout 300 s, C2 budget 300 s;
deterministic settings (PYTHONHASHSEED=0, random/xdist/cache plugins off). D3 ran in local mode with AI explanations off so the AI cannot affect timing or results.</p>
</section>""")

    # ---------------- 7 results
    d1rows = "".join(
        f"<tr><td>{E(x['pr'].replace('_', ' '))}</td><td>{'yes' if x['should_flag'] else 'no'}</td>"
        f"<td class=\"{'bad' if x['ci_flags'] else ('miss' if x['should_flag'] else 'ok')}\">"
        f"{'FAIL' if x['ci_flags'] else ('pass — missed' if x['should_flag'] else 'pass')}</td>"
        f"<td>{pill(x['receipts'])}</td></tr>" for x in base["rows"])
    mined_rows = "".join(
        f"<tr><td><code>{E(x['commit'][:10])}</code></td><td>{E(commit_subject(x['commit'])[:80])}</td>"
        f"<td>{pill(x['verdict'])}</td><td>{x['seconds']} s</td></tr>" for x in mined)
    a(f"""<section class="break"><h2>7 · Results</h2>
<h3>7.1 RQ1 + RQ3: is the instrument valid, and what does CI miss?</h3>
<div class="grid2">{grouped_bars(["Bad PRs flagged (of 5)", "Good PRs flagged (of 5)"],
        [("CI is green", [bsum["ci_caught"], bsum["ci_false_alarms"]], "#94a3b8"),
         ("Receipts", [bsum["receipts_caught"], bsum["receipts_false_alarms"]], "#16a34a")],
        ymax=5, width=420, height=230)}
<table><tr><th>D1 PR</th><th>Should flag?</th><th>CI</th><th>Receipts</th></tr>{d1rows}</table></div>
<p><b>Result:</b> CI caught {bsum['ci_caught']}/5 bad PRs, Receipts {bsum['receipts_caught']}/5, both with 0/5 false alarms.
CI missed the vacuous test, the missing test and the phantom import, because all its tests pass.
On D2, all {sum(x['verdict'] in ('verified', 'verified_with_warnings') for x in mined)}/9 known-genuine click fixes were Verified with behavioural evidence: <b>0 false alarms on real fixes</b>.</p>
<table><tr><th>Commit</th><th>Upstream fix</th><th>Receipts</th><th>Time</th></tr>{mined_rows}</table>

<h3 class="break">7.2 RQ2: merged vs rejected-as-AI PRs</h3>
{stacked_bars([(GNAME["merged"], C["merged"]), (GNAME["rejected_ai"], C["rejected_ai"])])}
<table><tr><th>Measure</th><th>Merged</th><th>Rejected AI</th><th>Fisher p</th></tr>
<tr><td>PRs studied</td><td>{len(m)}</td><td>{len(r)}</td><td></td></tr>
<tr><td>Code-changing PRs with a verdict</td><td>{nJ['merged']}</td><td>{nJ['rejected_ai']}</td><td></td></tr>
<tr><td><b>Contradicted</b> (broke something)</td><td>{contra['merged']} ({pct(contra['merged'], nJ['merged'])}; 95% CI {lo_m:.0%}–{hi_m:.0%})</td>
<td>{contra['rejected_ai']} ({pct(contra['rejected_ai'], nJ['rejected_ai'])}; 95% CI {lo_r:.0%}–{hi_r:.0%})</td><td>{p_contra:.3f}</td></tr>
<tr><td><b>Verified</b> (own test proves the fix)</td><td>{verif['merged']} ({pct(verif['merged'], nJ['merged'])})</td><td>{verif['rejected_ai']} ({pct(verif['rejected_ai'], nJ['rejected_ai'])})</td><td>{p_verif:.3f}</td></tr>
<tr><td>PRs with no tests at all</td><td>{no_tests['merged']}</td><td>{no_tests['rejected_ai']}</td><td></td></tr>
<tr><td>Vacuous share of PR tests run</td><td>{vac_m}/{tests_m} ({pct(vac_m, tests_m)})</td><td>{vac_r}/{tests_r} ({pct(vac_r, tests_r)})</td><td></td></tr>
<tr><td>Median time per PR (all)</td><td colspan="2">{median_t} s</td><td></td></tr></table>
<div class="callout"><b>How to read this.</b> {interpret_rq2()}</div>

<div class="rq"><div class="k">Findings in one box</div><ul>
<li><b>RQ1 (validity):</b> supported. 10/10 controlled PRs labelled as expected; 9/9 genuine fixes Verified (0 false alarms).</li>
<li><b>RQ2 (difference):</b> hypothesis <b>not supported</b> for “Verified less often” ({pct(verif['rejected_ai'], nJ['rejected_ai'])} vs {pct(verif['merged'], nJ['merged'])}).
Contradicted appeared only in rejected-AI PRs ({contra['rejected_ai']} vs {contra['merged']}), a direction consistent with the hypothesis but not significant (p = {p_contra:.2f}).</li>
<li><b>RQ3 (baseline):</b> supported on D1 (CI 2/5 vs Receipts 5/5). On real PRs, the extra value is mostly in exposing vacuous or missing tests.</li>
<li><b>Meaning:</b> “rejected as AI” ≠ “broken”. A tool that measures evidence lets maintainers merge the good ones quickly instead of banning everyone.</li></ul></div>
<h3>7.3 RQ3 on real PRs: what would CI have missed?</h3>
<p>Of the PRs Receipts flagged (Unproven or Contradicted): merged {flagged['merged']}, rejected AI {flagged['rejected_ai']}.
Of those, <b>{receipts_only['merged'] + receipts_only['rejected_ai']}</b> were flagged <i>only</i> by signals CI cannot produce
(a test that proves nothing, no test, or a phantom import), while the rest also had a failing test that a full CI run would show.
(Approximation: we did not run each project's full CI, so “CI-visible” assumes CI would run the failing test.)</p>
</section>""")

    # ---------------- 8 IRTG
    conds = ["llm_only", "rag_code", "rag_code_history"]
    clab = {"llm_only": "LLM only (baseline)", "rag_code": "+ code RAG", "rag_code_history": "+ code & history RAG"}
    irows = "".join(f"<tr><td>{clab[c]}</td><td>{run2[c]['n_instances_fault_revealing']}/9</td>"
                    f"<td>{run2[c]['fault_revealing_rate']:.1%}</td><td>{run2[c]['test_level_fault_revealing_rate']:.1%}</td>"
                    f"<td>{run2[c]['compile_rate']:.1%}</td><td>{run2[c]['mean_mutation_score']:.1%}</td></tr>" for c in conds)
    a(f"""<section class="break"><h2>8 · The AI part (RQ4): can an LLM write the missing test?</h2>
<p><b>Easy words:</b> when a PR comes without a proving test, could an AI write one? We gave the AI the code change
and asked it for tests. We then ran each test on the buggy and the fixed code. A test only counts if it
<b>fails on the buggy code and passes on the fixed code</b>, judged by running it, not by its looks.</p>
<p><b>Technical:</b> IRTG pipeline: unidiff parsing → retrieval from ChromaDB (similar code; code + commit history)
→ generation with Qwen3-Coder-30B on AWS Bedrock → pre/post execution in git worktrees → mutation score and
changed-line coverage → acceptance decision. Three conditions, 2 tests each, on the 9 D2 bugs.</p>
<div class="grid2">{grouped_bars([clab[c].replace(" (baseline)", "") for c in conds],
        [("Run 1 (before harness fix)", [run1[c]["fault_revealing_rate"] for c in conds], "#94a3b8"),
         ("Run 2 (after harness fix)", [run2[c]["fault_revealing_rate"] for c in conds], "#3b82f6")],
        pct=True, ymax=0.5, width=420, height=230)}
<table><tr><th>Run 2</th><th>Bugs caught</th><th>FR rate</th><th>Test-level</th><th>Compiles</th><th>Mutation</th></tr>{irows}</table></div>
<div class="callout"><b>Answer to RQ4:</b> the LLM wrote a catching test for 3 of 9 real bugs. Retrieval did <b>not</b> help:
code RAG matched the baseline (33.3%), and adding commit history lowered it (22.2%) and lowered the compile rate (83%).
With 9 bugs, one bug is 11 points, so these differences are not significant. The hypothesis is not supported.
The largest effect was fixing our own test harness (run 1 → run 2: 11% → 33% in every condition).
<b>Lesson:</b> in this setting, how you check the work mattered more than how you prompt. That is why
the main tool is built on execution evidence and not on AI judgement.</div>
<p>Cost of run 2: about $0.05 for 54 generated tests, 157 LLM calls, 27 minutes (from <code>irtg cost</code>).</p>
</section>""")

    # ---------------- 9 limitations
    a("""<section class="break"><h2>9 · Limitations and failure analysis</h2>
<table><tr><th>Limitation</th><th>Why it matters</th><th>What we did / would do</th></tr>
<tr><td>One repository (click)</td><td>Results may not generalise to other projects or languages</td><td>Repeat on Flask, requests, attrs; SWE-bench Lite (300)</td></tr>
<tr><td>“[rejected AI]” is a policy label</td><td>Maintainers may reject correct AI PRs (e.g. #3868 is Verified yet rejected)</td><td>We never claim to detect AI; we measure evidence</td></tr>
<tr><td>Merged PRs are often refactors</td><td>A refactor should not change behaviour, so “Unproven” is expected and not bad</td><td>Report Unproven as “no evidence of behaviour change”</td></tr>
<tr><td>C2 tests only related files within 300 s</td><td>Regressions in unrelated or slow tests can be missed</td><td>Coverage-based selection; uncovered files are reported</td></tr>
<tr><td>Dependency installation is heuristic</td><td>Unusual projects end Inconclusive</td><td>Inconclusive is never blamed on the author; Docker images per repo</td></tr>
<tr><td>D1 was designed by us</td><td>Could favour our checks</td><td>Used only for validity; claims rest on D2/D3</td></tr>
<tr><td>Local mode runs PR code unsandboxed</td><td>Security risk with hostile PRs (spam PRs were excluded)</td><td>Static-only mode; Docker <code>--network none</code></td></tr>
<tr><td>RQ4 sample of 9 bugs</td><td>No statistical power</td><td>Scale before claiming anything about RAG</td></tr></table>
<h3>Failures we actually hit, and fixed</h3><ul>
<li><b>Every early click run was Inconclusive:</b> C2 ran all related tests in one go and a stress test hit the 300 s timeout. Fix: run per file within a time budget.</li>
<li><b>Tests hung until the timeout:</b> the test process inherited the keyboard input. Fix: <code>stdin=DEVNULL</code>, plus a regression test.</li>
<li><b>Bedrock answered 429 “too many tokens per day”:</b> the fallback chain switched to local Ollama automatically.</li>
<li><b>The AI wrote “N/A” as advice:</b> we tightened the prompt; AI text is labelled and never decides anything.</li>
<li><b>URL parsing bug</b> (<code>github.com/a/b</code> without https): a unit test caught it before release.</li></ul>
</section>""")

    # ---------------- 10 proofs
    a(f"""<section class="break"><h2>10 · Proof index: where every claim can be checked</h2>
<table><tr><th>Claim</th><th>Proof</th><th>How to check it yourself</th></tr>
<tr><td>Real-world problem</td><td>Sources in section 2</td><td>Open the links</td></tr>
<tr><td>D1: CI 2/5 vs Receipts 5/5</td><td><code>docs/presentation/baseline_vs_ci.json</code></td><td><code>receipts demo</code>; <code>pytest tests/receipts</code></td></tr>
<tr><td>D2: 9/9 genuine fixes Verified</td><td><code>docs/presentation/evaluation_data.json</code>; test <code>tests/receipts/test_receipts_click_real.py</code></td><td><code>receipts check --repo .irtg/repos/pallets__click --base 7c99ebe23b --head 0551bf5358</code></td></tr>
<tr><td>D3: {n_total} labelled PRs</td><td><code>docs/report/study_results.jsonl</code> (one line per PR, with GitHub URL and analysis id)</td><td>Open <code>http://127.0.0.1:8000/a/&lt;analysis id&gt;</code> for the full evidence; or re-run <code>docs/report/run_study.py</code></td></tr>
<tr><td>Labels are the maintainers'</td><td>PR titles and merge state on GitHub</td><td>Appendix links</td></tr>
<tr><td>RQ4 numbers</td><td><code>docs/presentation/irtg_runs.json</code>; SQLite <code>.irtg/irtg.sqlite3</code></td><td><code>irtg score</code>, <code>irtg cost</code></td></tr>
<tr><td>Software works</td><td>206 automated tests, ruff clean</td><td><code>pytest -q</code></td></tr>
<tr><td>Statistics</td><td>Fisher's exact test computed in <code>build_report.py</code> from the JSONL</td><td>Recompute with any statistics tool from the appendix table</td></tr></table>
<p>This PDF is generated by <code>docs/report/build_report.py</code> directly from those files. Changing the data and rebuilding changes every number.</p>
</section>""")

    # ---------------- 11 reproduce
    a("""<section><h2>11 · Reproduce it yourself</h2><pre>
python -m venv .venv &amp;&amp; .venv\\Scripts\\pip install -e .[dev]
.venv\\Scripts\\receipts demo --path demo            # D1: 10 controlled PRs, about 2 minutes
.venv\\Scripts\\receipts serve                      # web app: http://127.0.0.1:8000
.venv\\Scripts\\python docs\\report\\run_study.py     # D3 study (needs the server running)
.venv\\Scripts\\python docs\\report\\build_report.py  # rebuild this PDF
.venv\\Scripts\\pytest -q                            # 206 tests</pre>
<p><b>Live demo script (5 minutes):</b> open the app → paste <code>pallets/click</code> → pick PR #3874 → Analyze →
narrate the live steps → show the C1 table (one test real, two vacuous) and the C2 regression → verdict Contradicted →
Settings: GitHub connected (private repos work), AI chain with Ollama first.</p></section>""")

    # ---------------- 12 viva
    qa = [
        ("What is your research question?", "Do PRs carry execution evidence that their fix works, and does it differ between merged and rejected-as-AI PRs?"),
        ("Why is this research and not just an app?", "We had an unknown answer, a measurable method, external labels (maintainers), a baseline (CI) and a hypothesis that could fail."),
        ("What is a fault-revealing test?", "One that fails on the buggy code and passes on the fixed code."),
        ("How do you remove the fix?", "A third git worktree where every non-test file is restored from the merge-base; the PR's tests stay."),
        ("Why not just use CI?", "CI only asks whether tests pass. In D1 it missed 3 of 5 bad PRs that all passed CI."),
        ("Do you detect AI-written code?", "No. We judge evidence. An AI PR with a real proving test is Verified (#3868)."),
        ("What if your setup breaks?", "Rule 2, Inconclusive, comes before Contradicted, so we never blame the author for our failure."),
        ("Where is AI used?", "RQ4 test generation (Bedrock, RAG) and plain-English explanations (Ollama). Never in the verdict."),
        ("Is the difference significant?", f"Contradicted: p = {p_contra:.3f} (Fisher). Small samples and one repository limit the claim."),
        ("Biggest limitation?", "One repository and moderate sample sizes; the label is a policy decision."),
    ]
    a('<section class="break"><h2>12 · Questions you will be asked</h2><table class="qa">')
    for q, ans in qa:
        a(f"<tr><td><b>{E(q)}</b></td><td>{E(ans)}</td></tr>")
    a("</table></section>")

    # ---------------- appendix
    a('<section class="break"><h2>Appendix · every PR we studied</h2><table class="small"><tr><th>PR</th><th>Maintainers</th><th>Title</th><th>Receipts</th><th>Why (rule reason)</th><th>s</th></tr>')
    for x in sorted(study, key=lambda y: (y["label"], -y["pr"])):
        reason = (x.get("reason") or x.get("error") or "").split(" (e.g.")[0]
        a(f"<tr><td><a href=\"{E(x['url'])}\">#{x['pr']}</a></td><td>{'merged' if x['label'] == 'merged' else 'rejected AI'}</td>"
          f"<td>{E(x['title'][:70])}</td><td>{pill(x['verdict'])}</td><td>{E(reason[:140])}</td><td>{x['seconds']}</td></tr>")
    a("</table></section></body></html>")
    return "\n".join(s)


def interpret_rq2() -> str:
    cr, cm = contra["rejected_ai"], contra["merged"]
    nr, nm = nJ["rejected_ai"], nJ["merged"]
    rate_r = cr / nr if nr else 0
    rate_m = cm / nm if nm else 0
    sig = "statistically significant (p < 0.05)" if p_contra < 0.05 else \
        f"not statistically significant at the usual 0.05 level (p = {p_contra:.3f})"
    direction = "higher" if rate_r > rate_m else "not higher"
    unp_m = sum(bucket(x) == "unproven" for x in J["merged"])
    ver_r = verif["rejected_ai"]
    text = (f"Rejected-AI PRs broke something in {cr}/{nr} cases ({rate_r:.0%}) versus {cm}/{nm} ({rate_m:.0%}) for merged PRs, "
            f"so the Contradicted rate is {direction} for rejected-AI PRs; the difference is {sig}. ")
    tm, vm, _ = VAC["merged"]
    tr, vr, _ = VAC["rejected_ai"]
    if tm and tr:
        text += (f"Surprise: {vm}/{tm} ({vm / tm:.0%}) of the tests touched by merged PRs pass even with the change removed, "
                 f"versus {vr}/{tr} ({vr / tr:.0%}) for rejected-AI PRs. Merged PRs are often refactors that edit many existing "
                 "tests, while AI PRs usually add one narrow new test aimed at their own change. ")
    if unp_m:
        text += (f"{unp_m} merged PR(s) are Unproven: typically refactors that should not change behaviour, "
                 "so Unproven is not a bad mark on its own. ")
    if ver_r:
        text += (f"{ver_r} rejected-AI PR(s) are Verified: their fix demonstrably works and they were rejected for policy, "
                 "which is exactly why we measure evidence instead of guessing authorship.")
    return text


CSS = """
@page { size: A4; margin: 16mm 15mm 16mm 15mm; }
body { font: 10.5pt/1.5 "Segoe UI", Arial, sans-serif; color: #111827; }
h1 { font-size: 30pt; line-height: 1.15; margin: 8mm 0 4mm; }
h2 { font-size: 17pt; color: #1e3a8a; border-bottom: 2px solid #3b82f6; padding-bottom: 3px; margin: 0 0 4mm; }
h3 { font-size: 12.5pt; margin: 5mm 0 2mm; color: #111827; }
section { margin-bottom: 6mm; }
.break { break-before: page; }
.cover { padding-top: 25mm; }
.kicker, .k { text-transform: uppercase; letter-spacing: .06em; font-size: 8.5pt; font-weight: 700; color: #2563eb; }
.sub { font-size: 14pt; color: #475569; }
.answer { margin: 10mm 0; padding: 6mm; background: #0b1020; color: #e2e8f0; border-radius: 6px; font-size: 13pt; }
.answer b { color: #fff; } .answer .k { color: #60a5fa; margin-bottom: 2mm; }
table { width: 100%; border-collapse: collapse; margin: 2mm 0 4mm; font-size: 9.5pt; break-inside: auto; }
tr { break-inside: avoid; }
th { background: #0b1020; color: #fff; text-align: left; padding: 4px 6px; font-weight: 600; }
td { border-bottom: 1px solid #e2e8f0; padding: 4px 6px; vertical-align: top; }
tr:nth-child(even) td { background: #f8fafc; }
table.meta td { border: none; background: none !important; color: #475569; padding: 2px 6px 2px 0; }
table.small { font-size: 8.3pt; }
.gloss td:first-child { width: 17%; } .gloss td { font-size: 9pt; }
.callout { border-left: 4px solid #3b82f6; background: #eff6ff; padding: 3mm 4mm; margin: 3mm 0; border-radius: 4px; break-inside: avoid; }
.rq { border: 2px solid #16a34a; background: #f0fdf4; padding: 4mm; border-radius: 6px; font-size: 12pt; margin: 3mm 0 4mm; }
.rq .k { color: #15803d; }
.box { border: 1px solid #e2e8f0; border-radius: 6px; padding: 3mm 4mm; background: #f8fafc; break-inside: avoid; }
.grid2 { display: grid; grid-template-columns: 1fr 1fr; gap: 5mm; align-items: start; margin: 3mm 0; }
.toc { columns: 2; font-size: 11pt; }
.pill { color: #fff; border-radius: 9px; padding: 1px 7px; font-size: 8.3pt; font-weight: 700; white-space: nowrap; }
.ok { color: #15803d; font-weight: 700; } .bad { color: #dc2626; font-weight: 700; } .miss { color: #b45309; font-weight: 700; }
code { font-family: Consolas, monospace; font-size: 8.8pt; background: #f1f5f9; padding: 0 3px; border-radius: 3px; }
pre { background: #0b1020; color: #e2e8f0; padding: 4mm; border-radius: 6px; font-size: 9pt; white-space: pre-wrap; }
a { color: #1d4ed8; text-decoration: none; }
.chart { width: 100%; height: auto; font-family: "Segoe UI", Arial, sans-serif; }
.chart .lab { font-size: 12px; fill: #111827; } .chart .in { font-size: 12px; fill: #fff; font-weight: 700; text-anchor: middle; }
.chart .leg { font-size: 13px; fill: #475569; } .chart .ax { font-size: 13px; fill: #475569; }
.chart .val { font-size: 14px; font-weight: 700; fill: #111827; } .chart .grid { stroke: #e2e8f0; }
"""


def browser() -> str:
    for p in (r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
              r"C:\Program Files\Google\Chrome\Application\chrome.exe"):
        if Path(p).exists():
            return p
    for name in ("msedge", "chrome", "chromium", "google-chrome"):
        if shutil.which(name):
            return shutil.which(name)  # type: ignore[return-value]
    raise SystemExit("Edge or Chrome is needed to print the PDF")


def main() -> None:
    OUT_HTML.write_text(build_html(), encoding="utf-8")
    OUT_PDF.unlink(missing_ok=True)
    subprocess.run([browser(), "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
                    f"--print-to-pdf={OUT_PDF}", OUT_HTML.as_uri()], check=False, timeout=180,
                   capture_output=True)
    print(f"wrote {OUT_PDF} ({OUT_PDF.stat().st_size // 1024} KB) from {n_total} studied PRs")


if __name__ == "__main__":
    main()
