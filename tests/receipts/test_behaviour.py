"""C9: the runtime probe and the check that reads its logs."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from irtg.execution.pytest_runner import base_env, run_pytest
from irtg.receipts import demo
from irtg.receipts.checks import behaviour
from irtg.receipts.engine import Options, check_refs
from irtg.receipts.models import CheckStatus, Severity, Verdict
from irtg.receipts.probe import ALLOW_ENV, LOG_ENV, PLUGIN, PROBE_DIR
from irtg.receipts.render import to_markdown
from irtg.receipts.runner import RunConfig

EXTERNAL = "203.0.113.10"   # TEST-NET-3: documentation range, never routed

NET_TEST = f'''
import socket


def test_reaches_out():
    s = socket.socket()
    s.settimeout(0.2)
    try:
        s.connect(("{EXTERNAL}", 9))
    except OSError:
        pass
    finally:
        s.close()
'''

CLEAN_TEST = '''
def test_arithmetic():
    assert 1 + 1 == 2
'''

PROCESS_TEST = '''
import subprocess
import sys


def test_starts_python():
    subprocess.run([sys.executable, "-c", "pass"], check=True)
'''


def _probe_module():
    spec = importlib.util.spec_from_file_location("receipts_probe_under_test",
                                                  PROBE_DIR / f"{PLUGIN}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # inert: RECEIPTS_PROBE_LOG is not set here
    return module


def _run_probed(tree: Path, source: str) -> list[dict]:
    """Run one test file under the probe exactly as `Workspace.run` does."""
    (tree / "tests").mkdir(parents=True)
    (tree / "tests" / "test_probe.py").write_text(source, encoding="utf-8")
    log = tree / ".receipts" / "run.probe.jsonl"
    log.parent.mkdir()
    env = {
        "PYTHONPATH": base_env(tree)["PYTHONPATH"] + os.pathsep + str(PROBE_DIR),
        LOG_ENV: str(log),
        ALLOW_ENV: str(tree),
    }
    result = run_pytest(tree, ["tests/test_probe.py"], timeout=120,
                        extra_args=["--rootdir=.", "-p", PLUGIN], env_extra=env)
    assert result.status.is_pass, result.stdout_tail + result.stderr_tail
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _ws(*records: tuple[str, str, Path | None]) -> SimpleNamespace:
    return SimpleNamespace(probe_logs=list(records))


def _jsonl(path: Path, *events: dict) -> Path:
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return path


# ------------------------------------------------------------------ probe
@pytest.mark.slow
def test_probe_records_external_connect(tmp_path: Path) -> None:
    events = _run_probed(tmp_path / "net", NET_TEST)
    network = [e for e in events if e["kind"] == "network"]
    assert network, events
    assert EXTERNAL in network[0]["target"]
    assert network[0]["test"] == "tests/test_probe.py::test_reaches_out"
    assert network[0]["where"].startswith("tests/test_probe.py:")


@pytest.mark.slow
def test_probe_records_nothing_for_a_clean_test(tmp_path: Path) -> None:
    assert _run_probed(tmp_path / "clean", CLEAN_TEST) == []


@pytest.mark.slow
def test_probe_process_start_is_info(tmp_path: Path) -> None:
    tree = tmp_path / "proc"
    events = _run_probed(tree, PROCESS_TEST)
    assert [e["kind"] for e in events] == ["process"], events
    result = behaviour.run(None, _ws(("head", "c1-head", tree / ".receipts" / "run.probe.jsonl")))
    assert result.status is CheckStatus.PASS
    assert [(f.code, f.severity) for f in result.findings] == [("C9.process", Severity.INFO)]


def test_probe_path_helper(tmp_path: Path) -> None:
    probe = _probe_module()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    roots = probe._roots([str(workspace)]) + tuple(probe._norm(os.devnull))
    assert probe.is_allowed(str(workspace / "pkg" / "out.txt"), roots)
    assert probe.is_allowed(str(workspace), roots)
    assert not probe.is_allowed(str(tmp_path / "ws-sibling" / "out.txt"), roots)
    assert not probe.is_allowed(str(tmp_path / "elsewhere.txt"), roots)
    assert probe.is_allowed(os.devnull, roots)


def test_probe_classifies_events() -> None:
    probe = _probe_module()
    assert probe._classify("socket.connect", (None, ("127.0.0.1", 80))) is None
    assert probe._classify("socket.connect", (None, ("localhost", 80))) is None
    assert probe._classify("socket.connect", (None, "/run/app.sock")) is None
    assert probe._classify("socket.connect", (None, (EXTERNAL, 443)))[:2] == ("network",
                                                                              f"{EXTERNAL}:443")
    assert probe._classify("open", ("notes.txt", "r", 0)) is None
    assert probe._classify("open", (3, "w", 0)) is None
    kind, target, exe = probe._classify("subprocess.Popen", ("/bin/sh", ["sh", "-c", "id"], None,
                                                             None))
    assert (kind, exe) == ("process", "/bin/sh") and "-c id" in target


# ------------------------------------------------------------------ check
def test_check_warns_on_network(tmp_path: Path) -> None:
    log = _jsonl(tmp_path / "head.jsonl",
                 {"kind": "network", "target": f"{EXTERNAL}:9", "event": "socket.connect",
                  "test": "tests/test_x.py::test_y", "where": "tests/test_x.py:7"},
                 {"kind": "network", "target": f"{EXTERNAL}:9", "event": "socket.connect",
                  "test": "tests/test_x.py::test_y", "where": "tests/test_x.py:7"},
                 "not json")
    log.write_text(log.read_text(encoding="utf-8") + "{broken\n", encoding="utf-8")
    result = behaviour.run(None, _ws(("head", "c1-head", log)))
    assert result.status is CheckStatus.WARN
    [finding] = result.findings
    assert finding.code == "C9.network" and finding.severity is Severity.WARNING
    assert (finding.path, finding.line) == ("tests/test_x.py", 7)
    assert json.loads(finding.detail)["count"] == 2
    assert result.facts["network"] == 1 and result.facts["events"] == 2


def test_check_shell_and_outside_write_are_warnings(tmp_path: Path) -> None:
    log = _jsonl(tmp_path / "reverted.jsonl",
                 {"kind": "process", "target": "curl -s https://x.io", "exe": "/usr/bin/curl",
                  "event": "subprocess.Popen", "test": "t", "where": ""},
                 {"kind": "process", "target": "git status", "exe": "git",
                  "event": "subprocess.Popen", "test": "t", "where": ""},
                 {"kind": "write", "target": "/home/u/.bashrc", "event": "open", "test": "t",
                  "where": ""})
    result = behaviour.run(None, _ws(("reverted", "c1-reverted", log)))
    assert result.status is CheckStatus.WARN
    severities = {(f.code, f.message.split(": ", 1)[-1].split(" ")[0]): f.severity
                  for f in result.findings}
    assert severities[("C9.process", "curl")] is Severity.WARNING
    assert severities[("C9.process", "git")] is Severity.INFO
    assert any(f.code == "C9.write_outside" for f in result.findings)
    assert result.findings[-1].severity is Severity.INFO   # warnings sort first


def test_check_clean_log_passes(tmp_path: Path) -> None:
    result = behaviour.run(None, _ws(("head", "c1-head", _jsonl(tmp_path / "e.jsonl")),
                                     ("reverted", "c1-reverted", tmp_path / "missing.jsonl")))
    assert result.status is CheckStatus.PASS and result.findings == []
    assert result.facts["runs_instrumented"] == 2


def test_check_skips_when_not_instrumented_or_nothing_ran() -> None:
    assert behaviour.run(None, _ws(("head", "c1-head", None))).status is CheckStatus.SKIPPED
    assert behaviour.run(None, _ws()).status is CheckStatus.SKIPPED


def test_check_ignores_base_tree(tmp_path: Path) -> None:
    log = _jsonl(tmp_path / "base.jsonl",
                 {"kind": "network", "target": f"{EXTERNAL}:9", "event": "socket.connect"})
    empty = _jsonl(tmp_path / "head.jsonl")
    result = behaviour.run(None, _ws(("base", "c2-base-0", log), ("head", "c2-head-0", empty)))
    assert result.status is CheckStatus.PASS and result.findings == []


# ------------------------------------------------------------------ end to end
@pytest.mark.slow
def test_end_to_end_network_pr_vs_genuine(tmp_path: Path) -> None:
    repo = demo.build(tmp_path / "calc")
    demo._branch(repo, "net_probe", {
        "calc/__init__.py": demo.CALC_FIXED,
        "tests/test_calc.py": demo.TESTS + demo.GENUINE_TEST + NET_TEST,
    }, "fix: clamp respects upper bound")
    options = Options(run=RunConfig(timeout=120))

    net = check_refs(str(repo), "main", "net_probe", options)
    c9 = net.check("C9")
    assert c9 is not None and c9.status is CheckStatus.WARN, c9
    assert any(f.code == "C9.network" and EXTERNAL in f.message for f in c9.findings)
    assert net.verdict is Verdict.VERIFIED_WITH_WARNINGS, net.rule.reason
    assert "C9.network" in net.rule.reason
    assert "C9" in to_markdown(net)

    genuine = check_refs(str(repo), "main", "genuine", options)
    c9 = genuine.check("C9")
    assert c9 is not None and c9.status is CheckStatus.PASS and c9.findings == [], c9
    assert genuine.verdict is Verdict.VERIFIED, genuine.rule.reason
