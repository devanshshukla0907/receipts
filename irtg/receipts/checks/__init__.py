"""The four MVP checks. Each is a pure function returning a `CheckResult`.

Static checks (C3, C4) take only the `Subject`; execution checks (C1, C2) also
take a `Workspace`. Adding a check means adding a module here with a
``run(...) -> CheckResult`` function and registering it in `irtg.receipts.engine`.
"""

from irtg.receipts.checks import gate, imports, regression, security, weakening

__all__ = ["gate", "imports", "regression", "security", "weakening"]
