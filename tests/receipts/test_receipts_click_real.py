"""Real data: genuine upstream click bug fixes must come out Verified.

Skipped unless the mined click dataset and clone exist locally
(`.irtg/datasets/click-verified.jsonl`, `.irtg/repos/pallets__click`).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from irtg.receipts.engine import Options, check_refs
from irtg.receipts.models import Verdict
from irtg.receipts.runner import RunConfig

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / ".irtg" / "datasets" / "click-verified.jsonl"
# Two fast instances; the full nine are run by hand (see docs/RECEIPTS.md).
PICK = {"0551bf5358", "7d05a59b9d"}

pytestmark = [
    pytest.mark.slow,
    pytest.mark.skipif(not DATASET.is_file(), reason="click dataset not mined locally"),
]


def _rows() -> list[dict]:
    if not DATASET.is_file():
        return []
    rows = [json.loads(ln) for ln in DATASET.read_text().splitlines() if ln.strip()]
    return [r for r in rows if r["instance_id"].rsplit("-", 1)[1] in PICK]


@pytest.mark.parametrize("row", _rows(), ids=lambda r: r["instance_id"])
def test_genuine_click_fix_is_verified(row: dict) -> None:
    repo = Path(row["local_path"])
    if not repo.is_absolute():
        repo = ROOT / repo
    if not repo.is_dir():
        pytest.skip("click clone missing")
    head = row["instance_id"].rsplit("-", 1)[1]
    report = check_refs(str(repo), row["base_commit"], head, Options(run=RunConfig(timeout=300)))
    assert report.verdict in (Verdict.VERIFIED, Verdict.VERIFIED_WITH_WARNINGS), report.rule.reason
    assert report.check("C1").facts["strength"] == "behavioural"
