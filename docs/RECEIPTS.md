# Receipts guide

Receipts tells a maintainer whether a pull request's fix is real, by running things:

| Check | What it does | Result feeds |
|---|---|---|
| **C1 Gate** | Builds a copy of the PR with every non-test change undone, runs the PR's own tests there. A real fix has a test that fails without it. | Verified / Unproven / Contradicted (PR test fails on its own code) |
| **C2 Regression** | Runs existing tests that import the changed modules, on the merge-base and on the PR, one file at a time within a time budget. Flags pass → fail only. | Contradicted |
| **C3 Weakening** | AST-diffs modified test files: deleted tests, added skip/xfail, fewer assertions. | Warnings |
| **C4 Imports** | Every import on an added line must resolve: stdlib, repo, declared deps, or installed (then flagged as undeclared). | Contradicted (phantom) / warnings |

No model is involved in any verdict. `receipts explain` prints the rules.

## Verdicts (first match wins)

| # | Verdict | When | Default exit |
|---|---|---|---|
| 1 | Not applicable | No Python source or tests changed | 0 |
| 2 | Inconclusive | Infrastructure stopped a needed check (timeout, missing deps, docker down) | 0 (3 with `--fail-on inconclusive`) |
| 3 | Contradicted | C2 regression, PR test fails on head, or phantom import | **1** |
| 4 | Verified | A PR test fails without the fix, passes with it; nothing contradicts | 0 |
| 5 | Verified (with warnings) | As 4, plus weakening, undeclared deps, import-level-only evidence, or partial C2 | 0 |
| 6 | Unproven | Source changed, but no PR test fails without the fix | 0 (2 with `--fail-on unproven`) |
| 7 | Not applicable | Test-only change with nothing contradicting it | 0 |

The default `--fail-on contradicted` blocks only on observed evidence against the PR.
A newcomer who forgot a test gets "Unproven: please add a test", not a red X.

## Quick start (local)

```bash
pip install -e .                      # from this repo; installs the `receipts` command
pip install -e /path/to/project[test] # the project under test must be importable
cd /path/to/project
receipts check --base origin/main --head my-branch
receipts check --base origin/main --format markdown --output receipts.md
receipts check --base origin/main --format json > report.json
```

Useful options: `--static-only` (C3+C4, no execution, < 2s), `--timeout`,
`--regression-budget`, `--max-regression-files`, `--backend docker`, `--keep`
(keep worktrees for debugging), `--body-file` (PR description, used only to show
the PR's own claims, never to decide).

Exit code 4 means the refs or repository could not be used.

## GitHub Actions

Copy `.github/workflows/receipts.yml` and `.github/workflows/receipts-comment.yml`
into your repository and change the `install:` line to whatever installs your
test dependencies. The split is the security model: the first workflow runs the
PR's code with a read-only token and no secrets; the second runs trusted code
from your default branch and only posts the comment. See `SECURITY.md`.

## Docker / self-hosting

```bash
docker build -t receipts .
docker run --rm --network none -v "$PWD:/repo" receipts check --repo /repo --base origin/main
# or
REPO=/path/to/repo BASE=origin/main docker compose run --rm receipts
```

For projects with dependencies, extend the image so no network is needed at check time:

```dockerfile
FROM receipts
COPY --chown=receipts requirements-dev.txt /tmp/
RUN pip install --user -r /tmp/requirements-dev.txt
```

**Upgrades.** Pin the image tag or action ref (`@v0.1.0`). Receipts is stateless
per run; upgrading is replacing the image. Check `schema_version` in the JSON if
you parse reports.

**Backups.** Receipts itself stores nothing. Reports live as workflow artifacts
(14 days) and PR comments. If you archive JSON reports, back up that directory.
The IRTG research data (`.irtg/`, SQLite + Chroma) is backed up by copying the
directory while no run is active.

## JSON report (public API, `schema_version` "1")

```jsonc
{
  "schema_version": "1",
  "tool_version": "0.1.0",
  "verdict": "verified",                // see table above
  "rule": {"rule": 4, "verdict": "verified", "reason": "..."},
  "subject": {"base_sha": "...", "head_sha": "...", "merge_base_sha": "...",
              "source_files": [], "test_files": [], "pr_test_ids": []},
  "claims": {"issue_refs": [7], "conventional_type": "fix", "claims_fix": true},
  "checks": [{
    "check_id": "C1", "status": "pass", "summary": "...",
    "findings": [{"code": "C1.revealing", "severity": "info", "message": "...",
                  "path": null, "line": null, "detail": "..."}],
    "outcomes": {"head": [{"node_id": "tests/test_x.py::test_y", "outcome": "passed"}],
                 "reverted": [{"node_id": "...", "outcome": "failed", "message": "..."}]},
    "facts": {"strength": "behavioural"}
  }],
  "duration_seconds": 12.3,
  "backend": "subprocess"
}
```

Finding codes are stable: `C1.revealing`, `C1.vacuous`, `C1.import_level`,
`C1.no_tests`, `C1.fails_on_head`, `C2.regression`, `C2.partial`,
`C3.file_deleted`, `C3.test_removed`, `C3.skip_added`, `C3.assert_removed`,
`C4.phantom`, `C4.undeclared`, `C4.optional`.

Python API:

```python
from irtg.receipts.engine import Options, check_refs
report = check_refs("/path/to/repo", "origin/main", "HEAD", Options())
print(report.verdict, report.rule.reason)
```

## Architecture

```
subject.py   git merge-base, diff (--no-renames), PR test ids from the head AST
claims.py    "Fixes #N" / conventional type  (display only)
runner.py    Workspace: head / reverted / base worktrees; pytest + JUnit XML
junit.py     node id <-> JUnit mapping, per-test outcomes
checks/      gate (C1), regression (C2), weakening (C3), imports (C4)
verdict.py   ordered RULES, decide(), exit_code()
engine.py    run_receipts(): static checks, then execution checks, then verdict
render.py    markdown (escaped), terminal, JSON
cli.py       `receipts check | explain | version`
```

Key decisions and trade-offs:

- **Revert by restoring files from the merge-base**, not `git apply -R`: exact by
  construction. Cost: one extra worktree.
- **JUnit XML** for per-test outcomes: ships with pytest, works in containers.
  Alternative (a custom plugin) would be one more thing to install in every project.
- **C2 per file with a budget**: a few seconds of interpreter start-up per file, but
  a slow stress suite yields partial evidence instead of a timeout. Files with the
  strongest link (imports the changed module, or is named after it) and the
  smallest size go first.
- **Inconclusive before Contradicted**: wrongly accusing a genuine contributor is
  the most expensive mistake, so missing evidence never becomes a failure.
- **Python/pytest only in the MVP.** Other runners (Jest, Go test, cargo) fit the
  same three-tree design and are V1 work.

Credit: Coretexa independently reverts source and reruns PR tests (overlaps C1).
Issue-to-test research (Otter, Issue2Test) informs the planned V1 C5 check.
