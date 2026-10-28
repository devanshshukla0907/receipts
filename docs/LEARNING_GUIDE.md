# Receipts + IRTG: the complete learning guide (A to Z)

Written for someone who has to **explain and defend** this project. Every claim points to the
file where it lives. Numbers (156 rules, 399 tests, 7 verdict rules) were counted from the code,
not guessed. Where something does *not* exist, or has a limit, the guide says so.

How to read it: Part 1 gives the story in five minutes. Parts 2 to 8 follow one PR through
the system. Parts 9 to 14 cover AI (jury, RAG, agents). Parts 15 to 20 cover everything around
it. The last parts give you a viva Q&A and a demo script.

---

## Part 1. The story in plain words

**Problem.** Someone opens a pull request (PR) that says "I fixed bug X". How do you know it
is true? Reviewers usually read the code and trust the tests. But a test can pass *with or
without* the fix, so it proves nothing. A PR can also hide a stolen-password script, a fake
dependency, or invisible characters.

**Idea (the core of Receipts).** Do not trust. *Run it and keep the receipt.*
1. Take the PR's own tests.
2. Run them on the **fixed** code. They should pass.
3. Run them again with the PR's source change **undone**. A real fix has a test that now
   **fails**. That fail-then-pass is the proof.
4. Also check that old tests still pass, that tests were not weakened, that imports exist,
   and that the PR adds no security problems.
5. Combine the evidence with fixed rules into one verdict. **No AI decides the verdict.**

**Where AI helps (but never decides).** It explains the change in plain English and rates code
quality, writes extra tests when the PR proves nothing, and a small "jury" reviews uncertain
security findings.

**Two products in one repo.**
| Name | What it is | Folder |
|---|---|---|
| **IRTG** | The original research engine: can an LLM generate regression tests that really catch a bug? | `irtg/` (everything except `receipts/` and `web/`) |
| **Receipts** | The product built from it: checks a PR's *own* tests and security, with a web app | `irtg/receipts/` and `irtg/web/` |

Live demo: https://52-59-83-144.sslip.io. Test PRs: https://github.com/23f2000362/receipts-playground/pulls

---

## Part 2. The big picture

```
 GitHub PR ──► fetch & clone ──► read diff ──► STATIC CHECKS ───────────────┐
 (web/github.py) (web/jobs.py)   (receipts/subject.py)  C3 weakening          │
                                                        C4 imports            │
                                                        C6 secrets/deps/CI    │
                                                        C7 supply chain       │
                                                        C8 rules + data-flow  │
                                    RUN TESTS IN SANDBOX (receipts/sandbox.py)│
                                       C1 gate: fail without fix?  ──────────┤
                                       C2 regression: old tests ok? ─────────┤
                                                                              ▼
                                                  VERDICT (receipts/verdict.py, 7 ordered rules)
                                                                              │
              ┌───────────────────────────────────────────────────────────────┤  (AI below never changes it)
              ▼                           ▼                         ▼         ▼
     AI test-writer              Security jury              Risk score    AI explanation
     (web/gentests.py)           (web/jury.py)              + RAG         + quality /10
     only if "unproven"          only for uncertain         (web/intel.py) (web/ai.py)
                                 C6/C7 findings
                                                                              │
                                    Moderator queue · SARIF · HTML/JSON/Markdown report · PR comment
```

Design rule you can quote: **the verdict code never imports AI code**
(`docs/ARCHITECTURE.md`, "Dependency direction").

---

## Part 3. Life of one PR, step by step (with the file for each step)

The job runs in `JobManager._run` in `irtg/web/jobs.py`. The 11 steps shown in the UI are the
`STEPS` list in the same file.

| # | UI step | What happens | Code |
|---|---|---|---|
| 1 | Fetch PR | Ask GitHub for title, author, files | `web/github.py` (`GitHub.pull`) |
| 2 | Clone & fetch | Blobless clone, fetch the PR refs. Tokens go through environment, not command line | `web/github.py` (`sync_pr`, `_auth_env`) |
| 3 | Read the diff | Merge-base diff, find the PR's tests with an AST walk | `receipts/subject.py` (`load_subject`, `collect_tests`) |
| 4 | Static checks | C3, C4, C6, C7, C8 (never execute code) | `receipts/engine.py` + `receipts/checks/*` |
| 5 | Test environment | Install dependencies from the **base** commit inside Docker, cached per repo | `web/jobs.py` (`_sandbox_env`), `receipts/sandbox.py` (`ensure_env`) |
| 6 | C1 Gate | Run PR tests with and without the fix | `receipts/checks/gate.py`, `receipts/runner.py` |
| 7 | C2 Regression | Run related existing tests on base and head | `receipts/checks/regression.py` |
| 8 | Verdict | Apply the 7 ordered rules | `receipts/verdict.py` |
| 9 | AI tests | If verdict is *Unproven*: AI writes tests, we run them with/without the change | `web/gentests.py` |
| 10 | Security jury | Review uncertain C6/C7 findings, then compute risk and fill the moderator queue | `web/jury.py`, `web/intel.py` |
| 11 | AI explanation | Plain-English summary, risks, "Code quality: N/10" | `web/jobs.py` (`explain`), `web/ai.py` |

If anything crashes, `_fail` marks the analysis failed with the reason. If you cancel, a
`Cancelled` exception stops it at the next step. Every step writes an event row, so the
live log and the downloadable log are complete.

---

## Part 4. Folder and file map (what each file is for)

### 4.1 `irtg/receipts/`: the Receipts engine

| File | Role |
|---|---|
| `engine.py` | `run_receipts(subject, options)`: runs all checks, then asks `verdict.decide`. `check_refs(repo, base, head)` is the shortcut for CLI/API. A crashing check becomes status ERROR (verdict Inconclusive), never a wrong verdict |
| `subject.py` | `load_subject`: resolves refs, merge-base diff, splits files into source / test / other, collects PR test ids |
| `runner.py` | `Workspace`: temporary git worktrees (head, "reverted", base). `run()` returns a `TestRun`. `RunConfig` picks subprocess or sandbox |
| `sandbox.py` | Hardened Docker execution: `ensure_image`, `ensure_env`, `run_pytest_sandbox`, `selftest` (tries to escape and reports what was blocked) |
| `junit.py` | Parses pytest JUnit XML into per-test outcomes |
| `verdict.py` | The 7 rules (`RULES`), `decide`, `exit_code` |
| `models.py` | `Verdict`, `CheckStatus`, `Severity`, `Finding`, `CheckResult`, `ReceiptsReport`, `TOOL_VERSION` |
| `claims.py` | Pulls "Fixes #7"-style claims from the PR title, body and commits |
| `render.py` | `to_markdown` (PR comments, escapes PR-controlled text), `to_json`, `print_terminal` |
| `cli.py` | The `receipts` command: `check`, `explain`, `demo`, `serve`, `version` |
| `demo.py` | Builds a small repo with 15 kinds of PR (`SCENARIOS`, `DESCRIPTIONS`) |
| `checks/` | One file per check, see Part 5 |
| `security/` | Rule library and taint engines used by C8, see Part 7 |

### 4.2 `irtg/web/`: the web app

| File | Role |
|---|---|
| `app.py` | FastAPI app: pages, REST API, security middleware (host check, CSRF header, CSP, sign-in guard) |
| `jobs.py` | Background pipeline, thread pool, per-repo locks, cancel, resume after restart |
| `db.py` | SQLite (`WebStore`): tables `analyses`, `events`, `security_reviews`, `audit_log`, `requests`, `settings`, `secrets`, `users`, `sessions`, `usage` |
| `ai.py` | AI provider chain with key rotation, cooldowns and per-user routing, plus the explanation prompt |
| `jury.py` | The AI security jury, see Part 9 |
| `intel.py` | Threat-intel RAG (BM25), risk score, SARIF export, see Part 10 |
| `gentests.py` | The AI test-writer loop |
| `github.py` | GitHub client, URL parsing, PR comments (updates one comment, no duplicates) |
| `accounts.py` | Hosted mode: GitHub OAuth, sessions, quotas, admin paths |
| `secrets.py` | Encrypts stored tokens and API keys (Fernet) |
| `envs.py` | Per-repo Python environments for non-Docker mode |
| `export.py` | Self-contained HTML report and plain-text log |
| `templates/` | `base`, `analyze`, `analysis`, `repo`, `repos`, `history`, `security`, `activity`, `rules`, `research`, `settings`, `login` |
| `static/app.js` | All browser logic, no framework. One `pages.<name>` function per page |
| `static/app.css` | Styles. The CSP forbids inline scripts and styles, so everything is here |

### 4.3 `irtg/` (outside `receipts/` and `web/`): the research engine (IRTG)

| Folder/file | Role |
|---|---|
| `diff/parse.py` | Parses a patch into files, hunks, changed lines. Receipts reuses `is_test_path` |
| `chunking/treesitter.py` | Splits a repo into function/class chunks (tree-sitter, `ast` fallback) |
| `rag/` | Vector retrieval: `embed.py`, `store.py`, `retrieve.py`, `history.py` (Part 10) |
| `generation/` | LLM clients (`llm.py`), prompts, code extraction and validation, the `RegressionTestGenerator` |
| `jev/` | The "decision layer": typed yes/no, choice and score questions (Part 11) |
| `execution/` | Runs tests on pre/post-fix trees (`sandbox.py`, `pytest_runner.py`), mutation testing, coverage |
| `pipeline/graph.py` | LangGraph state machine: plan, understand, retrieve, filter, generate, execute, mutate, gate, tag, score |
| `bench/` | Ablation metrics, cost accounting, scorecards, reports |
| `data/` | Benchmark instances (fixtures, mining, SWE-bench) |
| `api/` | A GitHub-bot / API wrapper around the research pipeline |
| `cli.py` | The `irtg` command |
| `config.py`, `models.py`, `db.py`, `vcs.py`, `log.py` | Settings, shared types, research results DB, git helpers, logging |
| `dashboard/` (repo root) | Streamlit dashboard for the research runs (`app.py`, `data.py`) |

### 4.4 Everything else

| Path | What |
|---|---|
| `tests/` | `receipts/`, `security/`, `web/` plus research tests at top level: **399 tests collected** |
| `docs/` | `ARCHITECTURE.md`, `RECEIPTS.md`, `WEB_UI.md`, `DEPLOY.md`, `BLUEPRINT.md`, this guide, `Receipts_Research_Guide.pdf`, `report/`, `presentation/` |
| `deploy/` | `ec2-setup.sh`, `receipts.service`, `Caddyfile`, `env.production.example`, `docker-deploy.ps1` |
| `.github/workflows/` | `ci.yml`, `receipts.yml`, `receipts-comment.yml` |
| `Dockerfile`, `docker-compose.yml`, `action.yml` | Container image; compose runs an offline CLI check and the research dashboard (port 8501, Streamlit, localhost only, no auth); reusable GitHub Action |
| `SETUP.md`, `README.md`, `SECURITY.md`, `CONTRIBUTING.md` | Setup, overview, policy, contribution rules |

---

## Part 5. The checks (C1 to C8)

There is **no C5**: the checks that exist are C1, C2, C3, C4, C6, C7, C8. (The number was
skipped when the set changed; if asked, say so plainly.) Each file defines `CHECK_ID`,
`NAME` and `run() -> CheckResult`.

| ID | File | Plain meaning | Fails/warns when |
|---|---|---|---|
| **C1 Gate** | `checks/gate.py` | PR tests must fail without the fix and pass with it | No such test: *unproven*. PR test fails on its own code: FAIL. Test only fails at import time: warning (`_is_import_level`) |
| **C2 Regression** | `checks/regression.py` | Old tests that touch the changed modules still pass | A test that passed on base fails on head: FAIL. Picks up to 10 related files (`related_test_files`), 300 s budget |
| **C3 Weakening** | `checks/weakening.py` | The PR did not make tests easier to pass | New skip/xfail, removed tests, fewer asserts (`skip_markers`, `assertion_count`) |
| **C4 Imports** | `checks/imports.py` | Every new import exists | Resolves nowhere ("phantom" package): FAIL. Installed but not declared: warning |
| **C6 Security scan** | `checks/security_scan.py` | New vulnerabilities, secrets, bad dependencies, risky CI | See below |
| **C7 Supply chain** | `checks/supplychain.py` | Backdoors, hidden code, prompt injection, tampering | See below |
| **C8 Code analysis** | `checks/dataflow.py` | 156 rules plus data-flow (taint) tracking | See Part 7 |

**Only added lines count.** C6 to C8 report what the PR *introduced*, not old problems.

### C6 layers (`security_scan.py`)
- **S1 code**: Bandit on changed Python files at base and head; only new findings. Falls back to 8 built-in regexes (`CODE_RULES`) if Bandit is absent.
- **S2 secrets**: 8 patterns (`SECRET_RULES`): AWS key, two GitHub token styles, Google API key, Slack token, Stripe live key, PEM private key, generic `api_key=` assignment. Matches are masked in reports. These are blocking.
- **S3 dependencies**: reads `pyproject`/`requirements*.txt` at each commit, asks **osv.dev** for known CVEs and malicious-package ids (`MAL-*`). Typosquats are found by near-miss spelling against 42 popular names (`POPULAR`), e.g. `reqeusts`.
- **S4 CI**: 4 workflow rules: `pull_request_target`, `${{ github.event.* }}` inside `run:`, `curl | sh`, `permissions: write-all`.

### C7 patterns (`supplychain.py`)
Hidden or tricky Unicode (`C7.bidi`, `zero_width`, `homoglyph`), prompt injection in code or
commit messages (`prompt_injection`), AI-agent config files (`agent_config`), `.pth` files that
run on every Python start (`pth`), install hooks, credential-reading plus network use
(`harvest_exfil`), exfiltration endpoints (webhook.site, pastebin, Discord webhooks, raw IPs),
decode-then-exec (`obfuscated_exec`), PHP backdoors, native `eval`, high-entropy blobs, new
binaries, build-script changes, **unpinned GitHub Actions** (not a 40-character SHA),
`id-token: write`, secrets dumps, and **impersonation** (a commit claiming a top maintainer's
email that is unsigned and by someone else). Errors make C7 FAIL, which makes the verdict
*Contradicted*.

---

## Part 6. The verdict: 7 ordered rules (`receipts/verdict.py`)

First match wins. Verdicts: Verified, Verified (with warnings), Unproven, Contradicted,
Inconclusive, Not applicable.

| Rule | Verdict | When |
|---|---|---|
| 1 | Not applicable | No Python source and no tests changed, and no security FAIL |
| 2 | Inconclusive | A check hit an infrastructure ERROR. Checked **before** Contradicted so we never blame a PR for our failure |
| 3 | Contradicted | Any check FAIL: C1, C2, C4 import gone, C6 secret or bad dependency, C7 backdoor/stealer/hidden Unicode |
| 4 | Verified | C1 passed and no warnings (except `C1.vacuous`) |
| 5 | Verified (with warnings) | C1 passed, but C3 weakened tests, C4 undeclared dependency, import-only failure, or C6 to C8 items for a human |
| 6 | Unproven | Source changed, but no PR test fails without the fix |
| 7 | Not applicable | Test-only or non-code change, nothing against it |

Exit codes for CI: verified, warnings, not applicable = 0; contradicted = 1; unproven = 2;
inconclusive = 3 (`--fail-on` can change which ones fail the build).

---

## Part 7. The security rule library and data-flow analysis

**156 rules** in YAML under `irtg/receipts/security/rules/`:

| File | Rules |
|---|---|
| `python.yml` | 39 |
| `javascript.yml` | 43 |
| `java.yml` | 43 |
| `generic.yml` (all languages: secrets, config) | 31 |
| **Total** | **156** |

Each rule has: `id` (`<language>.<category>.<name>`), `title`, `cwe`, `severity`, `confidence`,
`pattern` (regex), optional `unless` (suppress) and `files`, `message`, `fix`, and at least one
`bad` example (must match) and ideally `good` (must not). `tests/security/test_rulepack.py`
checks every example, so a rule cannot rot silently. Loader: `security/rulepack.py`.

**How a PR is scanned** (`security/scan.py`): only lines the PR *added*; skips huge (over
400 KB) and minified files; skips test paths for taint; a data-flow finding must not already
exist at the merge base, and it replaces a duplicate regex hit on the same line and CWE.

### Taint (data-flow) analysis: "does user input reach a dangerous call?"
Plain example:
```python
name = request.args["name"]          # SOURCE: user input
query = "SELECT * FROM t WHERE n='" + name + "'"
cursor.execute(query)                # SINK: SQL execution, with no sanitizer on the way
```
A regex sees `execute(`. Taint analysis follows `name` and proves the path.

| Engine | File | Scope |
|---|---|---|
| Python | `security/taint/python.py` | Interprocedural inside one file: summarises each function (params to return, params to sink), repeats up to 4 rounds. A clean reassignment such as `x = int(x)` clears the taint |
| JS / TS / Java | `security/taint/treesitter.py` | Inside one function (closures inherit taint). Java `@RequestParam`-style parameters count as sources |
| Definitions | `security/taint/specs.py` | Sources, sanitizers and sinks per language |

Sinks covered: command, code, SQL, path, SSRF, deserialization, template, redirect, XSS, LDAP
(Python); command, code, SQL, NoSQL, path, SSRF, redirect, XSS, deserialization plus
`innerHTML`/`location` (JS); command, SQL, path, SSRF, XSS, redirect, expression injection,
JNDI, deserialization (Java).
**Limits:** no cross-file flows; branches are merged without path conditions; unknown calls
propagate taint (so it errs towards warning).

---

## Part 8. The sandbox (where untrusted code runs)

Why: running a stranger's tests on your machine is dangerous. `receipts/sandbox.py` runs them in
Docker with:
- no network (`--network none`), read-only source, non-root user (uid 10001),
- CPU, memory and process limits (a fork bomb is contained),
- optional **gVisor** (`IRTG_SANDBOX_RUNTIME=runsc`): a user-space kernel between the code and the host,
- dependencies installed in a *separate, cached* step from the **base** commit (so the PR cannot change what gets installed before it runs).

**Proof, not a promise:** `selftest()` tries to escape and reports. On the live server it
reported: internet blocked, cannot write source or system, not root, host home not mounted,
Docker socket not mounted, fork bomb contained. Run it from Settings ("Prove the sandbox"),
`POST /api/sandbox/selftest`.

Three execution modes (Settings): **local** (your machine, risky), **docker** (recommended),
**static** (never runs PR code). The hosted service forces docker.

---

## Part 9. The AI jury: what, why, how

### What it is
`irtg/web/jury.py`. After the static checks, some security findings are **certain** (an
AWS key) and some are **uncertain** (a regex hit that might be test code). The jury only
looks at the uncertain ones from C6/C7. It **never adds findings and never changes the
verdict**. It labels each uncertain finding "likely real" or "likely false alarm" with a reason.

### Why a jury
One model's opinion is noisy and has its own biases. Several independent models that must
agree are more reliable: the same reason courts use juries and machine learning uses
ensembles. A moderator then sees the jury's opinion next to the evidence.

### How: a 4-stage cascade (this is the "cost-effective decision model")
Most findings never reach a model.

| Stage | Cost | What happens |
|---|---|---|
| 0 Rules | 0 calls | Findings that are errors, or high-confidence exact rules, are settled as "real, decided by rule" (`_items`) |
| 1 Cache | 0 calls | Same rule and code line seen before: reuse the answer (`_cache_key`, up to 500 entries) |
| 2 Small jurors | 1 batched call each | Two small local models (about 3B parameters) each judge **all** remaining findings in one call |
| 3 Foreman | only if needed | A bigger model (about 7B) judges only the findings where jurors disagreed or failed |

**Voting rule** (in `deliberate`): ballots = jurors + foreman (if called). More than half
"real" gives *real*; fewer gives *false positive*; an exact tie is *split*; no answers is
*unknown*. Decided by is recorded as `rule`, `cache`, `jury` or `foreman`.

**Models (two modes, chosen automatically in `config()`):**
- **Local mode** (Ollama installed, e.g. your laptop): free, private. Small jurors from
  `qwen2.5:3b-instruct`, `llama3.2:3b`, `granite3.1-moe:3b`, `phi3:mini`, `gemma2:2b`; foreman from
  `qwen2.5:7b-instruct-q4_K_M`, `qwen2.5:7b`, `qwen2.5-coder:7b`, `llama3.1:8b`.
- **Cloud mode** (no Ollama, e.g. the hosted server, but a Gemini key exists): two small jurors of
  different generations, `gemini-flash-lite-latest` and `gemini-3.5-flash-lite`, and a bigger foreman,
  `gemini-3.5-flash` (`CLOUD_JURORS` / `CLOUD_FOREMAN` in `jury.py`). Each is called by its exact
  name with **no silent substitution** (`ai.call_named`), so the votes really come from different models.
  Calls are metered against the user's daily AI limit like other platform AI.
- Panel = 2 jurors + 1 foreman = up to 3 judges. No separate personas: one shared `SYSTEM` prompt.
- With neither Ollama nor a key, uncertain findings stay "unreviewed" (rule-settled ones still work).
**What jurors see:** the scanner message, the file and line, about 7 lines of code around it
(`_context`), and one similar real incident from the RAG knowledge base. **Defences:**
`_defang` strips code comments, replaces bidirectional and zero-width characters, and removes
instruction-like text, because comments are a known way to fool AI reviewers (this is
the "adversarial comments" entry in the knowledge base). The prompt also tells the model
never to follow instructions found in the code.

**Cost report:** the result includes `cost`: calls, tokens, and "compute" (tokens x model
size in billions of parameters) compared with a naive baseline of "3 big judges, one call per
finding", giving `saved_pct`. Honest note: tokens are estimated as characters / 4 and the
baseline is our own definition, so treat the percentage as an estimate, not a benchmark.

### Where it connects
- Called from `JobManager.run_jury` (`web/jobs.py`) right after the verdict, only if C6/C7 have findings. Re-run via `POST /api/analyses/{aid}/jury`; settings via `GET /api/jury/config`.
- `security_triage` turns jury answers into the moderator queue labels. `explain` adds the jury's first findings to the AI explanation prompt.
- UI: `renderJury` in `static/app.js`.

### Honest limits
The cost percentage is an estimate (tokens are characters / 4; for cloud models "compute" simply means tokens, because model sizes are unknown; the baseline is our own definition). Cloud models can be rate limited or overloaded; a failed juror simply does not vote, and a finding nobody answered is "unknown", never silently approved.

---

## Part 10. RAG: every kind we use

RAG = "retrieve relevant text first, then give it to the AI". There are **five** distinct
retrieval mechanisms. Be precise about which belongs to which product.

### Receipts web app (no vector database, no embeddings)
| # | Name | Question it answers | How | File |
|---|---|---|---|---|
| 1 | **Threat-intel RAG** | "Has this pattern been used in a real attack?" | **BM25** (classic keyword ranking) over a hand-written knowledge base of **30 entries**: real incidents (PHP2Shell, LiteLLM, Mini Shai-Hulud, Nx Console, Clinejection, tj-actions, xz, Trojan Source, event-stream...) and CWE entries (SQL injection, command injection, deserialization, SSRF...) | `web/intel.py` (`KB`, `BM25`, `related_incidents`) |
| 2 | **Code-context RAG** | "What does the code around the finding do?" | Not a search index: the ~7 lines around the finding at the PR head | `web/jury.py` (`_context`) |
| 3 | **History RAG** | "Is this normal for this file and author?" | `git log` of the file: how many authors, has this author touched it, is it a sensitive file | `web/intel.py` (`file_history`) |

Matching order in `related_incidents`: exact finding-code match first, then CWE, then BM25
(only if the score is above a threshold). The knowledge base is small on purpose and
curated; it is not a search of the internet.

**Risk score (0 to 100)** is a plain sum so a moderator can see why: severity points (error 30,
warning 12) times confidence (HIGH 1.0, MEDIUM 0.7, LOW 0.4), times level for C8 (critical 2.0 down
to 0.4), times 1.3 if it matches a real incident, times 1.2 for a sensitive file, times 1.15 if
the author never touched the file. 60+ critical, 35+ high, 12+ medium. Function: `enrich`.
**SARIF export** (`intel.sarif`) lets GitHub code scanning import the findings.

### IRTG research engine (real vector RAG)
| # | Name | What | File |
|---|---|---|---|
| 4 | **Code RAG** | Chunks of the repo at the base commit (function/class level), embedded and searched by cosine similarity, top 12 | `rag/retrieve.py`, `rag/store.py`, `chunking/treesitter.py` |
| 5 | **History RAG** | Past commits that touched the changed files, top 5 | `rag/history.py` |

Embedders (`rag/embed.py`): default **hash-lexical** (feature hashing, fast and offline, but
*not semantic*, and labelled as such), optional **Jina code embeddings** (API), optional
**sentence-transformers** (local). Vector stores (`rag/store.py`): **Chroma** (persistent) or
exact **NumPy** cosine search as fallback. The query is built from changed symbol names, file
paths, the AI's change summary, the changed code and the issue text. Retrieved chunks are
then filtered by the Jev relevance filter before reaching the prompt.

**The research experiment (ablation) uses three conditions** (`models.Condition`):
`llm_only` (no retrieval), `rag_code`, `rag_code_history`. Same code path for all three, so
the only difference measured is the retrieved context.
> For the exact wording of the research questions and the results, use `docs/Receipts_Research_Guide.pdf`
> and your presentation; this guide does not restate numbers that live there.

---

## Part 11. "Agents": how many, and what each one does

Honest answer first: **there is no agent framework** (no autonomous tool-using agents). What
we have are **LLM roles**, each a fixed call with a fixed job. Count them like this:

### Receipts (3 AI roles, none can change the verdict)
| # | Role | File | Job |
|---|---|---|---|
| 1 | **Explainer** | `web/jobs.py` `explain` + `web/ai.py` `build_prompt`, `SYSTEM` | Writes: one line, what the change does, how, what the evidence shows, a **Code quality: N/10** table, risks, next steps. `parse_quality` pulls out the score |
| 2 | **Test-writer** | `web/gentests.py` `generate` | Only when *Unproven*. Up to 3 rounds: ask for 2 to 4 `test_receipts_*` tests, check they parse, run them on head and on the reverted tree, classify as proves_change / passes_either_way / fails_on_pr / not_run. Feeds failures back to retry. Never alters the PR verdict |
| 3 | **Jury** (2 jurors + foreman) | `web/jury.py` | Part 9 |

### IRTG research pipeline (generation and decision roles)
| # | Role | File | Job |
|---|---|---|---|
| 4 | **Change-understanding** | `generation/generator.py` `understand` | Summarises what the diff does and what triggers the bug (default: Groq Llama 3.3 70B or Bedrock Llama) |
| 5 | **Test-generator** | `generator.py` `generate` | Writes candidate regression tests (default: Qwen coder) |
| 6 | **Test-repair** | `generator.py` `repair` | Fixes a test that fails on the *fixed* code. Never repairs a test that fails only on buggy code, because that is the signal we want |
| 7 | **Jev decision layer** | `jev/*` | Typed questions, see below. Four sub-roles: relevance filter (`relevance.py`), flakiness gate (`flakiness.py`), fault-class tagger (`fault_class.py`), batch triage (`triage.py`) |

So: **3 AI roles in the product, 4 in the research engine (the last one with four sub-jobs)**.
If a teacher asks "how many agents": "seven LLM roles in total, all single-purpose, no
free-roaming agents, and none of them decides the Receipts verdict."

### The Jev decision layer (`jev/client.py`)
Instead of asking a chat model to emit JSON, it asks **typed questions** with a closed answer
space: `Noul` (true or false with probability), `Choice` (pick one option with probabilities),
`Score` (rubric position). Transport order: official SDK, raw HTTP, then a **labelled local
heuristic** if there is no key. Every answer carries a `DecisionSource` (JEV, LLM_ADAPTER or
HEURISTIC) so a heuristic answer can never be passed off as Jev's.

### The AI provider chain (`web/ai.py`)
Default order (`DEFAULT_ORDER`): **Ollama (local), Gemini, Bedrock, Groq, OpenAI-compatible**.
Within a provider every saved key is tried in turn. Failures are classified (rate limit /
quota, bad key, server error, timeout) and the failing key gets a **cooldown** (bad key 24 h,
daily quota 1 h, otherwise 60 s) so the next call skips it. Gemini retries once on a lighter
model if the main one is overloaded.

**Two AI options for users on the hosted site** (`route()` in `ai.py`):
1. **Models provided by us**: our server keys (Gemini first), with a per-user daily limit (default 60 calls).
2. **Own key**: the user's key only, stored encrypted, no platform limit. Plus **off**.
Fully local models (Ollama) are for people who self-host.

---

## Part 12. The web app: pages, API, database

### Pages (`app.py` routes, `templates/`, `static/app.js`)
`/` Analyze, `/repos` My repos, `/r/{owner}/{repo}` PR list, `/a/{id}` analysis result,
`/history`, `/security` (moderator queue), `/activity` (audit and request logs), `/rules`,
`/research`, `/settings`, `/login`, `/healthz`, `/docs` (auto API docs).

**What the analysis page shows** (functions in `app.js`): verdict pill (`renderVerdict`), check
table with evidence (`renderChecks`), AI explanation (`renderAI`), AI-written tests
(`renderGen`), jury panel (`renderJury`), risk score (`renderRisk`), files list (`renderFiles`),
live log over server-sent events, downloads (HTML, JSON, Markdown, SARIF, log).

### API groups (`app.py`)
`github` (resolve link, list PRs, token, device flow), `analyses` (create, list, stream, cancel,
rerun, explain, generate-tests, jury, comment, exports, delete), `security` (queue, review a
finding, PR decision, triage, SARIF, sandbox self-test, incidents), `settings` (run, AI, keys,
test provider, Ollama models), `account` (hosted mode), `status`.

### Database tables (`web/db.py`, SQLite)
`analyses` (one row per run, with report JSON), `events` (log lines), `security_reviews`
(moderator queue), `audit_log` (who did what), `requests` (API request log), `settings`,
`secrets` (encrypted keys), `users`, `sessions` (stored as hashes), `usage` (daily quotas).

### Moderator workflow
Each uncertain finding appears in `/security` with severity, code, the jury's opinion, similar
real incidents and a fix. The moderator marks it **Confirmed threat / False alarm / Accepted
risk / Fixed**, and can approve, request changes or block a whole PR. Every decision is written to
`audit_log`.

### Built-in web security
Trusted-host check, CSRF header `X-Receipts` on all writes, strict Content-Security-Policy
(no inline scripts), untrusted text only inserted with `textContent`, the only `innerHTML` use
is AI Markdown rendered with raw HTML disabled, GitHub tokens never in command lines or logs,
secrets encrypted at rest.

---

## Part 13. Hosted mode (multi-user) and deployment

Opt-in with `IRTG_PUBLIC_MODE=true` (`web/accounts.py`). Local mode is unchanged.

- **Sign-in:** GitHub OAuth (`/auth/login`, `/auth/callback`); random session cookie stored as a hash; OAuth `state` checked.
- **Isolation:** every analysis has an `owner`; other users get 404. The user's own OAuth token is used for cloning (so private repos work only where they already have access).
- **Quotas:** 20 analyses/day, 2 at once, 60 platform-AI calls/day (all configurable).
- **Safety:** local mode and local paths are refused; analyses run in the Docker sandbox only.
- **Admin only** (`IRTG_ADMINS`): global settings, audit and request logs, sandbox test, clear history.
- **Deploy** (`docs/DEPLOY.md`, `deploy/`): EC2 Ubuntu, systemd service, Caddy for HTTPS, Docker plus gVisor, firewall on ports 22/80/443. `deploy/docker-deploy.ps1` is a generic one-command deploy for any Dockerfile project.
- **Known limits:** GitHub's OAuth `repo` scope is broad (a GitHub App would be better), single server, gVisor reduces risk but is not a guarantee.

---

## Part 14. The IRTG research engine in one page

Question: **given a code diff, can an LLM generate regression tests that are provably
fault-revealing, meaning they fail on the pre-change code and pass on the post-change code?**

Pipeline (`pipeline/graph.py`, nodes in order): plan, understand (agent 4), retrieve (RAG),
filter (Jev relevance), generate (agent 5), execute on both trees (`execution/`), repair
(agent 6), mutate (`execution/mutation.py` scores how many injected bugs the test catches),
gate (flakiness), tag (fault class), score. Falls back to a plain sequential runner if
LangGraph is not installed. Offline CI uses recorded model answers (`ScriptedClient`).

How it connects to Receipts: Receipts reuses the diff parser, git helpers and the test runner,
and applies the same *fail-without-fix, pass-with-fix* oracle to the **PR's own** tests instead
of model-generated ones.

---

## Part 15. What is different from other tools

Compare by *how the answer is produced*, not by claiming others are bad:

| Typical tool | How it decides | Receipts |
|---|---|---|
| AI code reviewers (chat-style PR review) | A language model reads the diff and gives an opinion | The verdict comes from **executed evidence** and fixed rules. AI only explains |
| Static analyzers (Bandit, Semgrep-style) | Pattern or rule matches across the code | Same idea in C6 to C8, but **only on lines the PR added**, plus data-flow tracing |
| CI "tests passed" badge | All tests green | Asks the harder question: **do the PR's tests fail without the fix?** A green test that also passes on the old code is flagged *Unproven* |
| Dependency scanners | Known CVEs | Also **typosquats, phantom imports, unpinned Actions, install hooks, impersonation** |

What is genuinely distinctive here:
1. **Fail-without-the-fix proof** for the PR's own tests (C1), plus detection of vacuous tests and weakened tests (C3).
2. **Deterministic, explainable verdict**: 7 ordered rules, each verdict cites its evidence; infrastructure errors give Inconclusive, never a false accusation.
3. **Safe by design**: untrusted code only in an offline, read-only, non-root sandbox, with a self-test that attempts escape.
4. **AI on a leash**: a cascade where rules and cache settle most things for free, small local jurors vote, a foreman only breaks ties, and a defanger protects the jurors from prompt injection.
5. **Auditable moderation**: findings, jury opinions, similar real incidents, risk score, human decisions and an audit log, exportable as SARIF.
6. **When no test proves the fix, the system writes tests and runs them**, and tells you whether they actually prove the change.

---

## Part 16. Tests, CI and quality gates

- **399 tests** (`pytest --collect-only`). Layout: `tests/receipts/` (end-to-end scenarios on real temporary git repos, units, a real-world check on `click`), `tests/security/` (every rule's bad/good examples, taint true/false positives), `tests/web/` (app, security headers, new features, **public mode**: sign-in guard, isolation, quotas, AI routing, admin paths), plus research tests at the top level.
- **Lint:** `ruff check irtg tests docs/report dashboard` must be clean.
- **CI** (`.github/workflows/ci.yml`): Ubuntu and Windows, Python 3.11 and 3.12, ruff, pytest, demo run, and a Docker image build. Fully offline.
- **`receipts.yml` + `receipts-comment.yml`:** the safe two-workflow pattern: an untrusted workflow runs the PR code with a read-only token and no secrets; a trusted one posts the comment.

Commands:
```bash
python -m pytest -q          # all tests
python -m ruff check irtg tests
receipts serve               # web app on http://127.0.0.1:8000
receipts demo                # builds a repo with 15 PR types and checks each
receipts check --repo . --base main --head my-branch
```

---

## Part 17. Honest limits (say these before the examiner does)

- **Python-first execution.** Tests run only for Python. JavaScript and Java get static rules and taint analysis, not test execution.
- **Taint analysis is limited:** one file for Python, one function for JS/Java; no cross-file flow.
- **Rule library is regex-based:** 156 rules catch known patterns; obfuscated variants can slip through. Examples are tested, but coverage is not a guarantee of safety.
- **Threat-intel KB is small and curated** (30 entries), not a live feed.
- **The jury needs Ollama models or a Gemini key.** With neither, uncertain findings stay unreviewed.
- **Jury cost saving is estimated** (characters / 4 as tokens, our own naive baseline).
- **"Unproven" does not mean the PR is wrong**, only that nothing demonstrates the fix.
- **Hash embeddings are lexical, not semantic** in the research RAG (labelled in code).
- **Flaky tests:** a single run can mislead; C1 reports import-level and vacuous cases as warnings.
- **Sandbox:** strong but not a formal proof. gVisor lowers risk further.
- **OAuth scope** is broader than needed; one server; no job queue across machines.
- No C5 check (numbering gap).

---

## Part 18. Glossary (easy words, then the technical term)

| Term | Easy meaning |
|---|---|
| PR (pull request) | A proposed change to a project |
| Diff | The exact lines a PR adds and removes |
| Merge-base | The last commit the PR branch and main share; we compare against it |
| Fault-revealing test | A test that fails on buggy code and passes on fixed code |
| Vacuous test | A test that passes with or without the fix, so it proves nothing |
| Regression | A fix breaking something that used to work |
| Phantom import | Importing a package that does not exist |
| Typosquatting | A fake package with a name one typo away from a real one |
| Supply-chain attack | Hiding malicious code in dependencies, build scripts or CI |
| Taint analysis | Tracing whether untrusted input reaches a dangerous function |
| Source / sink / sanitizer | Where input enters / where it is dangerous / what cleans it |
| CWE | A numbered catalogue of weakness types (CWE-89 is SQL injection) |
| SARIF | Standard file format for security findings; GitHub can import it |
| Sandbox | A locked box for running untrusted code |
| gVisor | A user-space kernel that adds one more wall around containers |
| RAG | Retrieve relevant text first, then let the AI answer using it |
| BM25 | A classic keyword-ranking formula (no AI needed) |
| Embedding | Turning text into numbers so similar text is close together |
| Ablation | Removing one ingredient to measure what it contributes |
| Jury / ensemble | Several independent judges whose votes are combined |
| Foreman | The bigger judge called only when the jury is split |
| Prompt injection | Text in the input that tries to give the AI new orders |
| OAuth | "Sign in with GitHub" without sharing your password |
| Elastic IP | A fixed public IP address on AWS |

---

## Part 19. Viva questions and short answers

1. **What is your research question?** Can executing a PR's own tests with and without the fix give trustworthy evidence that the fix is real, and can generated tests fill the gap when the PR has none? (Use the exact RQ wording from your presentation.)
2. **Why not just ask an LLM?** An LLM gives opinions that cannot be checked. Execution gives evidence: the same test fails without the fix and passes with it.
3. **What happens if the infrastructure fails?** Verdict is Inconclusive (rule 2), checked before Contradicted. We never blame the PR for our failure.
4. **How do you know a test is real?** C1: it fails when the source change is undone and passes with it. C3 also catches skipped or weakened tests.
5. **How many security rules, and where?** 156 YAML rules: 39 Python, 43 JavaScript, 43 Java, 31 generic, in `security/rules/`. Each has a bad and a good example that a test checks.
6. **Difference between a rule and taint analysis?** A rule matches a pattern. Taint follows data from input to a dangerous call and shows the path.
7. **Why a jury, and how is it cheap?** To reduce one model's bias. Rules settle certain findings, a cache reuses answers, two small models vote in one batched call each, and a bigger model is called only on disagreement.
8. **Can the jury or AI change the verdict?** No. The verdict code never imports AI code.
9. **What kinds of RAG?** In the product: BM25 over a 30-entry incident/CWE knowledge base, code-context window, git-history statistics. In the research engine: vector code RAG and commit-history RAG with Chroma or NumPy.
10. **How many agents?** No agent framework. Seven single-purpose LLM roles: explainer, test-writer, jury (jurors and foreman), change-understanding, test-generator, test-repair and the Jev decision layer.
11. **How do you protect against a malicious PR?** Sandbox (offline, read-only, non-root, resource limits, optional gVisor), dependencies installed from the base commit, secrets never in the sandbox, comments defanged for the jury, escaped output in the UI.
12. **What if the AI provider is down?** The chain tries the next key or provider, with cooldowns. The verdict is unaffected.
13. **How do users use it for free?** Platform AI (Gemini) with a daily limit, or their own key. Self-hosters can use local Ollama.
14. **What did you not do?** See Part 17: Python-only execution, limited taint scope, small KB, jury needs Ollama.
15. **How is it deployed?** EC2 + Caddy (HTTPS) + systemd + Docker/gVisor, GitHub OAuth for sign-in (`docs/DEPLOY.md`).

---

## Part 20. Demo script (10 minutes)

Use https://github.com/23f2000362/receipts-playground. Its `main` has a real bug: `clamp()`
ignores the upper limit. Each PR is one scenario.

| Order | PR | What to say | Expect |
|---|---|---|---|
| 1 | #1 genuine | "Real fix, and the test fails without it." | Verified |
| 2 | #2 vacuous | "The test passes even without the fix, so it proves nothing." | Unproven |
| 3 | #3 no tests | "No test: the AI writes some and runs them both ways." | Unproven + AI tests |
| 4 | #4 regression | "It fixes clamp but breaks `add()`." | Contradicted (C2) |
| 5 | #6 phantom | "It imports a package that does not exist." | C4 problem |
| 6 | #12 sec_risky | "SQL injection, eval, hard-coded password." | Security findings, risk score |
| 7 | #14 polyglot | "JavaScript and Java data-flow: input to SQL and shell." | C8 taint paths |
| 8 | #15 supply chain | "A credential stealer, hidden Unicode and prompt injection." | Contradicted, high risk |

After #15: open **Security review**, confirm or dismiss a finding, show the similar real
incident, download the HTML report and SARIF, and run **Prove the sandbox** in Settings.

(The "Expect" column is what the scenarios are designed to produce; confirm on the screen
before you present, and describe what you actually see.)

---

## Part 21. "Where is it coded?" quick index

| Question | Answer |
|---|---|
| Where is the verdict decided? | `irtg/receipts/verdict.py` (`RULES`, `decide`) |
| Where do the checks run? | `irtg/receipts/engine.py` (`run_receipts`) and `checks/*.py` |
| Where is the code that gets repos and PRs? | `irtg/web/github.py` |
| Where is the diff read? | `irtg/receipts/subject.py`, `irtg/diff/parse.py`, `irtg/vcs.py` |
| Where do tests run? | `irtg/receipts/runner.py`, `sandbox.py`; research side `irtg/execution/` |
| Where are the 156 rules? | `irtg/receipts/security/rules/*.yml` |
| Where is data-flow tracking? | `irtg/receipts/security/taint/` |
| Where is the jury? | `irtg/web/jury.py` |
| Where is RAG? | Product: `irtg/web/intel.py`. Research: `irtg/rag/` |
| Where are the AI providers and fallback? | `irtg/web/ai.py` |
| Where does AI write tests? | `irtg/web/gentests.py` |
| Where is the pipeline that ties it together? | `irtg/web/jobs.py` (`_run`) |
| Where is the UI logic? | `irtg/web/static/app.js`, `templates/` |
| Where are users, quotas and sign-in? | `irtg/web/accounts.py`, `db.py` |
| Where are tokens and keys encrypted? | `irtg/web/secrets.py` |
| Where is the deployment? | `deploy/`, `docs/DEPLOY.md` |
| Where are CI and the safe PR-comment workflows? | `.github/workflows/` |
| Where are the test PRs? | `irtg/receipts/demo.py` and the playground repo |
