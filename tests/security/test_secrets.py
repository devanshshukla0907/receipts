"""Secret detection: provider patterns, entropy, history scan, pre-commit command, masking.

Every fake key is assembled at runtime from parts, so this file never contains a
key-shaped string (GitHub push protection scans raw text).
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from typer.testing import CliRunner

from irtg.receipts.checks import security_scan
from irtg.receipts.cli import app
from irtg.receipts.security import rulepack, secrets
from irtg.receipts.subject import load_subject

UP, LOW, DIG = "ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz", "0123456789"
AWS_KEY = "AK" + "IA" + "QWERTYUIOP" + "WXYZ" + "23"          # AKIA + 16 upper/digits
RANDOM = "x7Qp" + "Lm2Vz9" + "Rk4TbW" + "8nYc1H" + "fJ6sDg"      # high-entropy, no provider prefix

# C6 core provider patterns: (positive built at runtime, negative)
CORE = [
    ("AWS access key", f'k = "{AWS_KEY}"', 'k = "AKIA-not-a-key"'),
    ("GitHub token (ghp_)", "t = " + "gh" + "p_" + UP + "abcdefghij", 't = "ghp_short"'),
    ("GitHub OAuth token (gho_)", "t = " + "gh" + "o_" + UP + "abcdefghij", 't = "gho_"'),
    ("GitHub fine-grained token", "t = " + "github" + "_pat_" + UP + LOW[:20], 't = "github_pat_x"'),
    ("Google/Gemini API key", "k = " + "AI" + "za" + UP + "abcdefghi", 'k = "AIza-short"'),
    ("Slack token", "s = " + "xo" + "xb-" + DIG + "-" + LOW, 's = "xoxb-"'),
    ("Stripe live key", "s = " + "sk" + "_live_" + UP, 's = "sk_test_"'),
    ("Private key block", "-----BEGIN RSA " + "PRIVATE KEY-----", "-----BEGIN PUBLIC KEY-----"),
]


def _hits(path: str, line: str, *, entropy: bool = True) -> list[secrets.SecretHit]:
    return secrets.scan_lines(path, [(1, line)], entropy=entropy)


# ---------------------------------------------------------------- patterns
@pytest.mark.parametrize(("name", "bad", "good"), CORE, ids=[c[0] for c in CORE])
def test_core_patterns(name: str, bad: str, good: str) -> None:
    assert any(h.kind == "pattern" for h in _hits("app.py", bad)), name
    assert not _hits("app.py", good, entropy=False), name


SECRET_RULES = [r for r in rulepack.load() if r.id.startswith("generic.secret.")]


@pytest.mark.parametrize("rule", SECRET_RULES, ids=lambda r: r.id)
def test_yaml_secret_rules_have_positive_and_negative_examples(rule: rulepack.Rule) -> None:
    assert rule.examples_bad and rule.examples_good, f"{rule.id} needs bad and good examples"
    path = ".env" if rule.files else "config.txt"
    for line in rule.examples_bad:
        assert f"C8.{rule.id}" in {h.rule_id for h in _hits(path, line)}
    for line in rule.examples_good:
        assert f"C8.{rule.id}" not in {h.rule_id for h in _hits(path, line)}


def test_pattern_count_and_yaml_has_no_full_fake_keys() -> None:
    assert 30 <= len(secrets.patterns()) <= 60
    raw = (rulepack.RULE_DIR / "secrets.yml").read_text(encoding="utf-8")
    for rule in SECRET_RULES:
        if f"id: {rule.id}\n" in raw:
            for line in rule.examples_bad:
                assert line not in raw, f"{rule.id}: write the bad example with a <+> split"


def test_gcp_service_account_and_jwt_and_db_url() -> None:
    assert _hits("sa.json", '{"type": "service_account", "project_id": "demo"}')
    assert _hits("db.py", 'URL = "postgres://admin:' + 'hunter22' + '@db.internal:5432/app"')
    jwt = "ey" + "JhbGciOiJIUzI1NiJ9" + ".ey" + "JzdWIiOiIxIn0" + ".abcdefghijklmnop"
    assert _hits("auth.py", f'token = "{jwt}"')


# ---------------------------------------------------------------- entropy
def test_shannon() -> None:
    assert secrets.shannon("aaaa") == 0
    assert secrets.shannon("ab") == 1
    assert secrets.shannon(RANDOM) > secrets.ENTROPY_THRESHOLD


def test_entropy_flags_random_literal_and_assignment() -> None:
    assert [h.kind for h in _hits("app/settings.py", f'SESSION = "{RANDOM}"')] == ["entropy"]
    assert [h.kind for h in _hits("deploy.env.example", f"SIGNING={RANDOM}")] == ["entropy"]


@pytest.mark.parametrize(("path", "line"), [
    ("app.py", 'id = "123e4567-e89b-12d3-a456-426614174000"'),               # UUID
    ("app.py", 'sha = "' + "9f86d081884c7d659a2feaa0c55ad015a3bf4f1b2b0b822cd15d6c15b0f00a08" + '"'),
    ("package-lock.json", f'"resolved": "{RANDOM}"'),                         # lockfile
    ("poetry.lock", f'hash = "{RANDOM}"'),
    ("tests/test_api.py", f'TOKEN = "{RANDOM}"'),                             # test fixture
    ("app.css", f'background: url("data:image/png;base64,{RANDOM}")'),         # base64 image
    ("app.py", 'name = "very_long_identifier_name_without_digits"'),           # identifier
    ("app.py", 'path = "src/irtg/receipts/security/secrets.py"'),              # file path
    ("app.py", f'url = "https://example.com/{RANDOM}"'),                       # URL
    ("app.py", 'short = "aB3dE6"'),                                            # too short
])
def test_entropy_ignores_known_false_alarms(path: str, line: str) -> None:
    assert not [h for h in _hits(path, line) if h.kind == "entropy"]


# ---------------------------------------------------------------- masking
def test_mask() -> None:
    assert secrets.mask(AWS_KEY) == "AKIA****YZ23"
    assert secrets.mask("abcdefghij") == "ab****"
    assert secrets.mask("abc") == "****"


def test_redact_masks_every_kind_and_keeps_the_rest() -> None:
    text = f'aws = "{AWS_KEY}"; other = "{RANDOM}"; password = "hunter2hunter2"'
    out = secrets.redact(text)
    assert AWS_KEY not in out and RANDOM not in out and "hunter2hunter2" not in out
    assert "AKIA****YZ23" in out and out.startswith('aws = "')


def test_ai_prompt_is_redacted_before_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    from irtg.web import ai

    sent: list[dict] = []
    monkeypatch.setattr(ai, "_post", lambda url, *, headers, body, timeout: sent.append(body) or {})
    ai._call("ollama", {"model": "m", "base_url": "http://x"}, None, "sys",
              f"Review: key = '{AWS_KEY}'", 10, 1.0)
    assert AWS_KEY not in json.dumps(sent) and "AKIA****YZ23" in json.dumps(sent)


def test_jury_context_is_redacted() -> None:
    from irtg.web.jury import _defang

    assert AWS_KEY not in _defang(f'KEY = "{AWS_KEY}"')


# ---------------------------------------------------------------- history + hook (real git)
def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-c", "user.email=t@example.com", "-c", "user.name=t",
                           "-c", "commit.gpgsign=false", *args], cwd=repo, check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "config.py").write_text("DEBUG = False\n", encoding="utf-8")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "base")
    return tmp_path


def _commit(repo: Path, text: str, msg: str) -> str:
    (repo / "app" / "config.py").write_text(text, encoding="utf-8")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def test_history_scan_reports_secret_added_then_deleted(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "pr")
    leak = _commit(repo, f'DEBUG = False\nAWS = "{AWS_KEY}"\n', "add key")
    _commit(repo, "DEBUG = False\n# key moved to env\n", "remove key")

    hits = secrets.scan_range(repo, "main", "pr")
    assert [(h.path, h.line, h.commit, h.masked) for h in hits] == [
        ("app/config.py", 2, leak, "AKIA****YZ23")]

    result = security_scan.run(load_subject(str(repo), "main", "pr"))
    history = [f for f in result.findings if f.code == "C6.secret_history"]
    assert len(history) == 1 and leak[:12] in history[0].message
    assert history[0].severity.value == "error"
    assert AWS_KEY not in result.model_dump_json()


def test_history_finding_not_duplicated_when_secret_still_present(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "pr")
    _commit(repo, f'DEBUG = False\nAWS = "{AWS_KEY}"\n', "add key")
    result = security_scan.run(load_subject(str(repo), "main", "pr"))
    codes = [f.code for f in result.findings]
    assert "C6.secret" in codes and "C6.secret_history" not in codes
    assert AWS_KEY not in result.model_dump_json()


def test_secrets_command_on_staged_changes(repo: Path) -> None:
    runner = CliRunner()
    assert runner.invoke(app, ["secrets", "--repo", str(repo)]).exit_code == 0

    (repo / "app" / "config.py").write_text(f'AWS = "{AWS_KEY}"\n', encoding="utf-8")
    _git(repo, "add", ".")
    res = runner.invoke(app, ["secrets", "--repo", str(repo)])
    assert res.exit_code == 1
    assert "AKIA****YZ23" in res.output and AWS_KEY not in res.output


def test_secrets_command_on_a_range(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "pr")
    _commit(repo, f'S = "{RANDOM}"\n', "entropy")
    runner = CliRunner()
    assert runner.invoke(app, ["secrets", "--repo", str(repo), "--base", "main"]).exit_code == 1
    assert runner.invoke(app, ["secrets", "--repo", str(repo), "--base", "main",
                               "--no-entropy"]).exit_code == 0


def test_pre_commit_hook_manifest() -> None:
    import yaml

    manifest = Path(__file__).resolve().parents[2] / ".pre-commit-hooks.yaml"
    hooks = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    assert hooks[0]["id"] == "receipts-secrets" and hooks[0]["entry"] == "receipts secrets"
