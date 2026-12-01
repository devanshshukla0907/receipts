# Architecture and engineering conventions

## Package layout

```
irtg/
  receipts/                 the PR-evidence product (CLI: `receipts`)
    subject.py              git merge-base diff, PR test ids (AST)
    runner.py               worktrees (old / new / old+PR-tests), pytest + JUnit
    sandbox.py              hardened Docker execution (offline, read-only, non-root)
    junit.py  claims.py  verdict.py  engine.py  render.py  cli.py  models.py  demo.py
    checks/                 one module per check, each: CHECK_ID, NAME, run() -> CheckResult
      gate.py               C1  PR tests fail on old code, pass on new
      regression.py         C2  existing tests still pass
      weakening.py          C3  tests not removed / skipped / weakened
      imports.py            C4  new imports resolve
      security_scan.py      C6  Bandit (diff-only), secrets, OSV dependencies, CI rules
      supplychain.py        C7  backdoors, hidden Unicode, prompt injection, tampering
      dataflow.py           C8  rule library + taint analysis
    security/               analysis engines used by C8 (no web/UI code)
      model.py              Rule, SecurityFinding, FlowStep, Level, Language
      languages.py          extension -> language, cached tree-sitter parsers
      rulepack.py           load + validate YAML rules, line matching
      scan.py               "only what the PR introduced" filtering
      secrets.py            secret patterns, entropy, history/staged scans, masking
      rules/{python,javascript,java,generic,secrets}.yml   206 rules, each with bad/good examples
      taint/
        specs.py            sources, sinks, sanitizers per language
        python.py           interprocedural taint (function summaries, fixpoint)
        treesitter.py       JavaScript / TypeScript / Java taint
  web/                      FastAPI app (UI + REST), jobs, AI chain, jury, intel, exports
  execution/ diff/ rag/ generation/ pipeline/ ...   IRTG research engine
tests/
  receipts/  security/  web/  (+ IRTG tests at top level)
docs/       ARCHITECTURE, RECEIPTS, WEB_UI, report/, presentation/
```

**Dependency direction** (enforced by review): `security/` → `receipts.models` only;
`checks/` → `security/`, `subject`, `runner`; `engine` → `checks`; `web/` → everything,
nothing imports `web/` except the CLI's `serve` command. The verdict never imports AI code.

## Conventions

| Topic | Rule |
|---|---|
| Naming | `snake_case` modules/functions, `PascalCase` classes, `UPPER_CASE` constants; private helpers start with `_`; no module named like a package (`checks/security_scan.py`, not `security.py`) |
| Rule ids | `<language>.<category>.<name>`, e.g. `java.sql.statement-concat`; finding codes `C8.<rule id>` |
| Types | every public function annotated; `from __future__ import annotations`; frozen dataclasses for values |
| Errors | a check must never crash the report: the engine converts exceptions into an `error` CheckResult, which makes the verdict Inconclusive (never a wrong verdict) |
| Safety | untrusted text (PR titles, code, AI output) is HTML-escaped or rendered with raw HTML disabled; tokens never in argv or logs |
| Tests | every rule carries `bad` (must match) and `good` (must not match) examples, verified by `tests/security/test_rulepack.py`; each engine has true-positive and false-positive tests |
| Lint | `ruff check irtg tests docs/report dashboard` must be clean (E, F, I, UP, B) |
| Commits | Conventional Commits (`feat:`, `fix:`, `docs:`, `test:`) |

## Adding a security rule

1. Add an entry to `irtg/receipts/security/rules/<language>.yml` with `id`, `title`, `cwe`,
   `severity`, `confidence`, `pattern` (regex), optional `unless`/`files`, `message`, `fix`,
   at least one `bad` example and ideally a `good` one.
2. Run `pytest tests/security -q`. The test fails if the examples don't behave.

## Adding a taint source / sink

Edit `irtg/receipts/security/taint/specs.py` (`*_SOURCES`, `*_SINKS`, `*_SANITIZERS`) and
add a case to `tests/security/test_taint.py`.
