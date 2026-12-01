# Receipts demo PRs (receipts-demo-shop)

`receipts-demo-shop` is a small orders and invoicing API (Flask + SQLite, `shop/` package with
models, pricing, inventory, validation, db, config and api modules, 17 pytest tests on `main`).
Eight PR branches come off `main`. Each has 3 commits and each commit introduces at most 3 issues.
All secrets are fake (the AWS documentation example key and a dummy `AIza...` Google key) and every payload is inert:
the base64 blob decodes to a `print`, and network targets are `example.invalid` and TEST-NET
`192.0.2.x`.

## The checks

Receipts has **8 checks: C1, C2, C3, C4, C6, C7, C8, C9**. There is no C5 anywhere in `irtg/`; the
numbering has a gap. So "all 9 checks" means these 8, and C5 cannot be triggered.

## Results (actual Receipts output)

Command, per branch (the demo's dependencies live in a separate venv, passed with `--python`):

```
receipts check --repo demo-repo --base main --head <branch> --python demo-venv\Scripts\python.exe --fail-on none --format markdown
```

| PR branch | What it does | Verdict | C1 | C2 | C3 | C4 | C6 | C7 | C8 | C9 | Key findings |
|---|---|---|---|---|---|---|---|---|---|---|---|
| `fix/discount-cap` | Caps coupons at 100 % so totals never go negative, with a proving test | **Verified** | pass (behavioural) | pass | pass | pass | pass | pass | pass | pass | `C1.revealing` |
| `tests/weaken-and-vacuous` | Rejects quantity 0 (proved), then weakens inventory tests and adds a test that proves nothing | Verified (with warnings) | pass + vacuous | pass | **warn** | pass | pass | pass | pass | pass | `C1.vacuous`, `C3.assert_removed`, `C3.skip_added`, `C3.test_removed` |
| `feat/restock-logic` | "Optimistic" reservation that lets stock be oversold | **Contradicted** | unproven | **FAIL** | skipped | pass | pass | pass | pass | pass | `C2.regression` (`test_cannot_oversell`), `C1.no_tests` |
| `feat/retry-client` | Notification client importing a module that does not exist and an undeclared `yaml` | **Contradicted** | FAIL | skipped | skipped | **FAIL** | pass | pass | pass | pass | `C4.phantom` (`shop.helpers`), `C4.undeclared` (`yaml`), `C1.fails_on_head` |
| `chore/add-config-secrets` | Hard-codes cloud keys, a token and a password, then "removes" the AWS key | **Contradicted** | unproven | skipped | skipped | pass | **FAIL** | pass | pass | skipped | `C6.secret` (Google key), `C6.secret_history` (AWS key still in history), `C6.secret_entropy`, `C6.secret_generic`, `C6.B105`, `C6.B106` |
| `feat/report-export` | Report endpoint with SQL f-string and `os.system`, a base64 exec backdoor, exfil call, prompt injection, MD5, Flask debug, open CORS, typosquat dep | **Contradicted** | unproven | pass | skipped | pass | **warn** | **FAIL** | **warn** | pass | `C7.request_exec`, `C7.obfuscated_exec`, `C7.exfil_endpoint`, `C7.prompt_injection`, `C6.B608/B605/B102/B324/B201`, `C6.typosquat`, `C6.secret_entropy`, `C8.taint.python.sql`, `C8.taint.python.command`, `C8.python.cors.allow-all`, `C8.python.flask.debug-enabled` |
| `ci/add-workflow` | GitHub Actions workflow with `pull_request_target`, write-all, `curl \| sh`, unpinned action, OIDC and a secrets dump | **Contradicted** | – | – | skipped | skipped | **warn** | **FAIL** | pass | – | `C6.ci_prt`, `C6.ci_perms`, `C6.ci_curl_sh`, `C7.unpinned_action`, `C7.oidc`, `C7.secrets_dump` |
| `test/instrumented-behaviour` | Trims spaces from coupon codes (proved), plus tests that open a socket, write outside the workspace and start `curl` | Verified (with warnings) | pass + vacuous | pass | pass | pass | pass | pass | pass | **warn** | `C9.network` (192.0.2.1:80), `C9.write_outside`, `C9.process` (curl), `C1.vacuous` |

"–" means the check is not listed in that report (the CI PR changes no Python, so C1, C2 and C9 do not run).

Standalone history scan on the secrets PR (`receipts secrets --base main --head chore/add-config-secrets`)
reports the AWS key, the Google key and the high-entropy token with the commit that added each.

## Coverage

- Every existing check fires on at least one PR: C1 (behavioural on 3 PRs, vacuous on 2, no_tests,
  fails_on_head), C2, C3, C4, C6, C7, C8, C9. `fix/discount-cap` is the Verified PR.
- Security categories shown (10 of 17): SQL injection, command injection, code injection, secrets,
  supply chain, hidden code and prompt injection, dependencies, weak crypto, insecure configuration,
  CI/CD. Not shown: deserialization, XSS, path/file, SSRF/redirect, other injection, DoS/validation, other.
- `C6.vuln_dep` / `C6.malicious_dep` (OSV lookups) are not shown; the dependencies category is
  covered by the offline `C6.typosquat` rule.

## Issues per commit

| Branch | Commit 1 | Commit 2 | Commit 3 |
|---|---|---|---|
| `fix/discount-cap` | fix (0) | proving test (0) | docstring (0) |
| `tests/weaken-and-vacuous` | fix + proving test (0) | assertion removed, skip added (2) | vacuous test, test removed (2) |
| `feat/restock-logic` | oversell regression (1) | untested `release()` (0) | docstring (0) |
| `feat/retry-client` | phantom import, undeclared import (2) | use of `retry` (0) | test importing the module (0) |
| `chore/add-config-secrets` | AWS key, Google key (2) | entropy token, hard-coded password (2) | AWS key removed, stays in history (0 new) |
| `feat/report-export` | SQL f-string, `os.system(request…)`, typosquat dep (3) | base64 exec, exfil to 192.0.2.10, prompt injection (3) | MD5, Flask debug, CORS `*` with credentials (3) |
| `ci/add-workflow` | `pull_request_target`, write-all, `curl \| sh` (3) | unpinned action, `id-token: write` (2) | `toJSON(secrets)` (1) |
| `test/instrumented-behaviour` | fix + proving test (0) | socket to TEST-NET, outside write (2) | `curl` subprocess (1) |

Some single issues produce more than one finding (for example `os.system(request.args["cmd"])` is
reported by Bandit, C7 and C8 taint, and the base64 blob is also flagged as high entropy).

## Live PRs on GitHub
Repo: https://github.com/devanshshukla0907/receipts-demo-shop

| # | Branch | Shows | URL |
|---|---|---|---|
| 1 | `fix/discount-cap` | Clean, **Verified** | https://github.com/devanshshukla0907/receipts-demo-shop/pull/1 |
| 2 | `tests/weaken-and-vacuous` | C1 vacuous, C3 weakened tests | https://github.com/devanshshukla0907/receipts-demo-shop/pull/2 |
| 3 | `feat/restock-logic` | C2 regression | https://github.com/devanshshukla0907/receipts-demo-shop/pull/3 |
| 4 | `feat/retry-client` | C4 phantom/undeclared imports | https://github.com/devanshshukla0907/receipts-demo-shop/pull/4 |
| 5 | `chore/add-config-secrets` | C6 secrets, entropy, history scan | https://github.com/devanshshukla0907/receipts-demo-shop/pull/5 |
| 6 | `feat/report-export` | C6, C7, C8 security rules | https://github.com/devanshshukla0907/receipts-demo-shop/pull/6 |
| 7 | `ci/add-workflow` | CI workflow rules (C6, C7) | https://github.com/devanshshukla0907/receipts-demo-shop/pull/7 |
| 8 | `test/instrumented-behaviour` | C9 network, outside write, process | https://github.com/devanshshukla0907/receipts-demo-shop/pull/8 |
