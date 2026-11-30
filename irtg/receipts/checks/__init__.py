"""Receipts checks. Each module exposes ``CHECK_ID``, ``NAME`` and ``run(...) -> CheckResult``.

=======  ====================  =============================================  ===========
id       module                what it decides                                needs code?
=======  ====================  =============================================  ===========
C1       gate                  PR tests fail on old code, pass on new         runs tests
C2       regression            existing related tests still pass              runs tests
C3       weakening             tests not deleted / skipped / weakened         static
C4       imports               every new import resolves                      static
C6       security_scan         Bandit, secrets, OSV dependencies, CI risks    static
C7       supplychain           backdoors, hidden Unicode, prompt injection    static
C8       dataflow              rule library + taint analysis (Py/JS/TS/Java)  static
C9       behaviour             network / writes / processes in PR tests       runs tests
=======  ====================  =============================================  ===========

Adding a check: create the module, register it in ``irtg.receipts.engine`` and
decide in ``irtg.receipts.verdict`` which rule its FAIL/WARN feeds.
"""

from irtg.receipts.checks import (
    behaviour,
    dataflow,
    gate,
    imports,
    regression,
    security_scan,
    supplychain,
    weakening,
)

__all__ = [
    "behaviour",
    "dataflow",
    "gate",
    "imports",
    "regression",
    "security_scan",
    "supplychain",
    "weakening",
]
