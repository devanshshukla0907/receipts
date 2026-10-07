"""IRTG -- Intelligent Regression Test Generation.

Given a code diff, generate regression tests and *prove* they are
fault-revealing: failing on the pre-change (buggy) tree and passing on the
post-change (fixed) tree.

Two model roles, deliberately kept separate:

* GENERATIVE (``irtg.generation``) -- Groq-hosted Llama 3.3 70B / Qwen2.5-Coder.
  Writes test code and rationale. Nothing else.
* DECISION (``irtg.jev``) -- TypeSafe Jev, a System One model. Makes the fast,
  typed, known-answer-space decisions: chunk relevance, fault-class tagging,
  flakiness gating, batch triage. Never writes code or prose.
"""

__version__ = "0.1.0"

__all__ = ["__version__"]
