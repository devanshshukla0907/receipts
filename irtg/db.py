"""SQLite persistence.

Two jobs:

1. Make benchmark runs *resumable* -- a 300-instance x 3-condition sweep will
   be interrupted, and re-running finished cells wastes money.
2. Give the dashboard and the write-up a queryable record, including an audit
   log of every typed decision (which model answered, with what confidence).

Design: full pydantic payloads stored as JSON, with the handful of fields the
dashboard filters or aggregates on denormalised into real columns.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from irtg.config import get_settings
from irtg.models import (
    BenchInstance,
    BenchmarkReport,
    Condition,
    ConditionMetrics,
    InstanceResult,
    TestReport,
)

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS runs (
    run_id        TEXT PRIMARY KEY,
    dataset       TEXT NOT NULL,
    n_instances   INTEGER NOT NULL DEFAULT 0,
    conditions    TEXT NOT NULL DEFAULT '[]',
    jev_enabled   INTEGER NOT NULL DEFAULT 0,
    groq_enabled  INTEGER NOT NULL DEFAULT 0,
    generation_backend TEXT NOT NULL DEFAULT '',
    decision_backend   TEXT NOT NULL DEFAULT '',
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    notes         TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS instances (
    instance_id   TEXT PRIMARY KEY,
    repo          TEXT NOT NULL,
    base_commit   TEXT NOT NULL,
    source        TEXT NOT NULL,
    payload       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS results (
    run_id        TEXT NOT NULL,
    instance_id   TEXT NOT NULL,
    condition     TEXT NOT NULL,
    repo          TEXT NOT NULL DEFAULT '',
    ok            INTEGER NOT NULL DEFAULT 1,
    error         TEXT NOT NULL DEFAULT '',
    n_tests       INTEGER NOT NULL DEFAULT 0,
    n_fault_revealing INTEGER NOT NULL DEFAULT 0,
    any_accepted  INTEGER NOT NULL DEFAULT 0,
    gold_reproduced INTEGER,
    best_score    REAL NOT NULL DEFAULT 0.0,
    wall_seconds  REAL NOT NULL DEFAULT 0.0,
    jev_calls     INTEGER NOT NULL DEFAULT 0,
    llm_calls     INTEGER NOT NULL DEFAULT 0,
    updated_at    TEXT NOT NULL,
    payload       TEXT NOT NULL,
    PRIMARY KEY (run_id, instance_id, condition)
);

CREATE TABLE IF NOT EXISTS tests (
    test_id          TEXT NOT NULL,
    run_id           TEXT NOT NULL,
    instance_id      TEXT NOT NULL,
    condition        TEXT NOT NULL,
    test_name        TEXT NOT NULL DEFAULT '',
    syntax_ok        INTEGER NOT NULL DEFAULT 0,
    fails_pre        INTEGER NOT NULL DEFAULT 0,
    passes_post      INTEGER NOT NULL DEFAULT 0,
    fault_revealing  INTEGER NOT NULL DEFAULT 0,
    accepted         INTEGER NOT NULL DEFAULT 0,
    mutation_score   REAL NOT NULL DEFAULT 0.0,
    coverage_rate    REAL NOT NULL DEFAULT 0.0,
    pass_rate        REAL NOT NULL DEFAULT 0.0,
    gate_decision    TEXT NOT NULL DEFAULT '',
    gate_confidence  REAL,
    fault_class      TEXT NOT NULL DEFAULT '',
    fault_confidence REAL,
    needs_review     INTEGER NOT NULL DEFAULT 0,
    score            REAL NOT NULL DEFAULT 0.0,
    decision_source  TEXT NOT NULL DEFAULT '',
    payload          TEXT NOT NULL,
    PRIMARY KEY (run_id, test_id)
);

CREATE TABLE IF NOT EXISTS metrics (
    run_id      TEXT NOT NULL,
    condition   TEXT NOT NULL,
    payload     TEXT NOT NULL,
    PRIMARY KEY (run_id, condition)
);

CREATE TABLE IF NOT EXISTS decisions (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id       TEXT NOT NULL DEFAULT '',
    instance_id  TEXT NOT NULL DEFAULT '',
    condition    TEXT NOT NULL DEFAULT '',
    kind         TEXT NOT NULL,
    source       TEXT NOT NULL,
    model        TEXT NOT NULL DEFAULT '',
    latency_ms   REAL,
    n_questions  INTEGER NOT NULL DEFAULT 0,
    created_at   TEXT NOT NULL,
    payload      TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS pr_runs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    repo         TEXT NOT NULL,
    pr_number    INTEGER NOT NULL,
    head_sha     TEXT NOT NULL,
    run_id       TEXT NOT NULL DEFAULT '',
    comment_url  TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    payload      TEXT NOT NULL DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_results_run ON results(run_id, condition);
CREATE INDEX IF NOT EXISTS idx_tests_run ON tests(run_id, condition);
CREATE INDEX IF NOT EXISTS idx_decisions_run ON decisions(run_id, kind);
"""


def _utcnow() -> str:
    return datetime.now(UTC).isoformat()


def _json(obj: Any) -> str:
    if hasattr(obj, "model_dump_json"):
        return obj.model_dump_json()
    return json.dumps(obj, default=str)


class Store:
    """Thread-safe-enough SQLite wrapper (one connection guarded by a lock)."""

    def __init__(self, path: Path | str | None = None) -> None:
        settings = get_settings()
        self.path = Path(path) if path else settings.db_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.commit()

    def _migrate(self) -> None:
        """Additive migrations for databases created by an earlier version.

        `CREATE TABLE IF NOT EXISTS` silently leaves an existing table alone, so a
        new column has to be added explicitly or a pre-existing benchmark database
        would break on the next write.
        """
        additions = (
            ("runs", "generation_backend", "TEXT NOT NULL DEFAULT ''"),
            ("runs", "decision_backend", "TEXT NOT NULL DEFAULT ''"),
            # NULL, not 0: "not measured" must stay distinct from "did not reproduce".
            ("results", "gold_reproduced", "INTEGER"),
        )
        for table, column, spec in additions:
            existing = {
                row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")
            }
            if column not in existing:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {spec}")

    # ------------------------------------------------------------------ plumbing
    @contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params))

    # ---------------------------------------------------------------------- runs
    def start_run(
        self,
        run_id: str,
        dataset: str,
        n_instances: int,
        conditions: Sequence[Condition],
        *,
        jev_enabled: bool,
        groq_enabled: bool,
        generation_backend: str = "",
        decision_backend: str = "",
    ) -> None:
        with self._tx() as c:
            c.execute(
                """INSERT INTO runs (run_id, dataset, n_instances, conditions,
                                     jev_enabled, groq_enabled, generation_backend,
                                     decision_backend, started_at)
                   VALUES (?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(run_id) DO UPDATE SET
                       dataset=excluded.dataset,
                       n_instances=excluded.n_instances,
                       conditions=excluded.conditions,
                       generation_backend=excluded.generation_backend,
                       decision_backend=excluded.decision_backend""",
                (
                    run_id,
                    dataset,
                    n_instances,
                    json.dumps([str(x) for x in conditions]),
                    int(jev_enabled),
                    int(groq_enabled),
                    generation_backend,
                    decision_backend,
                    _utcnow(),
                ),
            )

    def finish_run(self, run_id: str, notes: Sequence[str] = ()) -> None:
        with self._tx() as c:
            c.execute(
                "UPDATE runs SET finished_at=?, notes=? WHERE run_id=?",
                (_utcnow(), json.dumps(list(notes)), run_id),
            )

    def list_runs(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self.query("SELECT * FROM runs ORDER BY started_at DESC")]

    # ----------------------------------------------------------------- instances
    def upsert_instance(self, inst: BenchInstance) -> None:
        with self._tx() as c:
            c.execute(
                """INSERT INTO instances (instance_id, repo, base_commit, source, payload)
                   VALUES (?,?,?,?,?)
                   ON CONFLICT(instance_id) DO UPDATE SET
                       repo=excluded.repo, base_commit=excluded.base_commit,
                       source=excluded.source, payload=excluded.payload""",
                (inst.instance_id, inst.repo, inst.base_commit, inst.source, _json(inst)),
            )

    def get_instance(self, instance_id: str) -> BenchInstance | None:
        rows = self.query("SELECT payload FROM instances WHERE instance_id=?", (instance_id,))
        if not rows:
            return None
        return BenchInstance.model_validate_json(rows[0]["payload"])

    # ------------------------------------------------------------------- results
    def is_done(self, run_id: str, instance_id: str, condition: Condition) -> bool:
        rows = self.query(
            "SELECT ok FROM results WHERE run_id=? AND instance_id=? AND condition=?",
            (run_id, instance_id, str(condition)),
        )
        return bool(rows)

    def save_result(self, result: InstanceResult) -> None:
        with self._tx() as c:
            c.execute(
                """INSERT INTO results (run_id, instance_id, condition, repo, ok, error,
                        n_tests, n_fault_revealing, any_accepted, gold_reproduced,
                        best_score, wall_seconds, jev_calls, llm_calls, updated_at,
                        payload)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(run_id, instance_id, condition) DO UPDATE SET
                        repo=excluded.repo, ok=excluded.ok, error=excluded.error,
                        n_tests=excluded.n_tests,
                        n_fault_revealing=excluded.n_fault_revealing,
                        any_accepted=excluded.any_accepted,
                        gold_reproduced=excluded.gold_reproduced,
                        best_score=excluded.best_score,
                        wall_seconds=excluded.wall_seconds,
                        jev_calls=excluded.jev_calls, llm_calls=excluded.llm_calls,
                        updated_at=excluded.updated_at, payload=excluded.payload""",
                (
                    result.run_id,
                    result.instance_id,
                    str(result.condition),
                    result.repo,
                    int(not result.error),
                    result.error,
                    len(result.tests),
                    sum(1 for t in result.tests if t.verdict.is_fault_revealing),
                    int(result.any_accepted),
                    None if result.gold_reproduced is None else int(result.gold_reproduced),
                    result.best_score,
                    result.wall_seconds,
                    result.jev_calls,
                    result.llm_calls,
                    _utcnow(),
                    _json(result),
                ),
            )
        for report in result.tests:
            self.save_test(result.run_id, result.instance_id, result.condition, report)

    def load_results(self, run_id: str, condition: Condition | None = None) -> list[InstanceResult]:
        sql = "SELECT payload FROM results WHERE run_id=?"
        params: list[Any] = [run_id]
        if condition is not None:
            sql += " AND condition=?"
            params.append(str(condition))
        return [InstanceResult.model_validate_json(r["payload"]) for r in self.query(sql, params)]

    # --------------------------------------------------------------------- tests
    def save_test(
        self, run_id: str, instance_id: str, condition: Condition, report: TestReport
    ) -> None:
        with self._tx() as c:
            c.execute(
                """INSERT INTO tests (test_id, run_id, instance_id, condition, test_name,
                        syntax_ok, fails_pre, passes_post, fault_revealing, accepted,
                        mutation_score, coverage_rate, pass_rate, gate_decision,
                        gate_confidence, fault_class, fault_confidence, needs_review,
                        score, decision_source, payload)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(run_id, test_id) DO UPDATE SET
                        fault_revealing=excluded.fault_revealing,
                        accepted=excluded.accepted,
                        mutation_score=excluded.mutation_score,
                        coverage_rate=excluded.coverage_rate,
                        pass_rate=excluded.pass_rate,
                        gate_decision=excluded.gate_decision,
                        gate_confidence=excluded.gate_confidence,
                        fault_class=excluded.fault_class,
                        fault_confidence=excluded.fault_confidence,
                        needs_review=excluded.needs_review,
                        score=excluded.score,
                        decision_source=excluded.decision_source,
                        payload=excluded.payload""",
                (
                    report.test.test_id,
                    run_id,
                    instance_id,
                    str(condition),
                    report.test.test_name,
                    int(report.test.syntax_ok),
                    int(report.verdict.fails_pre),
                    int(report.verdict.passes_post),
                    int(report.verdict.is_fault_revealing),
                    int(report.accepted),
                    report.mutation.score,
                    report.coverage.changed_line_rate,
                    report.flakiness.pass_rate,
                    str(report.flakiness_gate.decision),
                    report.flakiness_gate.confidence,
                    str(report.fault_class.label),
                    report.fault_class.confidence,
                    int(report.needs_human_review),
                    report.score.total,
                    str(report.fault_class.source),
                    _json(report),
                ),
            )

    def load_tests(self, run_id: str, condition: Condition | None = None) -> list[TestReport]:
        sql = "SELECT payload FROM tests WHERE run_id=?"
        params: list[Any] = [run_id]
        if condition is not None:
            sql += " AND condition=?"
            params.append(str(condition))
        return [TestReport.model_validate_json(r["payload"]) for r in self.query(sql, params)]

    # ------------------------------------------------------------------- metrics
    def save_metrics(self, run_id: str, metrics: ConditionMetrics) -> None:
        with self._tx() as c:
            c.execute(
                """INSERT INTO metrics (run_id, condition, payload) VALUES (?,?,?)
                   ON CONFLICT(run_id, condition) DO UPDATE SET payload=excluded.payload""",
                (run_id, str(metrics.condition), _json(metrics)),
            )

    def load_metrics(self, run_id: str) -> list[ConditionMetrics]:
        return [
            ConditionMetrics.model_validate_json(r["payload"])
            for r in self.query("SELECT payload FROM metrics WHERE run_id=?", (run_id,))
        ]

    def save_report(self, report: BenchmarkReport) -> None:
        for m in report.conditions:
            self.save_metrics(report.run_id, m)
        self.finish_run(report.run_id, report.notes)

    # ----------------------------------------------------------------- decisions
    def log_decision(
        self,
        kind: str,
        source: str,
        *,
        run_id: str = "",
        instance_id: str = "",
        condition: str = "",
        model: str = "",
        latency_ms: float | None = None,
        n_questions: int = 0,
        payload: Any = None,
    ) -> None:
        """Audit trail for every typed decision the pipeline makes."""
        with self._tx() as c:
            c.execute(
                """INSERT INTO decisions (run_id, instance_id, condition, kind, source,
                        model, latency_ms, n_questions, created_at, payload)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    run_id,
                    instance_id,
                    condition,
                    kind,
                    source,
                    model,
                    latency_ms,
                    n_questions,
                    _utcnow(),
                    _json(payload or {}),
                ),
            )

    def decision_stats(self, run_id: str | None = None) -> list[dict[str, Any]]:
        sql = (
            "SELECT kind, source, COUNT(*) AS n, AVG(latency_ms) AS avg_latency_ms, "
            "SUM(n_questions) AS questions FROM decisions"
        )
        params: list[Any] = []
        if run_id:
            sql += " WHERE run_id=?"
            params.append(run_id)
        sql += " GROUP BY kind, source ORDER BY n DESC"
        return [dict(r) for r in self.query(sql, params)]

    # ------------------------------------------------------------------ pr bot
    def record_pr_run(
        self,
        repo: str,
        pr_number: int,
        head_sha: str,
        *,
        run_id: str = "",
        comment_url: str = "",
        payload: Any = None,
    ) -> None:
        with self._tx() as c:
            c.execute(
                """INSERT INTO pr_runs (repo, pr_number, head_sha, run_id, comment_url,
                                        created_at, payload)
                   VALUES (?,?,?,?,?,?,?)""",
                (repo, pr_number, head_sha, run_id, comment_url, _utcnow(), _json(payload or {})),
            )


_store: Store | None = None
_store_lock = threading.Lock()


def get_store(path: Path | str | None = None) -> Store:
    """Process-wide store singleton."""
    global _store
    with _store_lock:
        if _store is None or (path is not None and Path(path) != _store.path):
            _store = Store(path)
        return _store


def reset_store() -> None:
    global _store
    with _store_lock:
        if _store is not None:
            _store.close()
        _store = None
