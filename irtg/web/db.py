"""SQLite storage for the web app: analyses, their event log, settings, secrets.

A separate file from the IRTG research database: different lifecycle (user data
vs. benchmark results), and wiping one must never touch the other.

SQLite in WAL mode with one connection per call: the worker threads and the
request handlers write concurrently, WAL gives readers a consistent snapshot
while a writer is active, and a process-wide lock serialises writers so no call
ever sees ``database is locked``.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from irtg.web import secrets

SCHEMA = """
CREATE TABLE IF NOT EXISTS analyses (
    id          TEXT PRIMARY KEY,
    source      TEXT NOT NULL,              -- github | local
    repo        TEXT NOT NULL,              -- owner/name or local path
    pr_number   INTEGER,
    title       TEXT NOT NULL DEFAULT '',
    author      TEXT NOT NULL DEFAULT '',
    url         TEXT NOT NULL DEFAULT '',
    base_ref    TEXT NOT NULL DEFAULT '',
    head_ref    TEXT NOT NULL DEFAULT '',
    head_sha    TEXT NOT NULL DEFAULT '',
    mode        TEXT NOT NULL DEFAULT 'local',
    status      TEXT NOT NULL DEFAULT 'queued',  -- queued|running|done|failed|cancelled
    step        TEXT NOT NULL DEFAULT 'queued',
    verdict     TEXT,
    error       TEXT,
    report      TEXT,                       -- ReceiptsReport JSON
    ai          TEXT,                       -- AI explanation JSON
    meta        TEXT NOT NULL DEFAULT '{}', -- PR metadata, env info
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    finished_at REAL
);
CREATE INDEX IF NOT EXISTS ix_analyses_repo ON analyses(repo, pr_number);
CREATE INDEX IF NOT EXISTS ix_analyses_created ON analyses(created_at);

CREATE TABLE IF NOT EXISTS events (
    seq         INTEGER PRIMARY KEY AUTOINCREMENT,
    analysis_id TEXT NOT NULL,
    ts          REAL NOT NULL,
    step        TEXT NOT NULL,
    level       TEXT NOT NULL,              -- info | warn | error | ok
    message     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_events_analysis ON events(analysis_id, seq);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS secrets (
    id          TEXT PRIMARY KEY,
    kind        TEXT NOT NULL,              -- github | ai
    provider    TEXT NOT NULL,              -- github | gemini | bedrock | groq | openai
    label       TEXT NOT NULL DEFAULT '',
    ciphertext  TEXT NOT NULL,
    masked      TEXT NOT NULL,
    created_at  REAL NOT NULL
);
"""

_WRITE_LOCK = threading.Lock()


class WebStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.data_dir = self.path.parent
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)

    # ------------------------------------------------------------ plumbing
    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with _WRITE_LOCK:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            finally:
                conn.close()

    def _read(self, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        conn = self._connect()
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        finally:
            conn.close()

    # ------------------------------------------------------------ analyses
    def create_analysis(self, **fields: Any) -> str:
        aid = uuid.uuid4().hex[:12]
        now = time.time()
        fields.setdefault("meta", {})
        fields["meta"] = json.dumps(fields["meta"])
        cols = ["id", "created_at", "updated_at", *fields]
        vals = [aid, now, now, *fields.values()]
        with self._conn() as c:
            c.execute(
                f"INSERT INTO analyses ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                vals,
            )
        return aid

    _UPDATABLE = {
        "status", "step", "verdict", "error", "report", "ai", "meta", "title", "author",
        "url", "base_ref", "head_ref", "head_sha", "finished_at",
    }

    def update_analysis(self, aid: str, **fields: Any) -> None:
        bad = set(fields) - self._UPDATABLE
        if bad:
            raise ValueError(f"not updatable: {bad}")
        if "meta" in fields and not isinstance(fields["meta"], str):
            fields["meta"] = json.dumps(fields["meta"])
        fields["updated_at"] = time.time()
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self._conn() as c:
            c.execute(f"UPDATE analyses SET {sets} WHERE id = ?", [*fields.values(), aid])

    def get_analysis(self, aid: str) -> dict[str, Any] | None:
        rows = self._read("SELECT * FROM analyses WHERE id = ?", (aid,))
        return _decode(rows[0]) if rows else None

    def list_analyses(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        verdict: str | None = None,
        repo: str | None = None,
        q: str | None = None,
    ) -> list[dict[str, Any]]:
        where, args = [], []
        if verdict:
            where.append("verdict = ?")
            args.append(verdict)
        if repo:
            where.append("lower(repo) = lower(?)")
            args.append(repo)
        if q:
            where.append("(repo LIKE ? OR title LIKE ? OR author LIKE ?)")
            args += [f"%{q}%"] * 3
        sql = (
            "SELECT id, source, repo, pr_number, title, author, url, status, step, verdict, "
            "error, mode, head_sha, created_at, finished_at FROM analyses"
        )
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ? OFFSET ?"
        return self._read(sql, (*args, limit, offset))

    def latest_by_pr(self, repo: str) -> dict[int, dict[str, Any]]:
        rows = self._read(
            "SELECT id, pr_number, status, verdict, head_sha, created_at FROM analyses "
            "WHERE lower(repo) = lower(?) AND pr_number IS NOT NULL ORDER BY created_at",
            (repo,),
        )
        return {r["pr_number"]: r for r in rows}

    def stats(self) -> dict[str, int]:
        rows = self._read(
            "SELECT coalesce(verdict, status) AS k, count(*) AS n FROM analyses GROUP BY k"
        )
        out = {r["k"]: r["n"] for r in rows}
        out["total"] = sum(out.values())
        return out

    def delete_analysis(self, aid: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM events WHERE analysis_id = ?", (aid,))
            c.execute("DELETE FROM analyses WHERE id = ?", (aid,))

    def clear_history(self) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM events WHERE analysis_id IN "
                      "(SELECT id FROM analyses WHERE status NOT IN ('queued','running'))")
            c.execute("DELETE FROM analyses WHERE status NOT IN ('queued','running')")

    def recover_after_restart(self) -> list[str]:
        """Mark interrupted runs failed; return queued ids to resubmit."""
        with self._conn() as c:
            c.execute(
                "UPDATE analyses SET status='failed', error='The server restarted during "
                "this analysis. Re-run it.', updated_at=? WHERE status='running'",
                (time.time(),),
            )
        return [r["id"] for r in self._read("SELECT id FROM analyses WHERE status='queued'")]

    # ------------------------------------------------------------ events
    def add_event(self, aid: str, step: str, message: str, level: str = "info") -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO events (analysis_id, ts, step, level, message) VALUES (?,?,?,?,?)",
                (aid, time.time(), step, level, message[:4000]),
            )

    def events(self, aid: str, after: int = 0) -> list[dict[str, Any]]:
        return self._read(
            "SELECT seq, ts, step, level, message FROM events WHERE analysis_id = ? AND seq > ? "
            "ORDER BY seq",
            (aid, after),
        )

    # ------------------------------------------------------------ settings
    def get_setting(self, key: str, default: Any = None) -> Any:
        rows = self._read("SELECT value FROM settings WHERE key = ?", (key,))
        return json.loads(rows[0]["value"]) if rows else default

    def set_setting(self, key: str, value: Any) -> None:
        with self._conn() as c:
            c.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value)),
            )

    # ------------------------------------------------------------ secrets
    def add_secret(self, kind: str, provider: str, value: str, label: str = "") -> str:
        sid = uuid.uuid4().hex[:10]
        with self._conn() as c:
            c.execute(
                "INSERT INTO secrets (id, kind, provider, label, ciphertext, masked, created_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    sid, kind, provider, label, secrets.encrypt(self.data_dir, value),
                    secrets.mask(value), time.time(),
                ),
            )
        return sid

    def list_secrets(self, kind: str | None = None, provider: str | None = None) -> list[dict]:
        """Metadata only; never the plaintext."""
        sql, args = "SELECT id, kind, provider, label, masked, created_at FROM secrets", []
        cond = []
        if kind:
            cond.append("kind = ?")
            args.append(kind)
        if provider:
            cond.append("provider = ?")
            args.append(provider)
        if cond:
            sql += " WHERE " + " AND ".join(cond)
        return self._read(sql + " ORDER BY created_at", tuple(args))

    def reveal_secret(self, sid: str) -> str | None:
        rows = self._read("SELECT ciphertext FROM secrets WHERE id = ?", (sid,))
        return secrets.decrypt(self.data_dir, rows[0]["ciphertext"]) if rows else None

    def delete_secret(self, sid: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM secrets WHERE id = ?", (sid,))

    def delete_secrets(self, kind: str, provider: str | None = None) -> None:
        with self._conn() as c:
            if provider:
                c.execute("DELETE FROM secrets WHERE kind = ? AND provider = ?", (kind, provider))
            else:
                c.execute("DELETE FROM secrets WHERE kind = ?", (kind,))


def _decode(row: dict[str, Any]) -> dict[str, Any]:
    for key in ("report", "ai", "meta"):
        if row.get(key):
            row[key] = json.loads(row[key])
    return row
