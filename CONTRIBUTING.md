# Contributing

Thanks for helping. Receipts is small on purpose, so most changes are easy to review.

## Setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
git config --global core.autocrlf false
```

## Before you open a PR

```bash
ruff check irtg tests dashboard
python -m pytest -q                      # full suite
python -m pytest tests/receipts -q       # Receipts only (~2 min)
```

Receipts runs on its own PRs, so your PR should come out **Verified**: include a
test that fails without your change and passes with it.

## Ground rules

- **No model in a verdict path.** Every verdict must trace to an executed test or
  a deterministic static rule. Proposals for LLM features go in an issue first.
- **Wrong verdicts are the worst bug.** If you are unsure whether an outcome means
  "failed" or "could not run", report it as an error (Inconclusive), never a failure.
- **Changes to the JSON report** (`irtg/receipts/models.py`) must bump `SCHEMA_VERSION`
  if they rename or remove a field.
- **New verdict rule?** Add it to `RULES` in `verdict.py`, a scenario branch in
  `tests/receipts/scenario_repo.py`, and an expected verdict in the scenario test.

## Structure and conventions

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the package layout, dependency
direction, naming rules and how to add security rules or taint sinks.

## Adding a check

1. Create `irtg/receipts/checks/<name>.py` with `CHECK_ID`, `NAME` and `run(...) -> CheckResult`.
2. Register it in `irtg/receipts/engine.py`.
3. Decide which verdict rule its `FAIL`/`WARN` feeds, and document it in `verdict.py`.
4. Add a scenario and unit tests.

## Commit style

Conventional Commits (`fix:`, `feat:`, `docs:`, `test:`, `chore:`) and `Fixes #N`
in the body when relevant.

## Conduct

Be kind and assume good faith, especially with first-time contributors. Harassment
of any kind is not tolerated; report it to the maintainers listed in `SECURITY.md`.
