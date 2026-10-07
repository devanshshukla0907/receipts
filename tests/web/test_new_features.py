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
    assert _hits('API_KEY = "sk-abcdefghijklmnop"', SECRET_RULES) == {"C6.secret"}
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
