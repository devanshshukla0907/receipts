"""Risk triage saves categorised, code-located findings for the UI, moderator queue and SARIF."""

from __future__ import annotations

from pathlib import Path

from irtg.receipts.demo import build
from irtg.receipts.engine import Options, check_refs
from irtg.web import intel
from irtg.web.db import WebStore

BASE = "https://github.com/acme/calc/blob/abc123"


def test_triage_categorises_and_locates_every_finding(tmp_path: Path) -> None:
    root = build(tmp_path / "calc")
    report = check_refs(str(root), "main", "sec_risky", Options(static_only=True)).model_dump(mode="json")
    res = intel.enrich(report, blob_base=BASE)

    ev = res["evidence"]
    assert ev["total"] == len(res["items"]) == 4
    assert [g["key"] for g in ev["categories"]][0] == "sql_injection"       # worst kind first
    assert all(i["category"] and i["link"].startswith(BASE) and i["snippet"] for i in res["items"])

    store = WebStore(tmp_path / "w.sqlite3")
    aid = store.create_analysis(source="github", repo="acme/calc", pr_number=7, mode="static",
                                title="acme/calc#7")
    store.upsert_reviews(aid, "acme/calc", 7, res["items"], {})
    queue = store.review_queue(None, aid=aid)
    sql = next(r for r in queue if r["category"] == "SQL / NoSQL injection")
    assert sql["link"] == f"{BASE}/calc/store.py#L8"
    assert "   8>     return conn.execute(\"SELECT" in sql["snippet"]

    sarif = intel.sarif(report, res)
    rule = next(r for r in sarif["runs"][0]["tool"]["driver"]["rules"] if r["id"] == "C6.B608")
    assert "SQL / NoSQL injection" in rule["properties"]["tags"]


def test_old_databases_get_the_new_columns(tmp_path: Path) -> None:
    import sqlite3

    db = tmp_path / "old.sqlite3"
    WebStore(db)
    with sqlite3.connect(db) as c:      # simulate a database from before this change
        c.execute("ALTER TABLE security_reviews DROP COLUMN category")
        c.execute("ALTER TABLE security_reviews DROP COLUMN link")
    WebStore(db)
    with sqlite3.connect(db) as c:
        cols = {r[1] for r in c.execute("PRAGMA table_info(security_reviews)")}
    assert {"category", "link"} <= cols
