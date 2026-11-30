"""Receipts: execution evidence for pull requests.

Receipts answers one question for a maintainer: *is this PR's fix real?* It does
so by running things, never by reading intent:

* **C1 Gate** -- revert the PR's source changes and run the PR's own tests. A
  real fix has at least one test that fails without it.
* **C2 Regression** -- run existing related tests before and after. Anything
  that went green -> red is a regression.
* **C3 Weakening** -- AST-diff the test files: deleted tests, new skips/xfails,
  dropped assertions.
* **C4 Phantom imports** -- new imports that resolve nowhere (not stdlib, not in
  the repository, not declared, not installed).
* **C9 Runtime behaviour** -- while the PR's tests run, an audit hook records
  outbound connections, writes outside the workspace and process starts
  (warnings only; never fails a PR).

The verdict is rule-based and every rule is printed with the evidence that
triggered it. There is no model in the loop.
"""

from irtg.receipts.models import CheckStatus, ReceiptsReport, Verdict

__all__ = ["CheckStatus", "ReceiptsReport", "Verdict"]
