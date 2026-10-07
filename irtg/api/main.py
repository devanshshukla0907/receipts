"""FastAPI app: GitHub webhook receiver + a small reporting API.

Not a chat interface and not a UI. Two jobs:

* receive `pull_request` webhooks, verify the signature, and run the pipeline in
  the background (GitHub expects a response in seconds; a sandboxed pipeline run
  takes minutes),
* serve the stored benchmark results as JSON so the dashboard and the write-up
  read from the same place.

Security: the webhook verifies `X-Hub-Signature-256` with HMAC-SHA256 and rejects
anything unsigned when a secret is configured. If no secret is configured the
endpoint refuses to process events rather than trusting them -- an endpoint that
runs generated code on unauthenticated input would be a remote code execution
hole. The read endpoints are unauthenticated: bind to localhost, or put an
authenticating proxy in front, before exposing this.
"""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Request, Response
from pydantic import BaseModel

from irtg import __version__
from irtg.config import get_settings
from irtg.db import get_store
from irtg.log import get_logger
from irtg.models import Condition

log = get_logger(__name__)

app = FastAPI(
    title="IRTG",
    version=__version__,
    summary="Intelligent Regression Test Generation: fault-revealing tests from diffs.",
)


# ---------------------------------------------------------------------------
# models
# ---------------------------------------------------------------------------


class Health(BaseModel):
    status: str = "ok"
    version: str = __version__
    generation_backend: str
    decision_backend: str
    embedding_backend: str
    jev_live: bool
    webhook_configured: bool


class AnalyseRequest(BaseModel):
    repo: str
    pr_number: int
    condition: Condition = Condition.RAG_CODE_HISTORY
    post: bool = False


class AnalyseAccepted(BaseModel):
    accepted: bool = True
    repo: str
    pr_number: int
    message: str


# ---------------------------------------------------------------------------
# health
# ---------------------------------------------------------------------------


@app.get("/health", response_model=Health)
def health() -> Health:
    from irtg.generation.llm import get_llm_client
    from irtg.jev import get_jev_client

    settings = get_settings()
    jev = get_jev_client()
    return Health(
        generation_backend=getattr(get_llm_client(), "backend", "unknown"),
        decision_backend=jev.transport,
        embedding_backend=settings.embedding_backend,
        jev_live=jev.available,
        webhook_configured=bool(settings.github_webhook_secret),
    )


# ---------------------------------------------------------------------------
# webhook
# ---------------------------------------------------------------------------


def verify_signature(secret: str, body: bytes, signature: str | None) -> bool:
    """Constant-time HMAC-SHA256 check of GitHub's `X-Hub-Signature-256`."""
    if not signature or not signature.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"), body, hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


_HANDLED_ACTIONS = {"opened", "synchronize", "reopened", "ready_for_review"}


@app.post("/webhook/github", status_code=202)
async def github_webhook(
    request: Request,
    background: BackgroundTasks,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str | None = Header(default=None),
) -> dict[str, Any]:
    """Receive a GitHub webhook and queue the analysis."""
    settings = get_settings()
    body = await request.body()

    if not settings.github_webhook_secret:
        # Refusing is the safe default: this endpoint causes generated code to run.
        log.error("webhook received but IRTG_GITHUB_WEBHOOK_SECRET is not configured")
        raise HTTPException(
            status_code=503,
            detail="webhook secret is not configured; refusing to process events",
        )
    if not verify_signature(settings.github_webhook_secret, body, x_hub_signature_256):
        log.warning("rejected a webhook with an invalid signature")
        raise HTTPException(status_code=401, detail="invalid signature")

    if x_github_event == "ping":
        return {"status": "pong"}
    if x_github_event != "pull_request":
        return {"status": "ignored", "reason": f"event {x_github_event!r} is not handled"}

    payload = await request.json()
    action = payload.get("action")
    pull_request = payload.get("pull_request") or {}
    repo = ((payload.get("repository") or {}).get("full_name")) or ""
    number = pull_request.get("number")

    if action not in _HANDLED_ACTIONS:
        return {"status": "ignored", "reason": f"action {action!r}"}
    if pull_request.get("draft"):
        return {"status": "ignored", "reason": "draft pull request"}
    if not repo or number is None:
        raise HTTPException(status_code=400, detail="missing repository or pull request number")

    background.add_task(_run_pr_analysis, repo, int(number))
    log.info("queued analysis for %s#%s (%s)", repo, number, action)
    return {"status": "queued", "repo": repo, "pr_number": number}


def _run_pr_analysis(repo: str, number: int) -> None:
    from irtg.api.github_bot import analyse_pull_request

    settings = get_settings()
    try:
        analyse_pull_request(repo, number, post=settings.github_post_comments)
    except Exception:  # noqa: BLE001
        log.exception("background analysis failed for %s#%d", repo, number)


@app.post("/analyse", response_model=AnalyseAccepted, status_code=202)
def analyse(request: AnalyseRequest, background: BackgroundTasks) -> AnalyseAccepted:
    """Manually trigger an analysis (the same path the webhook uses)."""
    background.add_task(
        _run_pr_analysis_with, request.repo, request.pr_number, request.condition,
        request.post,
    )
    return AnalyseAccepted(
        repo=request.repo,
        pr_number=request.pr_number,
        message="queued; poll /pr-runs or the dashboard for the result",
    )


def _run_pr_analysis_with(
    repo: str, number: int, condition: Condition, post: bool
) -> None:
    from irtg.api.github_bot import analyse_pull_request

    try:
        analyse_pull_request(repo, number, condition=condition, post=post)
    except Exception:  # noqa: BLE001
        log.exception("analysis failed for %s#%d", repo, number)


# ---------------------------------------------------------------------------
# reporting
# ---------------------------------------------------------------------------


@app.get("/runs")
def list_runs() -> list[dict[str, Any]]:
    return get_store().list_runs()


@app.get("/runs/{run_id}/metrics")
def run_metrics(run_id: str) -> list[dict[str, Any]]:
    metrics = get_store().load_metrics(run_id)
    if not metrics:
        raise HTTPException(status_code=404, detail=f"no metrics for run {run_id!r}")
    return [m.model_dump(mode="json") for m in metrics]


@app.get("/runs/{run_id}/report", response_class=Response)
def run_report(run_id: str) -> Response:
    """The markdown research report for a run."""
    from irtg.bench.report import render_benchmark_report
    from irtg.models import BenchmarkReport

    store = get_store()
    row = next((r for r in store.list_runs() if r["run_id"] == run_id), None)
    if row is None:
        raise HTTPException(status_code=404, detail=f"run {run_id!r} not found")
    results = store.load_results(run_id)
    report = BenchmarkReport(
        run_id=run_id,
        dataset=row["dataset"],
        n_instances=row["n_instances"],
        jev_enabled=bool(row["jev_enabled"]),
        groq_enabled=bool(row["groq_enabled"]),
        conditions=store.load_metrics(run_id),
    )
    return Response(
        content=render_benchmark_report(report, results), media_type="text/markdown"
    )


@app.get("/runs/{run_id}/results")
def run_results(run_id: str, condition: Condition | None = None) -> list[dict[str, Any]]:
    results = get_store().load_results(run_id, condition)
    return [r.model_dump(mode="json") for r in results]


@app.get("/runs/{run_id}/tests")
def run_tests(run_id: str, condition: Condition | None = None) -> list[dict[str, Any]]:
    return [t.model_dump(mode="json") for t in get_store().load_tests(run_id, condition)]


@app.get("/decisions")
def decisions(run_id: str | None = None) -> list[dict[str, Any]]:
    """Audit trail: how many decisions came from Jev vs the heuristic fallback."""
    return get_store().decision_stats(run_id)


@app.get("/pr-runs")
def pr_runs(limit: int = 50) -> list[dict[str, Any]]:
    rows = get_store().query(
        "SELECT * FROM pr_runs ORDER BY created_at DESC LIMIT ?", (limit,)
    )
    return [dict(r) for r in rows]
