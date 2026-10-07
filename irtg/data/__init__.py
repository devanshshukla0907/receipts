"""Dataset layer.

* `swebench` -- the primary benchmark (SWE-bench Lite / Verified).
* `mining`   -- the secondary, self-mined dataset (PyDriller over a live repo).
* `fixtures` -- tiny self-contained instances used to verify the harness offline.
"""

from irtg.data.swebench import (
    SWEBENCH_REPOS,
    load_instances,
    load_swebench,
    read_jsonl,
    write_jsonl,
)

__all__ = [
    "SWEBENCH_REPOS",
    "load_instances",
    "load_swebench",
    "read_jsonl",
    "write_jsonl",
]
