"""Runtime probe for C9: a pytest plugin that records what the PR's tests try to do.

The plugin module (``receipts_probe.py``) is loaded into the test process with
``-p receipts_probe`` and this directory on ``PYTHONPATH``. It is stdlib-only and
never imports ``irtg``, because it runs under the project's interpreter, not ours.
"""

from pathlib import Path

#: Directory to put on the test process's PYTHONPATH.
PROBE_DIR = Path(__file__).resolve().parent
#: Plugin name for ``pytest -p``.
PLUGIN = "receipts_probe"
#: Env var naming the JSONL log file; without it the plugin does nothing.
LOG_ENV = "RECEIPTS_PROBE_LOG"
#: Env var with extra allowed write roots (``os.pathsep``-separated): the workspace.
ALLOW_ENV = "RECEIPTS_PROBE_ALLOW"

__all__ = ["ALLOW_ENV", "LOG_ENV", "PLUGIN", "PROBE_DIR"]
