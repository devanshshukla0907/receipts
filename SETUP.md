# Run Receipts on your laptop — A to Z

About 15 minutes the first time. Works on Windows, macOS and Linux.

## A. Install the basics (once)

| Tool | Why | Get it |
|---|---|---|
| **Python 3.11–3.13** | runs everything | https://www.python.org/downloads/ (Windows: tick “Add python.exe to PATH”) |
| **Git** | clones repos, makes the old/new copies | https://git-scm.com/downloads |
| **uv** (recommended) | builds test environments 10× faster | `pip install uv` |
| **Ollama** (optional, free local AI) | AI explanations + AI-written tests | https://ollama.com/download |
| **GitHub CLI** (optional) | one-click GitHub login in the app | https://cli.github.com |

Check: `python --version` and `git --version` both print a version.

## B. Get the code

```bash
git clone https://github.com/devanshshukla0907/receipts.git
cd receipts
git config --global core.autocrlf false     # important on Windows
```

## C. Create a virtual environment and install

**Windows (PowerShell)**
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1          # if blocked: Set-ExecutionPolicy -Scope CurrentUser RemoteSigned
pip install -e ".[dev]"
```

**macOS / Linux**
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Check: `receipts version` prints `0.1.0`.

## D. (Optional) Local AI with Ollama

```bash
ollama pull qwen2.5:7b-instruct-q4_K_M     # ~4.7 GB; smaller: qwen2.5:3b-instruct
```
Ollama runs in the background on `http://127.0.0.1:11434`. Without it the app still works;
AI explanations and AI-written tests are just skipped.

## E. (Optional) API keys

Copy the template and fill in only what you have. **Never commit `.env`** (git already ignores it).
```bash
cp .env.example .env        # Windows: copy .env.example .env
```
You can also add keys later in the web app: **Settings → AI providers → Add API key** (stored
encrypted on your machine). Free option: a Gemini key from https://aistudio.google.com/apikey.

## F. Quick test: 10 example PRs, no internet needed

```bash
receipts demo --path demo
```
About 2 minutes. It builds a small repo with a real bug and 10 kinds of PR and prints a verdict for
each (Verified, Unproven, Contradicted…).

## G. Start the web app

```bash
receipts serve
```
Your browser opens **http://127.0.0.1:8000**. Keep this terminal open. API docs: `/docs`.

## H. Analyze a real public PR

1. On **Analyze**, paste `pallets/click` (or any `owner/repo`, or a full PR link).
2. Pick a PR and click **Analyze**. Good first one: `https://github.com/pallets/click/pull/3874`.
3. Watch the live steps. The first PR on a repo takes ~1–2 min (it builds that repo's test
   environment); later PRs take ~20–60 s.
4. Read the verdict, the C1 table (tests on old vs new code), AI tests and the quality score.
5. **Download report (HTML)** to share it.

## I. Your own / private repos

**Settings → GitHub** → either **Use my GitHub CLI login** (after `gh auth login`) or paste a
fine-grained token (Contents: read, Pull requests: read). Then **My repos** lists your
public and private repositories.

## J. Analyze without GitHub (local branch)

Analyze → **Local repository** tab → path to a git repo, base branch (`main`), head branch.
Or from the terminal:
```bash
receipts check --repo path/to/repo --base main --head my-branch
receipts check --repo demo/calc --base main --head regression --format markdown --output report.md
```

## K. Safety (read this)

In **local** mode the PR's tests run on your computer. Only analyze PRs you would run yourself,
or switch **Settings → Execution → Mode** to **Static only** (never runs code) or **Docker**.

## L. Run the test suite

```bash
pytest -q          # ~4 minutes, ~200 tests
ruff check irtg tests
```

## M. Rebuild the report PDF / slides from the data

```bash
python docs/report/build_report.py        # needs Edge or Chrome installed
python docs/report/run_study.py           # re-run the 62-PR study (server must be running; ~1 h)
```

## Troubleshooting

| Problem | Fix |
|---|---|
| `receipts` not found | activate the venv (step C) |
| Port 8000 busy | `receipts serve --port 8010` |
| “Not found on GitHub” for a private repo | connect GitHub (step I) |
| Rate limit reached | connect GitHub (5,000 requests/hour instead of 60) |
| Verdict **Inconclusive** | the project's dependencies did not install; check the *Test environment* section of the analysis |
| AI chip shows “no provider ready” | start Ollama or add a key (steps D/E) |
| Windows: `Activate.ps1 cannot be loaded` | `Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` |
| Weird test failures on Windows | `git config --global core.autocrlf false`, then re-clone |

More: [docs/RECEIPTS.md](docs/RECEIPTS.md) (CLI, rules, JSON) · [docs/WEB_UI.md](docs/WEB_UI.md) (web app) ·
[SECURITY.md](SECURITY.md).

## N. Security checks and the AI jury

C6 scans only what the PR adds: Bandit (code), secret patterns, new dependencies against
osv.dev (CVEs, malicious packages, typosquats) and GitHub workflow risks. Uncertain findings
go to a jury of local models:

```bash
ollama pull qwen2.5:3b-instruct      # juror 1 (~1.9 GB)
ollama pull llama3.2:3b              # juror 2 (~2.0 GB)
ollama pull qwen2.5:7b-instruct-q4_K_M   # foreman, only asked when jurors disagree
python docs/report/security_eval.py  # benchmark: 16 vulnerable/safe PR pairs + 4 tricky cases
```
Demo PRs: `receipts demo` now includes `sec_secret`, `sec_risky`, `sec_dep`.
