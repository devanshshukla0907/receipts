"""receipts_probe: records network, write and process events during a pytest run (C9).

Loaded with ``pytest -p receipts_probe``. When ``RECEIPTS_PROBE_LOG`` names a file,
an audit hook (PEP 578, ``sys.addaudithook``) appends one JSON line per event:

* ``network`` -- ``socket.connect`` / ``socket.sendto`` to a non-loopback host;
* ``write``   -- ``open`` for writing outside the allowed roots (the workspace from
  ``RECEIPTS_PROBE_ALLOW``, the temp dir, the log's directory, the null device);
* ``process`` -- ``subprocess.Popen``, ``os.system``, ``os.exec*``, ``os.posix_spawn``,
  ``os.spawn*``, ``os.startfile``.

The hook only observes; it never blocks anything. Stdlib only, Python 3.8 syntax:
the plugin runs under the project's interpreter, which may not be ours.
"""

import json
import os
import sys
import tempfile
import threading

LOG_ENV = "RECEIPTS_PROBE_LOG"
ALLOW_ENV = "RECEIPTS_PROBE_ALLOW"
MAX_EVENTS = 500

_LOOPBACK_HOSTS = ("", "localhost", "::1", "0.0.0.0", "::")
_PROCESS_EVENTS = ("subprocess.Popen", "os.system", "os.exec", "os.posix_spawn", "os.spawn",
                   "os.startfile")
_WRITE_FLAGS = 0
for _name in ("O_WRONLY", "O_RDWR", "O_CREAT", "O_APPEND", "O_TRUNC"):
    _WRITE_FLAGS |= getattr(os, _name, 0)

_state = {"fd": None, "allow": (), "workspace": (), "count": 0, "test": "<collection>"}
_local = threading.local()


def _norm(path):
    """Both spellings of a path: as given (absolute) and with links resolved."""
    absolute = os.path.normcase(os.path.abspath(path))
    try:
        real = os.path.normcase(os.path.realpath(path))
    except (OSError, ValueError):
        real = absolute
    return {absolute, real}


def _roots(paths):
    out = set()
    for p in paths:
        if p:
            for n in _norm(p):
                out.add(n.rstrip("\\/") or n)
    # Longest first, so the most specific root names the location in `where`.
    return tuple(sorted(out, key=len, reverse=True))


def _under(path, root):
    return path == root or path.startswith(root + os.sep) or path.startswith(root + "/")


def is_allowed(path, roots):
    """True when `path` lies inside one of `roots` (already normalised by `_roots`)."""
    return any(_under(p, r) for p in _norm(path) for r in roots)


def _is_loopback(host):
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return True
    host = host.strip("[]").lower()
    if host.startswith("::ffff:"):
        host = host[7:]
    return host in _LOOPBACK_HOSTS or host.startswith("127.")


def _where():
    """`relpath:line` of the innermost frame that lies in the workspace, else ''."""
    try:
        frame = sys._getframe(2)
    except ValueError:
        return ""
    while frame is not None:
        filename = os.path.normcase(os.path.abspath(frame.f_code.co_filename))
        for root in _state["workspace"]:
            if _under(filename, root):
                rel = os.path.relpath(filename, root).replace(os.sep, "/")
                return f"{rel}:{frame.f_lineno}"
        frame = frame.f_back
    return ""


def _argv_text(args):
    if isinstance(args, (str, bytes)):
        return os.fsdecode(args)
    try:
        return " ".join(os.fsdecode(a) if isinstance(a, (str, bytes)) else str(a) for a in args)
    except TypeError:
        return str(args)


def _first_token(text):
    text = text.strip()
    if text.startswith('"'):
        end = text.find('"', 1)
        return text[1:end] if end > 0 else text[1:]
    return text.split()[0] if text.split() else ""


def _process(event, args):
    """(executable, command line) for a process-start event."""
    if event == "subprocess.Popen":
        executable, argv = args[0], args[1]
        text = _argv_text(argv)
    elif event == "os.system":
        executable, text = None, _argv_text(args[0])
    elif event == "os.spawn":
        executable, text = args[1], _argv_text(args[2])
    elif event == "os.startfile":
        executable, text = args[0], _argv_text(args[0])
    else:  # os.exec, os.posix_spawn: (path, argv, env)
        executable, text = args[0], _argv_text(args[1])
    exe = os.fsdecode(executable) if isinstance(executable, (str, bytes, os.PathLike)) else ""
    if not exe:
        exe = _first_token(text)
    return exe, text[:200]


def _classify(event, args):
    """(kind, target, exe) or None when the event is not interesting."""
    if event in ("socket.connect", "socket.sendto"):
        address = args[1] if len(args) > 1 else None
        if not isinstance(address, tuple) or len(address) < 2 or _is_loopback(address[0]):
            return None
        host = address[0].decode() if isinstance(address[0], bytes) else str(address[0])
        return "network", f"{host}:{address[1]}", ""
    if event == "open":
        path, mode, flags = (tuple(args) + (None, None, None))[:3]
        if isinstance(mode, str):
            if not any(c in mode for c in "wax+"):
                return None
        elif not (isinstance(flags, int) and flags & _WRITE_FLAGS):
            return None
        if isinstance(path, int) or not isinstance(path, (str, bytes, os.PathLike)):
            return None
        path = os.path.abspath(os.fsdecode(os.fspath(path)))   # relative -> joined with cwd
        if is_allowed(path, _state["allow"]):
            return None
        return "write", path, ""
    if event in _PROCESS_EVENTS:
        exe, text = _process(event, args)
        return "process", text or exe, exe
    return None


def _hook(event, args):
    if getattr(_local, "busy", False) or _state["fd"] is None:
        return
    if _state["count"] >= MAX_EVENTS:
        return
    _local.busy = True
    try:
        found = _classify(event, args)
        if found is None:
            return
        kind, target, exe = found
        record = {"kind": kind, "target": target, "event": event, "test": _state["test"],
                  "where": _where()}
        if exe:
            record["exe"] = exe
        _state["count"] += 1
        os.write(_state["fd"], (json.dumps(record) + "\n").encode("utf-8"))
    except Exception:  # noqa: BLE001 -- the probe must never break a test run
        pass
    finally:
        _local.busy = False


def _install():
    log_path = os.environ.get(LOG_ENV)
    if not log_path or not hasattr(sys, "addaudithook"):
        return
    log_path = os.path.abspath(log_path)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0)
    try:
        _state["fd"] = os.open(log_path, flags, 0o644)
    except OSError:
        return
    workspace = [p for p in os.environ.get(ALLOW_ENV, "").split(os.pathsep) if p]
    _state["workspace"] = _roots(workspace)
    _state["allow"] = _roots(workspace + [tempfile.gettempdir(), os.path.dirname(log_path)]) + \
        tuple(_norm(os.devnull)) + ("/dev",)
    sys.addaudithook(_hook)


# ------------------------------------------------------------------ pytest hooks
def pytest_runtest_logstart(nodeid, location):
    _state["test"] = nodeid


def pytest_runtest_logfinish(nodeid, location):
    _state["test"] = "<session>"


_install()
