"""C6 security patterns, AI quality parsing, generated-test extraction, exports."""

from __future__ import annotations

from irtg.receipts.checks.security import CODE_RULES, SECRET_RULES
from irtg.web.ai import parse_quality
from irtg.web.export import log_text, report_html
from irtg.web.gentests import _classify, extract_code


def _hits(line: str, rules) -> set[str]:  # noqa: ANN001
    return {code for code, rx, _ in rules if rx.search(line)}


def test_security_patterns() -> None:
    assert _hits("x = eval(data)", CODE_RULES) == {"C6.eval"}
    assert _hits("subprocess.run(cmd, shell=True)", CODE_RULES) == {"C6.shell"}
    assert _hits("obj = pickle.loads(blob)", CODE_RULES) == {"C6.pickle"}
    assert _hits("yaml.load(f)", CODE_RULES) == {"C6.yaml"}
    assert _hits("yaml.load(f, Loader=yaml.SafeLoader)", CODE_RULES) == set()
    assert _hits("requests.get(u, verify=False)", CODE_RULES) == {"C6.tls"}
    assert _hits("model.evaluate(x)", CODE_RULES) == set()       # not eval(
    assert _hits('API_KEY = "sk-abcdefghijklmnop"', SECRET_RULES) == {"C6.secret_generic"}
    assert _hits('k = "AKIA' + 'ABCDEFGHIJKLMNOP"', SECRET_RULES) == {"C6.secret"}
    assert _hits("key = os.environ['API_KEY']", SECRET_RULES) == set()


def test_quality_and_code_extraction() -> None:
    assert parse_quality("### Code quality: 7/10\n| a |") == 7.0
    assert parse_quality("no score") is None
    assert parse_quality("### Code quality: N/10\n| Correctness | 2 | x |\n| Safety | 10 | y |") == 6.0
    assert extract_code("text\n```python\ndef test_a():\n    assert 1\n```\nmore") == \
        "def test_a():\n    assert 1\n"
    assert _classify("passed", "failed") == "proves_change"
    assert _classify("passed", "passed") == "passes_either_way"
    assert _classify("failed", "failed") == "fails_on_pr"


def test_exports_escape_untrusted_text() -> None:
    row = {"id": "x1", "repo": "o/r", "pr_number": 1, "title": "<script>alert(1)</script>",
           "author": "a", "url": "", "status": "done", "verdict": None, "created_at": 0,
           "finished_at": 1, "meta": {}, "report": None, "ai": None}
    events = [{"ts": 0, "level": "info", "step": "fetch", "message": "<b>hi</b>"}]
    out = report_html(row, events)
    assert "<script>alert" not in out and "&lt;script&gt;" in out
    assert "fetch" in log_text(row, events)


def test_jury_cascade_majority_and_cost(tmp_path, monkeypatch) -> None:  # noqa: ANN001
    """Rules settle certain findings; two small jurors vote in one call each; the
    foreman is only asked about the disputed finding; cost beats the naive baseline."""
    import json as _json

    from irtg.web import jury
    from irtg.web.db import WebStore

    store = WebStore(tmp_path / "w.sqlite3")
    monkeypatch.setattr(jury.ai, "ollama_models", lambda base: ["qwen2.5:3b-instruct", "llama3.2:3b",
                                                                "qwen2.5:7b-instruct-q4_K_M"])
    det = lambda conf: _json.dumps({"text": "x = 1", "confidence": conf, "layer": "code"})  # noqa: E731
    report = {"subject": {"repo_path": str(tmp_path), "head_sha": "HEAD"}, "checks": [{
        "check_id": "C6", "findings": [
            {"code": "C6.secret", "message": "AWS key", "severity": "error", "path": None, "line": None,
             "detail": det("HIGH")},
            {"code": "C6.B608", "message": "SQL", "severity": "warning", "path": None, "line": None,
             "detail": det("LOW")},
            {"code": "C6.B108", "message": "tmp", "severity": "warning", "path": None, "line": None,
             "detail": det("MEDIUM")},
        ]}]}
    calls = []

    def fake(provider, cfg, key, system, prompt, max_tokens, timeout):  # noqa: ANN001
        calls.append(cfg["model"])
        if cfg["model"] == "qwen2.5:3b-instruct":
            return '[{"id":1,"verdict":"real","severity":"high","reason":"injection"},' \
                   '{"id":2,"verdict":"false_positive","severity":"low","reason":"constant"}]'
        if cfg["model"] == "llama3.2:3b":
            return '[{"id":1,"verdict":"real","severity":"high","reason":"injection"},' \
                   '{"id":2,"verdict":"real","severity":"low","reason":"shared tmp"}]'
        return '[{"id":1,"verdict":"false_positive","severity":"low","reason":"test cache only"}]'

    monkeypatch.setattr(jury.ai, "_call", fake)
    res = jury.deliberate(store, report)
    final = {i["code"]: (i["final"], i["decided_by"]) for i in res["items"]}
    assert final["C6.secret"] == ("real", "rule")
    assert final["C6.B608"] == ("real", "jury")
    assert final["C6.B108"] == ("false_positive", "foreman")
    assert calls == ["qwen2.5:3b-instruct", "llama3.2:3b", "qwen2.5:7b-instruct-q4_K_M"]
    assert res["cost"]["calls"] == 3 < res["cost"]["naive_calls"] == 9
    assert res["cost"]["saved_pct"] > 50
    # second run: both answers come from the cache, zero model calls
    calls.clear()
    again = jury.deliberate(store, report)
    assert calls == [] and again["stages"]["cache"] == 2
