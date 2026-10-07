"""The DECISION role: typed, calibrated decisions via TypeSafe Jev.

Four slots, each a fast decision over a closed answer space:

* `relevance`   -- keep or drop each retrieved chunk (Noul per chunk, one request)
* `fault_class` -- tag each test against a fixed taxonomy (Choice) and flag the
                   ones a human should review (Noul)
* `flakiness`   -- keep / discard / needs_review from repeat-run evidence (Choice)
* `triage`      -- which instances are worth generating for at all (fan-out)

Nothing here generates code or prose. Where no API key is configured, each slot
supplies its own labelled heuristic fallback and every resulting decision is
recorded as `DecisionSource.HEURISTIC`.
"""

from irtg.jev.client import (
    Answer,
    Choice,
    JevClient,
    JevResult,
    Noul,
    Question,
    Score,
    get_jev_client,
)
from irtg.jev.fault_class import class_distribution, tag_one, tag_tests
from irtg.jev.flakiness import gate_many, gate_test, signals_from_runs
from irtg.jev.relevance import filter_bundle, filter_stats
from irtg.jev.triage import TriageReport, TriageVerdict, triage

__all__ = [
    "Answer",
    "Choice",
    "JevClient",
    "JevResult",
    "Noul",
    "Question",
    "Score",
    "TriageReport",
    "TriageVerdict",
    "class_distribution",
    "filter_bundle",
    "filter_stats",
    "gate_many",
    "gate_test",
    "get_jev_client",
    "signals_from_runs",
    "tag_one",
    "tag_tests",
    "triage",
]
