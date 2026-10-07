# Receipts — Blueprint

> *Show me the receipts.* Execution evidence for pull requests, so maintainers can
> tell a real fix from a plausible one before spending review time.

Working name. Not yet cleared on PyPI; `proofgate` is taken by an unrelated project.

---

## 1. Problem

AI tools made pull requests nearly free to write while leaving them just as
expensive to review. The result is measured, not anecdotal:

- Across 294 repositories and 2M+ PRs, PR volume rose in 2025 while merge rates
  fell; one-time contributors' merge rate fell 18% below the counterfactual
  ([Afroz et al. 2026](https://arxiv.org/html/2607.04003v1)).
- curl ended its bug bounty in January 2026 after valid reports fell to roughly
  one in twenty; tldraw auto-closes outside PRs; GitHub shipped settings to
  disable PRs, restrict them to collaborators, and cap open PRs per outsider.

**The defenses that exist mostly close the door.** That protects reviewer time
but cuts off the newcomers who keep projects alive — the same study calls this a
sustainability trap.

### The specific pain Receipts targets

A maintainer opens a PR that says *"Fixes #123"*, adds a test, and CI is green.
They still don't know:

1. Would the PR's tests have **failed without the fix**? (If not, they prove nothing.)
2. Did the PR **break anything that used to work**?
3. Did it quietly **weaken the test suite** — delete a test, add a skip, drop asserts?
4. Does it **import things that don't exist** — a classic hallucination tell?

CI answers none of these. It runs the existing suite and reports green.

### What Receipts is not

Honest positioning against tools that already exist:

| Existing tool | What it does | Relationship |
|---|---|---|
| [anti-slop](https://github.com/marketplace/actions/anti-slop), Open Slop | metadata rules: size, title, history | **complementary** — they look at the envelope, we open it |
| CodeRabbit, Qodo, PR-Agent | an LLM reads the PR against the issue | **complementary** — opinion vs. observation |
| [Coretexa](https://coretexa.dev/) | reverts source, reruns the PR's own tests | **overlaps with our Check 1**; credit to them for the idea. We add checks 2–4, the issue-derived oracle, and triage |
| Otter / Issue2Test / Echo (research) | generate a reproduction test from an issue | **the basis of our V1 oracle**; applied to live PR triage rather than benchmark patches |

Receipts' distinct contribution is **combining independent execution checks into
one transparent verdict**, with a V1 oracle that doesn't trust the author's tests,
and **measuring fairness to genuine newcomers** as a first-class requirement.

---

## 2. Users and use cases

| User | Need | Primary surface |
|---|---|---|
| **OSS maintainer** | triage the PR queue by evidence, not by author | GitHub Check Run + label + comment |
| **Contributor / vibe coder** | know *before* submitting whether the PR proves itself | local CLI, MCP tool for coding agents |
| **Team lead** (private repo) | gate AI-authored internal PRs | GitHub Action, self-hosted service |
| **Researcher** | measure triage quality on historical PRs | eval harness + dataset export |

**Core use cases**

1. `receipts check --base main` in a local clone before pushing.
2. Every PR on a repo gets a *Receipts* check with a verdict and evidence.
3. A coding agent calls the `receipts_check` MCP tool and fixes its own PR
   until the verdict is *Verified*.
4. A researcher replays 1,000 historical PRs and compares verdicts to what
   maintainers actually did.

---

## 3. Measurable goals

| Goal | Metric | MVP target |
|---|---|---|
| Correct on known cases | scenario suite: every check returns the designed verdict | 100% |
| Agrees with real maintainers | Verified PRs are merged more often than Unproven ones (historical replay) | measurable lift; reported with CI |
| **Fair to newcomers** | share of merged newcomer PRs labelled *Contradicted* | < 5% |
| Fast enough for CI | p50 wall time on a small Python repo | < 3 min |
| Cheap | MVP checks use **no LLM calls** | $0 per PR |
| Transparent | every verdict cites the check and evidence that produced it | 100% |

The fairness target matters most: a triage tool that buries genuine
contributors does more damage than the slop it filters.

---

## 4. Feature set

### MVP (this build) — deterministic, no LLM, $0 per PR

| Check | Question | Method |
|---|---|---|
| **C1 Gate** | would the PR's tests fail without its source change? | revert source hunks, run the PR's changed tests on both trees (junit, per test) |
| **C2 Regression** | did the source change break existing tests? | run related existing tests on base and on base+source; flag pass→fail |
| **C3 Suite weakening** | did the PR delete tests, add skips, or drop assertions? | AST diff of test files, base vs head |
| **C4 Phantom imports** | does new code import modules or names that don't exist? | resolve against the head tree, stdlib and declared dependencies |
| **Claim parsing** | what does the PR say it does? | GitHub closing keywords, conventional-commit prefix, file types |
| **Verdict** | one transparent label | rule table (§7), no opaque score |
| **CLI** | local and CI use | `receipts check`, JSON/Markdown/terminal output, CI exit codes |

### V1

- GitHub App (webhook → queue → worker → Check Run), secure for fork PRs.
- Hardened Docker sandbox as the default for untrusted code.
- **C5 Issue oracle**: generate a reproduction test *from the linked issue text*,
  not from the diff; reuses the IRTG generation engine.
- MCP server exposing `receipts_check` to coding agents.
- Historical-PR harvester + replay evaluation with fairness metrics.
- Dashboard: triage queue ordered by verdict.
- Postgres option for multi-worker deployments.

### Future

- Languages beyond Python (JS/TS via vitest/jest, Go, Rust — the gate check is
  language-agnostic in principle; only runners and import resolution differ).
- Per-hunk gate localisation (which changed line is ungated).
- Optional import of anti-slop / Coretexa results as extra evidence.
- Calibrated decision model (Jev) for claim classification.
- Organisation-wide policy and trust bypass lists.

---

## 5. Architecture

```
            ┌──────────── surfaces ─────────────┐
 local CLI  │  GitHub Action   GitHub App   MCP │  dashboard (read-only)
     │      └───────┬──────────────┬─────────┬──┘        │
     │              │ webhook      │         │           │
     ▼              ▼              ▼         ▼           ▼
┌──────────────────────────── receipts core ─────────────────────────────┐
│ subject   : resolve base/head → merge-base, diff, split source/tests  │
│ claims    : linked issues, change type                                 │
│ checks/   : gate · regression · weakening · imports · (oracle, V1)    │
│ verdict   : rule table → label + reasons                               │
│ render    : terminal · markdown · json · check-run payload            │
└───────────────────────────────┬────────────────────────────────────────┘
                                │ reuses
┌───────────────────────────────▼────────────────────────────────────────┐
│ IRTG engine: git worktrees, sandbox (subprocess | docker), pytest      │
│ runner, node-id resolution, diff parsing, LLM clients, decision layer  │
└───────────────────────────────┬────────────────────────────────────────┘
                                ▼
                SQLite (default) · Postgres (V1, multi-worker)
```

**Why a core library with thin surfaces:** every surface (CLI, Action, App, MCP)
calls one function, `run_receipts(subject) -> ReceiptsReport`. That keeps the
verdict identical wherever it is computed, and makes the core testable without
GitHub.

### Key decisions

| Decision | Choice | Alternatives | Trade-off |
|---|---|---|---|
| Language | Python 3.11+ | Go, TS | reuse of the existing engine and Python-first scope; slower startup |
| Evidence | execution + AST, **no LLM in MVP** | LLM review | cannot judge intent, but is cheap, reproducible and unarguable |
| Verdict | rule table | ML score | less nuance, far more transparent and contestable |
| Isolation | Docker `--network none`, non-root, limits | Firecracker, gVisor | good-enough isolation with zero extra infra; gVisor documented as an upgrade |
| Queue | SQLite-backed (MVP) | Redis/RQ, Celery | one-box self-hosting; swap for Postgres `SKIP LOCKED` at scale |
| Per-test outcomes | `--junitxml` | parse stdout | robust across pytest versions and plugins |
| GitHub trigger | GitHub App, or `pull_request` + `workflow_run` split | `pull_request_target` | `pull_request_target` is off by default for public repos from 2026-11-02 and hands secrets to fork code |
| Package | inside `irtg/receipts` for now | separate package | avoids churn now; rename to top-level `receipts` at V1 with an import shim |

---

## 6. External services

| Service | Why | Required? | Cost |
|---|---|---|---|
| git | worktrees, diffs | yes | free |
| Python + pytest + coverage | running tests | yes | free |
| Docker | sandbox for untrusted code | V1 default; optional for your own PRs | free |
| GitHub REST API | PR metadata, issues, Check Runs | only for GitHub surfaces | free (rate-limited) |
| GitHub App | per-install tokens, webhooks, least privilege | V1 | free |
| LLM (Bedrock / Groq) | C5 issue oracle only | V1, optional | per call |
| Jev (TypeSafe) | claim classification, optional | future, optional | per token |
| MCP SDK | agent integration | V1 | free |

**GitHub App permissions (least privilege):** `checks: write`,
`pull_requests: write` (labels/comments), `contents: read`, `issues: read`,
`metadata: read`. No admin, no workflow write.

---

## 7. Verdict rules

Evaluated top to bottom; the first match wins. Every verdict lists the checks
that produced it.

| Verdict | When |
|---|---|
| **Not applicable** | no Python source and no test changes (docs, config, assets) |
| **Inconclusive** | an infrastructure error prevented a check that the verdict depends on |
| **Contradicted** | a previously passing test now fails (C2) · a PR test fails on head (C1) · a phantom import in source (C4) |
| **Verified** | ≥1 PR test fails with source reverted and passes on head (C1 holds), and no contradiction |
| **Verified, with warnings** | as Verified, plus suite weakening (C3) or undeclared dependencies (C4) |
| **Unproven** | source changed, but no PR tests, or every PR test passes with the source reverted |

Import-level gating ("the revert doesn't even import") counts as holding but is
labelled as weaker evidence than an assertion failure.

CI exit codes: `0` Verified / Not applicable, `1` Contradicted, `2` Unproven,
`3` Inconclusive. `--fail-on` chooses which ones fail the build.

---

## 8. Data strategy

**Runtime (per PR):** only the repository at two commits, and PR text if
provided. Nothing leaves the machine in MVP; no LLM, no telemetry.

**Evaluation dataset (V1):**

| Step | Detail |
|---|---|
| Source | public GitHub repos via REST API; PR metadata + both commits |
| Licensing | code is executed locally and never redistributed; exported dataset contains only metadata and our derived verdicts |
| Label | `merged` vs `closed without merge` — noisy (PRs close for staleness), so a hand-audited sample of 100 PRs estimates label error |
| Newcomer flag | author's first PR to that repo (from API history) |
| Privacy | usernames replaced by salted hashes in exports |
| Split | by repository, not by PR, so no project leaks across splits |
| Validation | pydantic schemas on every row; rows failing checkout are recorded with a reason, never silently dropped |
| Rate limits | conditional requests (ETag), backoff on 403/429, resumable harvest |

---

## 9. Non-functional requirements

| Area | Requirement |
|---|---|
| **Security** | untrusted code runs only in the sandbox; no secrets in the sandbox env; network off; CPU/memory/pids/time limits; webhook HMAC verified in constant time; App private key from env or a secrets file, never logged |
| **Privacy** | no code or PR text sent anywhere in MVP; LLM use in V1 is opt-in per repo |
| **Reliability** | infrastructure failure → *Inconclusive*, never a false verdict (this class of bug has already bitten the engine three times); idempotent per head SHA |
| **Performance** | related-test selection instead of the full suite; per-check timeouts; worktrees share one object store |
| **Scalability** | stateless workers pulling from a queue; horizontal by adding workers |
| **Observability** | structured logs with PR/job ids; per-check duration and outcome stored; `/health` and `/metrics` in V1 |
| **Accessibility** | verdicts are text-first (emoji is decoration, never the only signal); Markdown output readable by screen readers |
| **Portability** | Linux, macOS, Windows for the CLI; Linux for the Docker sandbox |

---

## 10. Repository layout

```
irtg/receipts/
  models.py        typed domain: Subject, Claim, CheckResult, Verdict, Report
  subject.py       resolve refs → merge-base, diff, source/test split, test ids
  claims.py        linked issues, change type
  junit.py         per-test outcomes from junit XML
  checks/
    base.py        Check protocol
    gate.py        C1
    regression.py  C2
    weakening.py   C3
    imports.py     C4
  verdict.py       rule table
  engine.py        run_receipts()
  render.py        terminal / markdown / json
  cli.py           `receipts` command
tests/receipts/    scenario repos + unit tests
docs/              BLUEPRINT, ARCHITECTURE decisions, API
.github/           CI, issue templates, PR template
Dockerfile, docker-compose.yml
```

### Configuration

| Variable | Default | Meaning |
|---|---|---|
| `IRTG_SANDBOX_BACKEND` | `subprocess` | `docker` for untrusted code |
| `IRTG_WORKTREE_DIR` | system temp | scratch trees, kept out of synced folders |
| `IRTG_TEST_TIMEOUT_SECONDS` | `120` | per test run |
| `RECEIPTS_MAX_RELATED_TEST_FILES` | `20` | C2 budget |
| `IRTG_GITHUB_TOKEN` | — | only for GitHub surfaces |

A `receipts.toml` per repo (V1) will override these and set `fail-on`.

---

## 11. Testing strategy

| Layer | What |
|---|---|
| Unit | claim parsing, junit parsing, AST weakening diff, import resolution |
| Scenario | a real git repo with one branch per case — genuine fix, vacuous test, regression, deleted test, phantom import, docs-only — each must produce its designed verdict |
| Real data | the 9 mined click bug fixes: real merged PRs whose tests should gate |
| Security | sandbox tests: no network, no host env leakage (V1) |
| CI | lint + full suite on Linux and Windows, Python 3.11/3.12 |

---

## 12. Milestones

| # | Phase | Deliverable | Status |
|---|---|---|---|
| 0 | Blueprint | this document | ✅ |
| 1 | Core domain | models, subject resolution, claims, junit | this build |
| 2 | Deterministic checks | C1–C4 | this build |
| 3 | Verdict + CLI | rule table, renderers, exit codes | this build |
| 4 | Packaging & community | Dockerfile, compose, CI, templates, CONTRIBUTING, SECURITY | this build |
| 5 | GitHub integration | App + safe Action workflow, Check Runs | next |
| 6 | Sandbox hardening | docker default for untrusted code, escape tests | next |
| 7 | Issue oracle (C5) | reproduction test from issue text | next |
| 8 | Evaluation | harvester, replay, fairness metrics | next |
| 9 | MCP + dashboard | agent tool, triage queue view | next |

Phases 5–9 are deliberately *not* started until 1–4 are correct on both the
scenario suite and real data. A surface is only as trustworthy as the verdict
under it.
