"""The dashboard must actually render, on every page, without raising.

Streamlit's `AppTest` executes the script headlessly, which is the only way to
verify a dashboard short of driving a browser. Without this, a typo in a rarely
visited page ships unnoticed -- an HTTP 200 from the server proves nothing,
because Streamlit only runs the script once a session connects.

These tests run against the real SQLite store seeded with one synthetic result, so
they exercise the same code path the UI uses.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("streamlit", reason="dashboard extra not installed")

from streamlit.testing.v1 import AppTest  # noqa: E402

from irtg.db import get_store  # noqa: E402
from irtg.models import (  # noqa: E402
    BenchInstance,
    Condition,
    ExecStatus,
    ExecutionResult,
    FaultRevealingVerdict,
    GeneratedTest,
    InstanceResult,
)

# Aliased: pytest tries to collect any module-level name starting with "Test".
from irtg.models import TestReport as _TestReport  # noqa: E402

APP = Path(__file__).resolve().parents[1] / "dashboard" / "app.py"
RUN_ID = "dashboard-test"
PAGES = [
    "Scorecard",
    "Changes (drill-down)",
    "Ablation",
    "All tests",
    "Compute and cost",
    "Provenance",
]


@pytest.fixture(scope="module")
def seeded_run() -> str:
    """One run with one fault-revealing test, written to the real store."""
    store = get_store()
    instance = BenchInstance(
        instance_id="dash__example-1",
        repo="example/project",
        base_commit="0" * 40,
        patch=(
            "diff --git a/pkg/mod.py b/pkg/mod.py\n"
            "--- a/pkg/mod.py\n+++ b/pkg/mod.py\n"
            "@@ -1,2 +1,2 @@\n-def f():\n-    return 1\n+def f():\n+    return 2\n"
        ),
        problem_statement="f() returned the wrong value",
        fail_to_pass=["tests/test_mod.py::test_f"],
        source="fixture",
    )
    store.upsert_instance(instance)
    store.start_run(
        RUN_ID, "fixtures", 1, list(Condition),
        jev_enabled=False, groq_enabled=False,
        generation_backend="scripted", decision_backend="heuristic",
    )

    for condition in Condition:
        report = _TestReport(
            test=GeneratedTest(
                instance_id=instance.instance_id,
                condition=condition,
                code="def test_f():\n    assert f() == 2\n",
                test_name="test_f",
                target_path="tests/test_irtg_f.py",
                model="scripted:test",
                prompt_tokens=100,
                completion_tokens=40,
            ),
            verdict=FaultRevealingVerdict(
                pre=ExecutionResult(status=ExecStatus.FAILED, failure_signature="assert 1 == 2"),
                post=ExecutionResult(status=ExecStatus.PASSED),
            ),
        )
        store.save_result(
            InstanceResult(
                run_id=RUN_ID,
                instance_id=instance.instance_id,
                condition=condition,
                repo=instance.repo,
                tests=[report],
                llm_calls=2,
                wall_seconds=3.0,
            )
        )
    from irtg.bench.metrics import aggregate

    for condition in Condition:
        store.save_metrics(RUN_ID, aggregate(condition, store.load_results(RUN_ID)))
    return RUN_ID


def _run_app(timeout: float = 90) -> AppTest:
    app = AppTest.from_file(str(APP), default_timeout=timeout)
    app.run()
    return app


class TestDashboardRenders:
    def test_boots_with_data(self, seeded_run: str):
        app = _run_app()
        assert not app.exception, app.exception
        assert app.title

    @pytest.mark.parametrize("page", PAGES)
    def test_every_page_renders(self, seeded_run: str, page: str):
        app = _run_app()
        assert not app.exception, app.exception
        radios = [r for r in app.radio if page in r.options]
        assert radios, f"no page selector offering {page!r}"
        radios[0].set_value(page).run()
        assert not app.exception, f"{page} raised: {app.exception}"

    def test_shows_the_fault_revealing_definition(self, seeded_run: str):
        app = _run_app()
        text = " ".join(str(c.value) for c in app.caption)
        assert "fault-revealing" in text.lower()

    def test_warns_when_generation_was_recorded(self, seeded_run: str):
        """A run built from recorded completions must be flagged, not presented as a
        measurement."""
        app = _run_app()
        blob = " ".join(str(e.value) for e in app.error) + " ".join(
            str(w.value) for w in app.warning
        )
        assert "recorded" in blob.lower()
