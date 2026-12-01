# Receipts + IRTG

> **Receipts** — execution evidence for pull requests. Is this PR's fix real?
>
> ```bash
> pip install -e .
> receipts serve                       # web app: paste any GitHub PR, or connect GitHub for private repos
> receipts check --base origin/main --head my-branch
> ```
>
> **New here? Start with [SETUP.md](SETUP.md)** (A-to-Z install and run). Web app guide: [docs/WEB_UI.md](docs/WEB_UI.md).
>
> **Learning the whole project? Read [docs/LEARNING_GUIDE.md](docs/LEARNING_GUIDE.md)** (A to Z: every feature, rule, RAG, jury and agent, with the file where it lives).
>
> **Live demo:** https://52-59-83-144.sslip.io (sign in with GitHub) · test PRs:
> [receipts-playground](https://github.com/23f2000362/receipts-playground/pulls) (15 PRs, one per verdict/security case).
>
> **Preparing for the evaluation? Read in this order:**
> 1. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md): how the pieces fit, and where each feature is coded
> 2. [docs/RECEIPTS.md](docs/RECEIPTS.md): checks C1-C9 and the verdict rules
> 3. [docs/DEPLOY.md](docs/DEPLOY.md): the hosted service (EC2, GitHub sign-in, sandbox, AI options)
> 4. Code map: `irtg/receipts/` (engine, checks, sandbox, security rules + taint) ·
>    `irtg/web/` (FastAPI app, jobs, AI, jury, accounts) · `tests/` (run `pytest`)
>
> Receipts undoes the PR's source changes and reruns the PR's own tests (a real fix
> has a test that fails without it), checks that existing related tests still pass,
> flags weakened tests, and catches imports that resolve nowhere. It also runs 206
> security rules and GitGuardian-style secret detection (49 provider patterns,
> entropy, every commit of the PR, masked output) with a pre-commit hook:
> `receipts secrets` ([docs/RECEIPTS.md#secret-detection](docs/RECEIPTS.md#secret-detection)). Rule-based, no
> model, every verdict cites its evidence. Full guide: [docs/RECEIPTS.md](docs/RECEIPTS.md) ·
> [CONTRIBUTING](CONTRIBUTING.md) · [SECURITY](SECURITY.md) · MIT licensed.
>
> The rest of this README covers **IRTG**, the research engine Receipts is built on.

# IRTG — Intelligent Regression Test Generation

One question, answered empirically:

> Given a code diff, can an LLM generate regression tests that actually catch the
> bug the diff fixes — not tests that merely exist, but tests that are *provably*
> fault-revealing?

A test is **fault-revealing** if it **fails on the pre-change (buggy) code** and
**passes on the post-change (fixed) code**. Nothing here takes a model's word for
that. Both trees are checked out, the test is executed in both, and the verdict
comes from the exit codes.

This is a backend pipeline, not a chatbot. It runs headless from a CLI or a GitHub
pull request, and it is evaluated against a real benchmark.

```
diff → change understanding → RAG retrieval → [Jev: relevance filter]
     → LLM test generation → sandbox execution (pre & post) → mutation testing
     → [Jev: fault-class tag + keep/discard gate] → fault-revealing score → report
```

---

## Two model roles, deliberately not conflated

| | Role | Model | Does |
|---|---|---|---|
| **Generative** | writes things | Llama 3.3 70B (reasoning) + Qwen3-Coder / DeepSeek (synthesis) — on Groq or AWS Bedrock | change analysis, test code, rationale |
| **Decision** | classifies things | Jev (TypeSafe), a System One model | chunk relevance, fault-class tagging, flakiness gating, batch triage |

Generation runs on either host. Bedrock uses the Converse API, which is one
request shape for every provider, so swapping the codegen model from Qwen3-Coder
to DeepSeek or Devstral is a config change:

```bash
IRTG_BEDROCK_API_KEY=ABSK...                                  # bearer token, no boto3 needed
IRTG_BEDROCK_REASONING_MODEL=us.meta.llama3-3-70b-instruct-v1:0
IRTG_BEDROCK_CODEGEN_MODEL=qwen.qwen3-coder-30b-a3b-v1:0
```

Ids prefixed `us.` are cross-region inference profiles; plain ids are on-demand.
Llama 3.3 70B is profile-only, which is why the default carries the prefix.

Jev never writes code or prose. It takes one *state* plus typed questions
(`Noul` / `Choice` / `Score`) and returns calibrated, typed answers in one
parallel pass. That is why per-chunk relevance filtering is affordable at all:
twelve chunks × 300 instances × 2 RAG arms is 7,200 judgments — one request per
instance here, 7,200 LLM calls otherwise.

Thresholds, weights and escalation rules live in code (`irtg/config.py`,
`irtg/pipeline/state.py`), never in a prompt.

### Provenance is always reported

The decision layer has three tiers, and every answer is labelled with the tier
that produced it:

| `DecisionSource` | What answered | Notes |
|---|---|---|
| `jev` | Jev | calibrated, ~100ms, typed by construction |
| `llm_adapter` | a chat model, same typed questions | real judgments, **not calibrated**, ~100× the cost per decision; confidence is capped and out-of-space answers are discarded in code |
| `heuristic` | local rules | weakest; keyword overlap and pass-rate thresholds |

Every decision lands in the `decisions` table with its source, and each report
prints a **decision provenance** table. A run without Jev measures something
different from a run with it, and the tool refuses to hide which one you did.
`irtg/jev/adapter.py` spells out the differences it cannot paper over.

---

## Quick start

```bash
python -m venv .venv && .venv/Scripts/activate      # or source .venv/bin/activate
pip install -e ".[dev,rag]"

irtg doctor        # which backends are live vs falling back
irtg demo          # offline end-to-end self-check, no API keys needed
```

`irtg demo` runs the whole pipeline against two built-in fixtures — real git
repositories with a real off-by-one bug and a real `None`-handling bug. It should
end with:

```
Harness verified: every fixture produced at least one fault-revealing test.
```

That check matters: if the fixtures do not come out fault-revealing, **no
SWE-bench number from this tool can be trusted.** The fixtures also carry two
negative controls — a test that passes on both trees, and one using
`random.choice` — which must be rejected, so the harness is verified in both
directions.

### Real keys

```bash
cp .env.example .env     # then fill in
# IRTG_GROQ_API_KEY=      generation      https://console.groq.com/keys
# IRTG_TYPESAFE_API_KEY=  decisions       https://console.typesafe.ai/settings/keys
# IRTG_JINA_API_KEY=      code embeddings (IRTG_EMBEDDING_BACKEND=jina)
```

---

## The benchmark

```bash
irtg dataset pull lite                 # SWE-bench Lite: 300 instances, cached as jsonl
irtg bench --source lite --limit 150   # all three conditions, resumable
irtg report latest                     # markdown ablation report
irtg dashboard                         # Streamlit view of the same numbers
```

SWE-bench Lite is the primary dataset because it already ships the four things
this study needs and that are expensive to reconstruct correctly: the repo at the
pre-fix commit, the gold source patch, the developer's own regression test, and
`FAIL_TO_PASS` / `PASS_TO_PASS` — which *is* "fails before, passes after", our
definition of fault-revealing.

The gold test is run through the same harness on every instance as the human
baseline **and as a self-check**: if the benchmark's own ground truth is not
fault-revealing in our sandbox, that instance's environment is wrong and it is
flagged rather than scored.

### The headline result: a RAG ablation

| Condition | Context given to the generator |
|---|---|
| `llm_only` | the diff, the issue text, and the pre-change source of the changed symbols |
| `rag_code` | the above plus AST-chunked repository context, relevance-filtered by Jev |
| `rag_code_history` | the above plus git-history context for the changed files |

Scored on fault-revealing rate and mutation score. The three arms share one code
path — `retrieve` and `filter` become no-ops for `llm_only` rather than taking a
different branch — so the only thing that differs is the retrieved context.

Comparisons are **paired on the instance** with a bootstrap 95% CI. At n=300 a
four-point difference in fault-revealing rate sits inside the noise, and two
unpaired percentages would not show that.

### Secondary dataset

```bash
irtg mine encode/httpx --limit 20
irtg bench --source .irtg/datasets/mined-encode__httpx.jsonl
```

SWE-bench is curated, and curation is a confound: its instances were selected
partly *because* they have clean developer regression tests. Mining a repo from
outside the benchmark tests whether the result generalises.

---

## Live PR bot

```bash
irtg pr pallets/flask 5063              # render the comment
irtg pr pallets/flask 5063 --post       # post it (also needs IRTG_GITHUB_POST_COMMENTS=true)
irtg serve                              # webhook receiver + JSON API
```

The old `pull_request_target` workflow was removed (it handed PR code a write
token); for CI use Receipts' split `receipts.yml` + `receipts-comment.yml`. On a live PR there is no gold
test and no `FAIL_TO_PASS` list, so the pre/post execution verdict is the *only*
ground truth available — which is precisely why the project is built around it.

The comment reports each candidate's verdict, Jev's fault class, mutation score,
changed-line coverage, the gate decision, and anything escalated for human
review. It is updated in place on new pushes rather than stacked.

Two things are locked down by default: the webhook **refuses** to process events
unless `IRTG_GITHUB_WEBHOOK_SECRET` is set and the HMAC signature verifies (the
endpoint causes generated code to run), and posting requires both
`IRTG_GITHUB_POST_COMMENTS=true` and `--post`. The read-only API endpoints are
unauthenticated — bind to localhost or put an authenticating proxy in front.

---

## How the measurement works

**Sandbox** (`irtg/execution/sandbox.py`). Two `git worktree` checkouts of
`base_commit` sharing one object store: `pre` untouched, `post` with the gold
patch applied. The developer's test patch is never applied — a generated test
must not pass for the wrong reason or collide with the real one. The test file is
deleted after every run, both runs use identical commands and a fixed
`PYTHONHASHSEED`, and the generated test is removed before the next candidate.

**Verdict classification** is exit-code first, and anything ambiguous becomes
`ERROR` rather than a guess. An import error misread as an assertion failure
would manufacture a fault-revealing test out of nothing. Collection errors are
checked before failure counts; docker daemon failures are reported as
infrastructure errors, never as test outcomes.

**Mutation testing** (`irtg/execution/mutation.py`) mutates only the symbols the
diff changed, not the repository. The question is not "how good is this project's
suite" but "how much of *the changed behaviour* does this one test pin down".
Docstrings are excluded (an unkillable mutant penalises every test equally).
`mutmut` is available as a cross-check backend.

**Coverage** is measured over the diff's changed lines specifically. Whole-file
coverage would let a test import a 2,000-line module and look thorough while
never touching the four lines that changed.

**Flakiness** is decided, not thresholded. Each test is rerun 5× and the raw
evidence — per-run status, per-run durations, distinct failure signatures — goes
to Jev, which returns `keep` / `discard` / `needs_review`. A single pass-rate
threshold cannot tell a slow-but-stable test from a racy one; see the reasoning
in `irtg/jev/flakiness.py`. `needs_review` is a real outcome, not a synonym for
discard.

**Validation before execution** rejects tests with no meaningful assertion
(`assert True`, `assert result`), unseeded randomness, wall-clock reads, or
network calls — a test that cannot be reproduced cannot be proven
fault-revealing. Compile rate is reported per condition.

**Score** = 0.55 × fault-revealing + 0.25 × mutation + 0.10 × changed-line
coverage + 0.10 × stability. The fault-revealing term dominates on purpose: a
test that does not fail on the buggy tree is not a regression test, however much
it covers.

### Running the real benchmark faithfully

Fixtures and pure-python trees run on the host directly (`src/` layouts are
handled). Real SWE-bench repositories need their contemporary dependency
versions — resolving a 2021 project's pins against today's PyPI produces
ImportErrors that have nothing to do with the generated test. Two options:

```bash
# per-instance venvs on the host (clean, no --system-site-packages)
irtg bench --source lite --install

# SWE-bench's own per-instance images (what their harness uses; most faithful)
IRTG_SANDBOX_BACKEND=docker IRTG_SANDBOX_USE_INSTANCE_IMAGE=true irtg bench --source lite
```

Instances whose environment cannot be built are recorded with the reason and
excluded from the rates, rather than counted as generation failures.

---

## Layout

```
irtg/
  config.py            settings; every backend has a labelled fallback
  models.py            typed domain model; enums double as Jev answer spaces
  db.py                SQLite: resumable runs + an audit log of every decision
  vcs.py               git plumbing (bytes-only: text mode corrupts patches)
  data/                SWE-bench loader, PyDriller mining, offline fixtures
  diff/                unified-diff parsing, changed-line maps
  chunking/            tree-sitter AST chunking (stdlib `ast` fallback)
  rag/                 embeddings, vector store, code + history retrieval
  generation/          GENERATIVE role: prompts, synthesis, repair, validation
  jev/                 DECISION role: relevance, fault class, flakiness, triage
  execution/           sandbox, pytest runner, mutation, coverage, node ids
  pipeline/            LangGraph state machine and scoring
  bench/               sweep runner, metrics, paired stats, report rendering
  api/                 webhook receiver, PR bot, JSON API
dashboard/app.py       Streamlit view over the same SQLite data
fixtures/cassettes/    recorded completions for the offline self-check
tests/                 96 tests, fully offline
```

Two details that cost real debugging time, recorded so they are not rediscovered:
patches must reach `git` as **bytes** (Python text mode rewrites `\n` on Windows
and `git apply` then rejects valid diffs), and `git worktree add` resolves a
relative path against the *repository*, not the caller's cwd.

`FAIL_TO_PASS` ids arrive in three formats — pytest node ids, django's
`test_x (module.Class)`, and sympy's bare function names. Only the first is
directly runnable; 64% of SWE-bench Lite is not. `irtg/execution/node_ids.py`
resolves the others against the actual checkout and reports what it cannot
resolve instead of dropping it.

---

## Development

```bash
python -m pytest -q          # 96 tests, offline, no keys
ruff check irtg tests
irtg demo                    # harness self-check
```

Tests run against a temporary data directory, recorded completions, and the
heuristic decision fallback, so the suite never touches a real database, vector
store, or API.

## First real results

Nine bug-fix commits mined from `pallets/click` (12 mined, 3 dropped because the
harness could not reproduce their ground truth). Generation: Llama 3.3 70B +
Qwen3-Coder on Bedrock. Decisions: the LLM adapter, **not Jev**.

| Condition | Fault-revealing rate | Test-level | Compile rate | Mutation | Changed-line cov |
|---|---|---|---|---|---|
| LLM only | 33.3% | 22.2% | 100.0% | 0.17 | 11.2% |
| LLM + RAG (code) | 33.3% | 27.8% | 94.4% | 0.16 | 9.0% |
| LLM + RAG (code + history) | 22.2% | 16.7% | 83.3% | 0.19 | 1.9% |

Read this as a pilot, not a finding. At n=9 the bootstrap CIs span ±33 points, so
**none** of these differences is distinguishable from noise. What the pilot does
establish:

**RAG did not help here, and history appears to hurt.** The history arm has the
lowest fault-revealing rate *and* the lowest compile rate (83.3% vs 100%) — more
context, more opportunity to drift off the changed symbol. That is a real,
testable hypothesis to take into the 300-instance run, and the opposite of what
the project assumed.

**The repair policy was worth more than RAG.** An earlier run of the same nine
instances scored 11.1% across all three arms. The dominant failure was "fails on
both trees" — broken tests, not missed bugs — because repair was only triggered by
*errors* on the buggy tree. Repairing whenever a test fails on the **fixed** tree
(the fixed tree is the oracle for correct behaviour; a test failing there is
simply wrong) took every arm from 11.1% to 22–33%. Repair is still never triggered
by a pre-change failure, which would fit the test to the bug and make the metric
circular.

**Two remaining failure modes, both legible.** Of the 17 tests still failing on
both trees, some are genuinely broken (one mocked `sys.exit` and then asserted
`SystemExit` propagates) and some are platform-bound (a pager test shelling out to
`less`, which does not exist on Windows). The latter is an argument for the Docker
backend, not for a better prompt.

**Low mutation scores (0.16–0.19) alongside passing verdicts** are the composite
score doing its job: several fault-revealing tests only assert one literal value,
so they clear the pre/post bar while pinning down very little. A single accuracy
number would have hidden that.

## Status

Phases 0–7 are implemented and verified end to end. Also verified on real data:
SWE-bench Lite loads and parses (300 instances); for `pallets__flask-4992` the
pipeline clones the repo, builds both worktrees, applies the gold patch, locates
`Config.from_file` by AST and resolves the benchmark test ids; and the nine click
instances above ran the full three-condition sweep with live models.

Not yet done: the 150–300 instance SWE-bench run (needs per-instance environments,
i.e. the Docker path), and a Jev key — every number above used the LLM adapter for
typed decisions and says so. The Docker backend's container execution is
**unverified**: no daemon was available on the development machine, though its
error handling is tested.
