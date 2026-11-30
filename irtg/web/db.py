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

CREATE TABLE IF NOT EXISTS security_reviews (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    analysis_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL,              -- code|path|text: stable across re-runs
    repo        TEXT NOT NULL,
    pr_number   INTEGER,
    check_id    TEXT NOT NULL,
    code        TEXT NOT NULL,
    severity    TEXT NOT NULL,
    path        TEXT,
    line        INTEGER,
    message     TEXT NOT NULL,
    snippet     TEXT NOT NULL DEFAULT '',
    fix         TEXT NOT NULL DEFAULT '',
    points      REAL NOT NULL DEFAULT 0,
    incidents   TEXT NOT NULL DEFAULT '[]',
    jury        TEXT,                       -- real | false_positive | split | ...
    status      TEXT NOT NULL DEFAULT 'open',   -- open|confirmed|dismissed|fixed|accepted_risk
    note        TEXT NOT NULL DEFAULT '',
    moderator   TEXT NOT NULL DEFAULT '',
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL,
    UNIQUE(analysis_id, fingerprint)
);
CREATE INDEX IF NOT EXISTS ix_sr_status ON security_reviews(status, points);

CREATE TABLE IF NOT EXISTS audit_log (
    seq     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    actor   TEXT NOT NULL,
    action  TEXT NOT NULL,
    target  TEXT NOT NULL DEFAULT '',
    detail  TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS requests (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         REAL NOT NULL,
    request_id TEXT NOT NULL,
    method     TEXT NOT NULL,
    path       TEXT NOT NULL,
    status     INTEGER NOT NULL,
    ms         REAL NOT NULL
);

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

ACCOUNT_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    github_id   INTEGER PRIMARY KEY,
    login       TEXT NOT NULL UNIQUE,
    name        TEXT NOT NULL DEFAULT '',
    avatar      TEXT NOT NULL DEFAULT '',
    token       TEXT NOT NULL,               -- GitHub OAuth token, Fernet-encrypted
    ai_mode     TEXT NOT NULL DEFAULT 'platform',   -- platform | own | off
    created_at  REAL NOT NULL,
    last_login  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id          TEXT PRIMARY KEY,             -- sha256 of the cookie value, never the value itself
    login       TEXT NOT NULL,
    expires_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS usage (
    seq     INTEGER PRIMARY KEY AUTOINCREMENT,
    ts      REAL NOT NULL,
    login   TEXT NOT NULL,
    kind    TEXT NOT NULL,                    -- analysis | ai_call
    amount  INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS ix_usage ON usage(login, kind, ts);
"""


def secrets_token() -> str:
    import secrets as _s

    return _s.token_urlsafe(32)


def _hash(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode()).hexdigest()


_WRITE_LOCK = threading.Lock()


class WebStore:
    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.data_dir = self.path.parent
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as c:
            c.executescript(SCHEMA)
            c.executescript(ACCOUNT_SCHEMA)
            cols = {r[1] for r in c.execute("PRAGMA table_info(analyses)")}
            if "owner" not in cols:      # migration: analyses created before accounts existed
                c.execute("ALTER TABLE analyses ADD COLUMN owner TEXT NOT NULL DEFAULT ''")
            c.execute("CREATE INDEX IF NOT EXISTS ix_analyses_owner ON analyses(owner, created_at)")
            review_cols = {r[1] for r in c.execute("PRAGMA table_info(security_reviews)")}
            for col in ("category", "link"):      # migration: findings point at categorised code
                if col not in review_cols:
                    c.execute(f"ALTER TABLE security_reviews ADD COLUMN {col} TEXT NOT NULL DEFAULT ''")

    # ------------------------------------------------------------ accounts (public mode)
    def upsert_user(self, github_id: int, login: str, name: str, avatar: str, token: str) -> dict[str, Any]:
        now = time.time()
        with self._conn() as c:
            c.execute(
                "INSERT INTO users (github_id, login, name, avatar, token, created_at, last_login) "
                "VALUES (?,?,?,?,?,?,?) ON CONFLICT(github_id) DO UPDATE SET login=excluded.login, "
                "name=excluded.name, avatar=excluded.avatar, token=excluded.token, last_login=excluded.last_login",
                (github_id, login, name, avatar, secrets.encrypt(self.data_dir, token), now, now))
        return self.get_user(login) or {}

    def get_user(self, login: str) -> dict[str, Any] | None:
        rows = self._read("SELECT github_id, login, name, avatar, ai_mode, created_at, last_login "
                          "FROM users WHERE login = ?", (login,))
        return rows[0] if rows else None

    def user_token(self, login: str) -> str | None:
        rows = self._read("SELECT token FROM users WHERE login = ?", (login,))
        if not rows:
            return None
        try:
            return secrets.decrypt(self.data_dir, rows[0]["token"])
        except secrets.SecretError:
            return None

    def set_user_ai_mode(self, login: str, mode: str) -> None:
        with self._conn() as c:
            c.execute("UPDATE users SET ai_mode = ? WHERE login = ?", (mode, login))

    def create_session(self, login: str, ttl_seconds: int) -> str:
        sid = secrets_token()
        with self._conn() as c:
            c.execute("INSERT INTO sessions (id, login, expires_at) VALUES (?,?,?)",
                      (_hash(sid), login, time.time() + ttl_seconds))
            c.execute("DELETE FROM sessions WHERE expires_at < ?", (time.time(),))
        return sid

    def session_user(self, sid: str) -> str | None:
        if not sid:
            return None
        rows = self._read("SELECT login FROM sessions WHERE id = ? AND expires_at > ?", (_hash(sid), time.time()))
        return rows[0]["login"] if rows else None

    def delete_session(self, sid: str) -> None:
        with self._conn() as c:
            c.execute("DELETE FROM sessions WHERE id = ?", (_hash(sid),))

    def add_usage(self, login: str, kind: str, amount: int = 1) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO usage (ts, login, kind, amount) VALUES (?,?,?,?)",
                      (time.time(), login, kind, amount))

    def usage_today(self, login: str, kind: str) -> int:
        rows = self._read("SELECT coalesce(sum(amount), 0) AS n FROM usage WHERE login = ? AND kind = ? AND ts > ?",
                          (login, kind, time.time() - 86400))
        return int(rows[0]["n"]) if rows else 0

    def count_active(self, login: str) -> int:
        rows = self._read("SELECT count(*) AS n FROM analyses WHERE owner = ? AND status IN ('queued','running')",
                          (login,))
        return int(rows[0]["n"])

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
        owner: str | None = None,
    ) -> list[dict[str, Any]]:
        where, args = [], []
        if owner is not None:
            where.append("owner = ?")
            args.append(owner)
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

    def latest_by_pr(self, repo: str, owner: str | None = None) -> dict[int, dict[str, Any]]:
        extra, args = ("AND owner = ?", (repo, owner)) if owner is not None else ("", (repo,))
        rows = self._read(
            "SELECT id, pr_number, status, verdict, head_sha, created_at FROM analyses "
            f"WHERE lower(repo) = lower(?) AND pr_number IS NOT NULL {extra} ORDER BY created_at",
            args,
        )
        return {r["pr_number"]: r for r in rows}

    def stats(self, owner: str | None = None) -> dict[str, int]:
        where, args = ("WHERE owner = ?", (owner,)) if owner is not None else ("", ())
        rows = self._read(
            f"SELECT coalesce(verdict, status) AS k, count(*) AS n FROM analyses {where} GROUP BY k", args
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

    # ------------------------------------------------------------ moderation
    REVIEW_STATUSES = ("open", "confirmed", "dismissed", "fixed", "accepted_risk")

    def upsert_reviews(self, aid: str, repo: str, pr: int | None, items: list[dict],
                       jury: dict[str, str]) -> int:
        now = time.time()
        with self._conn() as c:
            for it in items:
                fp = f"{it['code']}|{it.get('path') or ''}|{(it.get('text') or '')[:120]}"
                # a decision made on the same finding in an earlier analysis of this PR carries over
                prev = c.execute(
                    "SELECT status, note, moderator FROM security_reviews WHERE repo = ? AND "
                    "coalesce(pr_number, -1) = coalesce(?, -1) AND fingerprint = ? AND status != 'open' "
                    "ORDER BY updated_at DESC LIMIT 1", (repo, pr, fp)).fetchone()
                # The snippet is the numbered code around the finding (">" marks the flagged line),
                # so the moderator sees the code itself, not just the scanner's one-line excerpt.
                window = it.get("snippet") or []
                snippet = ("\n".join(f"{s['n']:>4}{'>' if s['hit'] else ' '} {s['code']}" for s in window)
                           if window else (it.get("text") or ""))[:1500]
                c.execute(
                    "INSERT INTO security_reviews (analysis_id, fingerprint, repo, pr_number, check_id, code, "
                    "severity, path, line, message, snippet, fix, points, incidents, jury, status, note, "
                    "moderator, created_at, updated_at, category, link) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
                    "ON CONFLICT(analysis_id, fingerprint) DO UPDATE SET points=excluded.points, "
                    "jury=excluded.jury, incidents=excluded.incidents, snippet=excluded.snippet, "
                    "line=excluded.line, category=excluded.category, link=excluded.link, "
                    "updated_at=excluded.updated_at",
                    (aid, fp, repo, pr, it["check"], it["code"], it["severity"], it.get("path"), it.get("line"),
                     it["message"], snippet, it.get("fix") or "", it.get("points", 0),
                     json.dumps(it.get("incidents", [])), jury.get(fp), prev["status"] if prev else "open",
                     prev["note"] if prev else "", prev["moderator"] if prev else "", now, now,
                     it.get("category_label") or "", it.get("link") or ""))
        return len(items)

    def review_queue(self, status: str | None = "open", repo: str | None = None,
                     aid: str | None = None, limit: int = 300,
                     owner: str | None = None) -> list[dict[str, Any]]:
        where, args = [], []
        for col, val in (("r.status", status), ("r.repo", repo), ("r.analysis_id", aid), ("a.owner", owner)):
            if val:
                where.append(f"{col} = ?")
                args.append(val)
        sql = ("SELECT r.*, a.title, a.author, a.verdict FROM security_reviews r JOIN analyses a "
               "ON a.id = r.analysis_id")
        if where:
            sql += " WHERE " + " AND ".join(where)
        rows = self._read(sql + " ORDER BY r.points DESC, r.updated_at DESC LIMIT ?", (*args, limit))
        for r in rows:
            r["incidents"] = json.loads(r["incidents"] or "[]")
        return rows

    def set_review(self, rid: int, status: str, note: str, moderator: str) -> dict[str, Any] | None:
        if status not in self.REVIEW_STATUSES:
            raise ValueError(f"status must be one of {self.REVIEW_STATUSES}")
        with self._conn() as c:
            c.execute("UPDATE security_reviews SET status = ?, note = ?, moderator = ?, updated_at = ? "
                      "WHERE id = ?", (status, note[:2000], moderator[:80], time.time(), rid))
        rows = self._read("SELECT * FROM security_reviews WHERE id = ?", (rid,))
        return rows[0] if rows else None

    def review_analysis_id(self, rid: int) -> str | None:
        rows = self._read("SELECT analysis_id FROM security_reviews WHERE id = ?", (rid,))
        return rows[0]["analysis_id"] if rows else None

    def review_stats(self) -> dict[str, int]:
        rows = self._read("SELECT status, count(*) AS n FROM security_reviews GROUP BY status")
        return {r["status"]: r["n"] for r in rows}

    # ------------------------------------------------------------ audit + requests
    def audit(self, actor: str, action: str, target: str = "", detail: Any = "") -> None:
        with self._conn() as c:
            c.execute("INSERT INTO audit_log (ts, actor, action, target, detail) VALUES (?,?,?,?,?)",
                      (time.time(), actor[:80], action[:80], str(target)[:200],
                       detail if isinstance(detail, str) else json.dumps(detail)[:4000]))

    def audit_entries(self, limit: int = 200, target: str | None = None) -> list[dict[str, Any]]:
        if target:
            return self._read("SELECT * FROM audit_log WHERE target = ? ORDER BY seq DESC LIMIT ?", (target, limit))
        return self._read("SELECT * FROM audit_log ORDER BY seq DESC LIMIT ?", (limit,))

    def log_request(self, request_id: str, method: str, path: str, status: int, ms: float) -> None:
        with self._conn() as c:
            c.execute("INSERT INTO requests (ts, request_id, method, path, status, ms) VALUES (?,?,?,?,?,?)",
                      (time.time(), request_id, method, path[:300], status, round(ms, 1)))
            c.execute("DELETE FROM requests WHERE seq < (SELECT max(seq) - 20000 FROM requests)")

    def request_stats(self, limit: int = 100) -> dict[str, Any]:
        recent = self._read("SELECT * FROM requests ORDER BY seq DESC LIMIT ?", (limit,))
        agg = self._read("SELECT count(*) AS n, avg(ms) AS avg_ms, max(ms) AS max_ms, "
                         "sum(status >= 400) AS errors FROM requests WHERE ts > ?", (time.time() - 86400,))
        return {"recent": recent, "last_24h": agg[0] if agg else {}}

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
