"""Security analysis engines used by the C8 check.

Layout::

    security/
      model.py        Rule, SecurityFinding, Severity/Confidence vocab
      languages.py    file -> language detection, cached tree-sitter parsers
      rulepack.py     YAML rule-pack loading, validation and line matching
      rules/*.yml     the rule library (one file per language + generic)
      taint/
        specs.py      sources, sinks and sanitizers per language
        python.py     interprocedural taint analysis on the Python AST
        treesitter.py intraprocedural taint for JavaScript, TypeScript and Java

Public entry point: :func:`scan`.
"""

from irtg.receipts.security.model import Rule, SecurityFinding
from irtg.receipts.security.scan import scan

__all__ = ["Rule", "SecurityFinding", "scan"]
