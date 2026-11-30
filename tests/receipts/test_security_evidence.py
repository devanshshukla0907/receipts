"""Security findings are categorised and point at real code, in the API data and both reports."""

from __future__ import annotations

from pathlib import Path

import pytest

from irtg.receipts.demo import build
from irtg.receipts.engine import Options, check_refs
from irtg.receipts.evidence import blob_url, code_window, locate, security_evidence
from irtg.receipts.render import _fence, to_markdown
from irtg.web.export import _security_html

BASE = "https://github.com/acme/calc/blob/abc123"


@pytest.fixture(scope="module")
def reports(tmp_path_factory: pytest.TempPathFactory) -> dict:
    root = build(tmp_path_factory.mktemp("evidence") / "calc")
    return {br: check_refs(str(root), "main", br, Options(static_only=True))
            for br in ("sec_risky", "sec_polyglot", "sec_supply", "sec_dep", "genuine")}


def _cat(ev: dict, key: str) -> dict:
    return next(g for g in ev["categories"] if g["key"] == key)


def test_sql_injection_points_at_the_query_line(reports) -> None:
    ev = security_evidence(reports["sec_risky"].model_dump(mode="json"), base=BASE)
    sql = _cat(ev, "sql_injection")["items"][0]
    assert (sql["path"], sql["line"]) == ("calc/store.py", 8)
    assert sql["link"] == f"{BASE}/calc/store.py#L8"
    hit = [s for s in sql["snippet"] if s["hit"]]
    assert len(hit) == 1 and "SELECT * FROM users" in hit[0]["code"] and hit[0]["n"] == 8
    assert {g["key"] for g in ev["categories"]} >= {"sql_injection", "code_injection", "secrets", "path_file"}


def test_js_and_java_sql_injection_show_the_data_flow(reports) -> None:
    ev = security_evidence(reports["sec_polyglot"].model_dump(mode="json"), base=BASE)
    sql = _cat(ev, "sql_injection")["items"]
    assert {i["path"] for i in sql} == {"web/server.js", "src/main/java/demo/UserController.java"}
    for it in sql:
        assert it["cwe"] == "CWE-89" and len(it["trace"]) >= 2
        assert it["trace"][0]["note"].startswith("source") and it["trace"][-1]["note"].startswith("sink")
        assert all(t["link"].startswith(f"{BASE}/{it['path']}#L") for t in it["trace"])
    assert _cat(ev, "command_injection")["items"][0]["line"] == 13


def test_same_line_duplicates_merge_and_invisible_characters_are_shown(reports) -> None:
    ev = security_evidence(reports["sec_supply"].model_dump(mode="json"))
    hidden = next(i for i in _cat(ev, "hidden_code")["items"] if i["line"] == 11)
    assert set(hidden["codes"]) == {"C6.B613", "C7.bidi"}      # Bandit + C7 saw the same Trojan Source line
    line = next(s["code"] for s in hidden["snippet"] if s["hit"])
    assert "<U+202E>" in line and "\u202e" not in line
    assert ev["errors"] >= 3 and _cat(ev, "supply_chain")["errors"] >= 1


def test_dependency_findings_point_at_the_manifest_line(reports) -> None:
    ev = security_evidence(reports["sec_dep"].model_dump(mode="json"), base=BASE)
    typo = next(i for i in _cat(ev, "dependencies")["items"] if "C6.typosquat" in i["codes"])
    assert (typo["path"], typo["line"]) == ("pyproject.toml", 4)
    assert "reqeusts" in next(s["code"] for s in typo["snippet"] if s["hit"])


def test_clean_pr_has_no_security_section(reports) -> None:
    rep = reports["genuine"]
    assert security_evidence(rep.model_dump(mode="json"))["total"] == 0
    assert "Security risks by category" not in to_markdown(rep)


def test_markdown_report_shows_categories_links_and_code(reports) -> None:
    md = to_markdown(reports["sec_risky"], blob_base=BASE)
    assert "### Security risks by category" in md and "| SQL / NoSQL injection | 0 | 1 |" in md
    assert f"[`calc/store.py:8`]({BASE}/calc/store.py#L8)" in md
    assert "   8>     return conn.execute(\"SELECT * FROM users" in md


def test_html_report_escapes_code_and_highlights_the_line() -> None:
    ev = {"total": 1, "errors": 1, "warnings": 0, "categories": [{
        "key": "xss", "label": "Cross-site scripting (XSS)", "description": "d", "count": 1, "errors": 1,
        "warnings": 0, "items": [{"severity": "error", "path": "a.js", "line": 2, "link": f"{BASE}/a.js#L2",
                                  "codes": ["C8.x"], "cwe": "CWE-79", "message": "<b>m</b>", "also": [],
                                  "snippet": [{"n": 2, "code": "el.innerHTML = '<script>x</script>'", "hit": True}],
                                  "trace": [], "fix": ""}]}]}
    out = "\n".join(_security_html(ev))
    assert "<script>" not in out and "&lt;script&gt;" in out and "&lt;b&gt;m&lt;/b&gt;" in out
    assert "class='hit'" in out and f'href="{BASE}/a.js#L2"' in out


def test_helpers() -> None:
    assert _fence("x ``` y").startswith("````")           # PR code cannot close the fence
    assert blob_url("acme/calc", "abc") == "https://github.com/acme/calc/blob/abc"
    assert blob_url("not a repo", "abc") is None and blob_url("/local/path", "abc") is None
    assert [s["n"] for s in code_window("a\nb\nc\nd\ne\nf\ng\nh", 5)] == [2, 3, 4, 5, 6, 7, 8]
    assert code_window("a", 9) == []
    assert locate('x = 1\ndeps = ["requests"]\n', "requests") == 2


def test_cli_markdown_has_no_links_without_a_github_base(tmp_path: Path, reports) -> None:
    md = to_markdown(reports["sec_risky"])
    assert "`calc/store.py:8`" in md and "https://github.com" not in md
