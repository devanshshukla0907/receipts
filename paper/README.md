# Paper: Receipts (CSE2_G15)

Draft research paper and the experiments behind every number in it.

## Files

- `main.tex`: the paper (IEEEtran, 12pt, one column, template preamble).
- `references.bib`: 24 references. Entries with a `CHECK` note need their page range or venue confirmed on the publisher's page.
- `generated/`: tables, plot data and `numbers.tex` macros. Produced by `experiments/analyze.py`; do not edit by hand.
- `experiments/benchmark.py`: the SeededPR benchmark (8 subjects x 7 PR types = 56 PRs).
- `experiments/run_rq1.py`: Receipts vs CI status vs LLM reviewer, plus check ablations, output `results/rq1.json`.
- `experiments/run_rq2.py`: jury triage strategies, output `results/rq2.json`.

## Reproduce

```powershell
.venv\Scripts\python paper\experiments\run_rq1.py --runs 3   # needs IRTG_GEMINI_API_KEY in .env
.venv\Scripts\python paper\experiments\run_rq2.py --runs 3
.venv\Scripts\python paper\experiments\analyze.py
cd paper; tectonic main.tex
```

## Upload to Overleaf

Upload `main.tex`, `references.bib` and the whole `generated/` folder, keeping the folder name. Compile with pdfLaTeX or XeLaTeX.

## Before submission

- Fill in member names, roll numbers, the Overleaf link and the contribution statement.
- Rewrite the text in your own words and update the AI-use declaration to describe what you actually used.
- Open every reference and confirm it supports the sentence that cites it.
