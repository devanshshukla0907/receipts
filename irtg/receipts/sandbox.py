"""Hardened Docker sandbox: run untrusted PR code without exposing this computer.

Two phases, with different trust levels:

1. Environment build (once per repo + dependency hash, cached in a Docker volume).
   Installs the project's dependencies from the BASE commit (code the maintainers
   already accepted). Network is ON (pip needs it) but the only things mounted
   are a read-only copy of the base source and the volume being filled.
2. Test run (every C1/C2/AI-test run). Network is OFF. The PR's tree is mounted
   read-only and copied into a RAM disk inside the container; only a tiny output
   folder for the JUnit report is writable on the host.

Every test-run container gets:
  --network none              no internet, no LAN, no exfiltration
  --read-only + tmpfs         container filesystem is immutable; scratch is RAM only
  --user 10001                not root
  --cap-drop ALL              no Linux capabilities
  --security-opt no-new-privileges   no setuid escalation
  --pids-limit, --memory, --cpus     fork bombs / memory bombs are contained
  source mounted :ro          the PR cannot modify your checkout
  no Docker socket, no home directory, no credentials, no SSH agent, no env secrets
  a hard timeout, after which the container is force-removed

Docker is not a VM boundary. For hostile code at scale, run Docker with gVisor
(`--runtime=runsc`, set IRTG_SANDBOX_RUNTIME=runsc) or on a throwaway VM.
"""

from __future__ import annotations

import functools
import hashlib
import os
import shutil
import subprocess
import tempfile
import time
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path

from irtg.execution.pytest_runner import (
    _BASE_ARGS,
    _decode,
    classify,
    failure_signature,
    parse_counts,
)
from irtg.log import get_logger
from irtg.models import ExecStatus, ExecutionResult

log = get_logger(__name__)

IMAGE = "receipts-sandbox:2"
UID = "10001"
DOCKERFILE = f"""FROM python:3.12-slim
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1 GPG_KEY=
RUN apt-get update && apt-get install -y --no-install-recommends git build-essential \\
 && rm -rf /var/lib/apt/lists/* && useradd -u {UID} -m sandbox
"""

INSTALL_SCRIPT = r"""
set -u
mkdir -p /tmp/build && cp -a /src/. /tmp/build/ && cd /tmp/build
python -m venv /venv && /venv/bin/pip install -q pytest || exit 10
EXTRA=$(python - <<'PY'
import tomllib, pathlib, re
found = set()
p = pathlib.Path("pyproject.toml")
if p.exists():
    d = tomllib.loads(p.read_text())
    found |= set(d.get("project", {}).get("optional-dependencies", {}))
for f in ("setup.cfg", "setup.py"):
    if pathlib.Path(f).exists():
        found |= set(re.findall(r"['\"]?(test|tests|testing|dev)['\"]?\s*[=:]", pathlib.Path(f).read_text()))
print(next((e for e in ("test", "tests", "testing", "dev") if e in found), ""))
PY
)
if [ -f pyproject.toml ] || [ -f setup.py ]; then
  if [ -n "$EXTRA" ] && /venv/bin/pip install -q ".[$EXTRA]"; then echo "installed .[$EXTRA]";
  else /venv/bin/pip install -q . && echo "installed ."; fi
fi
if [ -f pyproject.toml ] && grep -q "dependency-groups" pyproject.toml; then
  for g in tests test dev; do /venv/bin/pip install -q --group "$g" 2>/dev/null && echo "installed group $g"; done
fi
for f in requirements*test*.txt requirements*dev*.txt requirements/test*.txt requirements/dev*.txt; do
  [ -f "$f" ] && /venv/bin/pip install -q -r "$f" && echo "installed $f"
done
chmod -R a+rX /venv
touch /venv/.receipts-ready
"""


def _docker() -> str | None:
    return shutil.which("docker")


def available() -> tuple[bool, str]:
    exe = _docker()
    if not exe:
        return False, "Docker is not installed."
    try:
        proc = subprocess.run([exe, "info", "--format", "{{.ServerVersion}}"], capture_output=True,
                              timeout=8, check=False, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired):
        return False, "Docker did not respond."
    if proc.returncode != 0:
        return False, "Docker is installed but the daemon is not running (start Docker Desktop)."
    return True, f"Docker {proc.stdout.decode().strip()}"


def _run(cmd: list[str], timeout: int, input_text: str | None = None) -> tuple[int, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout, check=False,
                              input=input_text.encode() if input_text is not None else None,
                              stdin=None if input_text is not None else subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout}s"
    return proc.returncode, _decode(proc.stdout) + _decode(proc.stderr)


def ensure_image(log_step: Callable[[str, str], None] = lambda lvl, msg: None) -> None:
    exe = _docker()
    if _run([exe, "image", "inspect", IMAGE], 30)[0] == 0:
        return
    log_step("info", "Building the sandbox image (first time only, ~1-2 min)")
    code, out = _run([exe, "build", "-t", IMAGE, "-"], 900, DOCKERFILE)
    if code != 0:
        raise RuntimeError(f"sandbox image build failed: {out[-400:]}")
    log_step("ok", f"Sandbox image {IMAGE} ready")


# Isolation tiers, strongest first. The 2026 industry default for untrusted code is a
# microVM with its own kernel (Firecracker / Kata, AWS Nitro Sandboxes, Docker Sandboxes);
# gVisor is a user-space kernel; runc shares the host kernel.
MICROVM_RUNTIMES = ("kata-fc", "kata-qemu", "kata", "kata-runtime")
TIERS = {
    "microvm": "microVM (own kernel, hardware virtualisation)",
    "gvisor": "gVisor (user-space kernel, syscalls never reach the host kernel directly)",
    "container": "Container (shares the host kernel; hardened with no network, read-only, no capabilities)",
}


@functools.cache
def _installed_runtimes() -> tuple[str, ...]:
    exe = _docker()
    if not exe:
        return ()
    try:
        out = subprocess.run([exe, "info", "--format", "{{range $k, $v := .Runtimes}}{{$k}} {{end}}"],
                             capture_output=True, text=True, timeout=20, check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return ()
    return tuple(out.split())


def _kvm_available() -> bool:
    return os.path.exists("/dev/kvm") and os.access("/dev/kvm", os.R_OK | os.W_OK)


def select_runtime() -> str | None:
    """The Docker runtime for test runs.

    ``IRTG_SANDBOX_RUNTIME`` = a runtime name (``runsc``, ``kata-fc``...) forces it;
    ``auto`` picks the strongest available: a microVM runtime when KVM exists, else
    gVisor, else plain runc. Unset keeps Docker's default (runc).
    """
    want = os.environ.get("IRTG_SANDBOX_RUNTIME", "").strip()
    if want and want != "auto":
        return want
    if want != "auto":
        return None
    have = _installed_runtimes()
    if _kvm_available():
        for rt in MICROVM_RUNTIMES:
            if rt in have:
                return rt
    return "runsc" if "runsc" in have else None


def isolation() -> dict[str, str]:
    """Which isolation tier test runs get, in plain words (shown in the UI and the log)."""
    rt = select_runtime()
    tier = "microvm" if rt and rt.startswith("kata") else "gvisor" if rt == "runsc" else "container"
    upgrade = ""
    if tier != "microvm":
        upgrade = ("For a microVM boundary, run on an EC2 instance with KVM (bare metal, or a family with "
                   "nested virtualisation) and install Kata Containers; then set IRTG_SANDBOX_RUNTIME=auto.")
    return {"tier": tier, "runtime": rt or "runc", "label": TIERS[tier], "kvm": str(_kvm_available()).lower(),
            "upgrade": upgrade}


def _runtime() -> list[str]:
    rt = select_runtime()
    return ["--runtime", rt] if rt else []


def env_volume(slug: str, key: str) -> str:
    return f"receipts-env-{hashlib.sha256(slug.encode()).hexdigest()[:8]}-{key}"


def ensure_env(src_tree: Path, slug: str, key: str,
               log_step: Callable[[str, str], None] = lambda lvl, msg: None) -> str:
    """Build (or reuse) the dependency volume for a repository; returns its name."""
    exe = _docker()
    ensure_image(log_step)
    vol = env_volume(slug, key)
    probe = [exe, "run", "--rm", "--network", "none", "-v", f"{vol}:/venv:ro", IMAGE,
             "test", "-f", "/venv/.receipts-ready"]
    if _run(probe, 60)[0] == 0:
        log_step("ok", f"Reusing sandboxed environment ({vol})")
        return vol
    _run([exe, "volume", "rm", "-f", vol], 60)
    log_step("info", "Installing dependencies inside the sandbox (network on, base commit only, "
                     "no host files writable)")
    started = time.perf_counter()
    cmd = [exe, "run", "--rm", *_runtime(), "--name", f"receipts-env-{uuid.uuid4().hex[:8]}",
           "--cap-drop", "ALL", "--cap-add", "CHOWN", "--cap-add", "DAC_OVERRIDE", "--cap-add", "FOWNER",
           "--security-opt", "no-new-privileges", "--pids-limit", "512", "--memory", "3g", "--cpus", "2",
           "-v", f"{Path(src_tree).resolve()}:/src:ro", "-v", f"{vol}:/venv", IMAGE,
           "sh", "-c", INSTALL_SCRIPT]
    code, out = _run(cmd, 1200)
    lines = [ln for ln in out.splitlines() if ln.startswith("installed")]
    if code != 0:
        log_step("error", f"Sandbox install failed ({code}): {out.strip()[-300:]}")
        raise RuntimeError(f"sandbox install failed: {out[-400:]}")
    log_step("ok", f"Sandbox environment ready in {time.perf_counter() - started:.0f}s "
                   f"({', '.join(lines) or 'pytest only'})")
    return vol


def run_pytest_sandbox(tree: Path, targets: Sequence[str], *, env_volume: str | None, timeout: int,
                       report_rel: str, extra_args: Sequence[str] = (),
                       probe_log: Path | None = None) -> ExecutionResult:
    """Run pytest on a read-only copy of `tree`, offline, unprivileged. JUnit lands in tree/report_rel.

    With `probe_log`, the C9 probe plugin is mounted read-only at /probe and its
    event log (written to /out) is copied to `probe_log` after the run.
    """
    exe = _docker()
    if not exe:
        return ExecutionResult(status=ExecStatus.ERROR, failure_signature="docker not found",
                               backend="sandbox")
    tree = Path(tree).resolve()
    out_dir = _make_out_dir()
    name = f"receipts-run-{uuid.uuid4().hex[:10]}"
    python = "/venv/bin/python" if env_volume else "python"
    junit = "/out/report.xml"
    probe_args: list[str] = []
    probe_mount: list[str] = []
    python_path = "PYTHONPATH=/work/src:/work"
    if probe_log is not None:
        from irtg.receipts.probe import ALLOW_ENV, LOG_ENV, PLUGIN, PROBE_DIR

        probe_args = ["-p", PLUGIN]
        probe_mount = ["-v", f"{PROBE_DIR}:/probe:ro", "-e", f"{LOG_ENV}=/out/probe.jsonl",
                       "-e", f"{ALLOW_ENV}=/work:/tmp:/out"]
        python_path += ":/probe"
    args = [*_BASE_ARGS, *[a for a in extra_args if not a.startswith("--junitxml")], *probe_args,
            f"--junitxml={junit}", *targets]
    inner = ("cp -a /src/. /work/ 2>/dev/null; cd /work && exec " + python + " -m pytest "
             + " ".join(_q(a) for a in args))
    cmd = [exe, "run", "--rm", *_runtime(), "--name", name,
           "--network", "none", "--read-only",
           "--tmpfs", "/tmp:rw,exec,nosuid,size=512m", "--tmpfs", f"/work:rw,exec,nosuid,size=1g,uid={UID}",
           "--user", f"{UID}:{UID}", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--pids-limit", "256", "--memory", "2g", "--memory-swap", "2g", "--cpus", "2",
           "-v", f"{tree}:/src:ro", "-v", f"{out_dir}:/out:rw",
           *(["-v", f"{env_volume}:/venv:ro"] if env_volume else []), *probe_mount,
           "-e", "HOME=/tmp", "-e", "PYTHONHASHSEED=0", "-e", "PYTHONDONTWRITEBYTECODE=1",
           "-e", "PYTEST_DISABLE_PLUGIN_AUTOLOAD=1", "-e", python_path, "-e", "TZ=UTC",
           "-w", "/work", IMAGE, "sh", "-c", inner]
    started = time.perf_counter()
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout + 30, check=False,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        subprocess.run([exe, "rm", "-f", name], capture_output=True, check=False, timeout=30)
        _copy_probe_log(out_dir, probe_log)
        shutil.rmtree(out_dir, ignore_errors=True)
        return ExecutionResult(status=ExecStatus.TIMEOUT, duration_seconds=round(time.perf_counter() - started, 3),
                               failure_signature=f"sandbox timeout after {timeout}s (container removed)",
                               backend="sandbox")
    stdout, stderr = _decode(proc.stdout), _decode(proc.stderr)
    combined = stdout + "\n" + stderr
    dest = tree / report_rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    if (out_dir / "report.xml").exists():
        shutil.copyfile(out_dir / "report.xml", dest)
    _copy_probe_log(out_dir, probe_log)
    shutil.rmtree(out_dir, ignore_errors=True)
    if proc.returncode == 125 or "Error response from daemon" in stderr:
        return ExecutionResult(status=ExecStatus.ERROR, exit_code=proc.returncode,
                               stderr_tail=stderr[-4000:], backend="sandbox",
                               failure_signature=f"sandbox infrastructure error: {stderr.strip()[:200]}")
    counts = parse_counts(combined)
    status = classify(proc.returncode, combined, counts)
    return ExecutionResult(status=status, exit_code=proc.returncode,
                           duration_seconds=round(time.perf_counter() - started, 3),
                           n_passed=counts.get("passed", 0), n_failed=counts.get("failed", 0),
                           n_errors=counts.get("errors", 0), n_skipped=counts.get("skipped", 0),
                           stdout_tail=stdout[-4000:], stderr_tail=stderr[-4000:],
                           failure_signature=failure_signature(combined) if not status.is_pass else "",
                           backend="sandbox")


def _copy_probe_log(out_dir: Path, probe_log: Path | None) -> None:
    src = out_dir / "probe.jsonl"
    if probe_log is not None and src.exists():
        probe_log.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, probe_log)


def _make_out_dir() -> Path:
    """World-writable folder for the JUnit report, bind-mounted into the container.

    It must live somewhere the Docker *daemon* can see. Under systemd with PrivateTmp the
    service has its own /tmp that the daemon cannot reach: Docker then creates the missing
    mount source as root, and the unprivileged test user cannot write the report. So use the
    configured worktree directory (a real path) instead of the process-private temp dir.
    """
    from irtg.config import get_settings

    base = Path(get_settings().worktree_dir)
    try:
        base.mkdir(parents=True, exist_ok=True)
    except OSError:
        base = Path(tempfile.gettempdir())
    out_dir = Path(tempfile.mkdtemp(prefix="receipts-out-", dir=base))
    os.chmod(out_dir, 0o777)
    return out_dir


def _q(s: str) -> str:
    return "'" + s.replace("'", "'\"'\"'") + "'"


def selftest() -> dict[str, object]:
    """Prove the isolation: try to escape from inside the sandbox and report what was blocked."""
    exe = _docker()
    ensure_image()
    probe = r"""
python - <<'PY'
import json, os, socket, subprocess
r = {}
try:
    socket.create_connection(("1.1.1.1", 443), timeout=3); r["internet"] = "REACHABLE"
except OSError as e: r["internet"] = "blocked"
try:
    open("/src/receipts_escape_test", "w").write("x"); r["write_source"] = "WRITABLE"
except OSError: r["write_source"] = "blocked"
try:
    open("/etc/receipts_escape_test", "w").write("x"); r["write_system"] = "WRITABLE"
except OSError: r["write_system"] = "blocked"
r["user"] = "root" if os.getuid() == 0 else f"uid {os.getuid()} (not root)"
r["host_home_visible"] = "VISIBLE" if os.path.exists("/host") or os.path.exists("/Users") else "not mounted"
r["docker_socket"] = "EXPOSED" if os.path.exists("/var/run/docker.sock") else "not mounted"
r["secrets_in_env"] = [k for k, v in os.environ.items() if v and any(t in k for t in ("TOKEN", "KEY", "SECRET", "PASSWORD"))] or "none"
r["kernel"] = os.uname().release
# Report BEFORE the fork bomb: some runtimes (gVisor) stop the whole sandbox when the
# process limit is hit, which is itself containment, but would lose the other results.
print(json.dumps(r), flush=True)
try:
    out = subprocess.run(["sh", "-c", "for i in $(seq 1 400); do sleep 5 & done; wait"], timeout=8,
                         capture_output=True)
    fb = "contained (pids limit)" if out.returncode != 0 or b"fork" in out.stderr.lower() else "ran"
except Exception as e:
    fb = f"contained ({type(e).__name__})"
print(json.dumps({"fork_bomb": fb}), flush=True)
PY
"""
    with tempfile.TemporaryDirectory() as tmp:
        cmd = [exe, "run", "--rm", *_runtime(), "--network", "none", "--read-only",
               "--tmpfs", "/tmp:rw,exec,nosuid,size=64m", "--user", f"{UID}:{UID}", "--cap-drop", "ALL",
               "--security-opt", "no-new-privileges", "--pids-limit", "64", "--memory", "256m",
               "-v", f"{Path(tmp).resolve()}:/src:ro", IMAGE, "sh", "-c", probe]
        code, out = _run(cmd, 120)
    import json

    result: dict[str, object] = {}
    for ln in out.splitlines():
        if ln.startswith("{"):
            try:
                result.update(json.loads(ln))
            except ValueError:
                pass
    if result and "fork_bomb" not in result:
        result["fork_bomb"] = "contained (the sandbox stopped the process storm)"
    # A different kernel inside than outside is the proof that code does not run on the host kernel.
    host = os.uname().release if hasattr(os, "uname") else ""
    inner = result.pop("kernel", "")
    if inner:
        result["kernel"] = (inner if not host else f"separate ({inner}, host {host})" if inner != host
                            else f"SHARED with host ({inner})")
    iso = isolation()
    result["isolation"] = f"{iso['label']} [runtime {iso['runtime']}]"
    return result
