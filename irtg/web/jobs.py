"""Background analysis jobs.

Why threads and not Celery/RQ: one process, no broker to install, and the work
is subprocess-bound (git, pytest), so the GIL is irrelevant. The queue lives in
SQLite (`analyses.status = 'queued'`), so queued jobs survive a restart and
runs interrupted by one are marked failed with a clear message.

Concurrency rules:
* at most `parallel` analyses run at once (Settings, default 1 -- test suites
  compete for CPU and parallel runs make timeouts flaky);
* one analysis per repository at a time (a lock per clone), because two
  `git fetch`/`worktree add` calls on the same clone race on `.git/index.lock`.
"""

from __future__ import annotations

import threading
import time
import traceback
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from irtg.log import get_logger
from irtg.receipts.engine import Options, run_receipts
from irtg.receipts.runner import RunConfig
from irtg.receipts.subject import SubjectError, load_subject
from irtg.web import ai
from irtg.web.db import WebStore
from irtg.web.envs import ensure_env
from irtg.web.github import GitHub, GitHubError, RepoRef, sync_pr

log = get_logger(__name__)

STEPS = [
    ("fetch", "Fetch PR"),
    ("clone", "Clone & fetch"),
    ("diff", "Read the diff"),
    ("static", "Static checks"),
    ("env", "Test environment"),
    ("gate", "C1 Gate"),
    ("regression", "C2 Regression"),
    ("behaviour", "C9 Behaviour"),
    ("verdict", "Verdict"),
    ("gentests", "AI tests"),
    ("jury", "Security jury"),
    ("ai", "AI explanation"),
]

DEFAULT_RUN_SETTINGS: dict[str, Any] = {
    "mode": "local",             # local | docker | static
    "install_from": "base",      # base | head
    "install_deps": True,
    "timeout": 300,
    "regression_budget": 300,
    "max_regression_files": 10,
    "parallel": 1,
    "ai_on_complete": True,
    "gen_tests": True,           # AI writes + runs tests when the PR proves nothing
}


class Cancelled(Exception):
    pass


@dataclass(slots=True)
class Paths:
    data_dir: Path
    repos: Path
    envs: Path


class JobManager:
    def __init__(self, store: WebStore, paths: Paths, token_provider: Any) -> None:
        self.store = store
        self.paths = paths
        self.token_provider = token_provider      # () -> str | None
        self._cancel: set[str] = set()
        self._repo_locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=self.settings()["parallel"],
                                        thread_name_prefix="receipts-job")

    # ------------------------------------------------------------ settings
    def settings(self) -> dict[str, Any]:
        saved = self.store.get_setting("run", {}) or {}
        return {**DEFAULT_RUN_SETTINGS, **saved}

    # ------------------------------------------------------------ control
    def submit(self, aid: str) -> None:
        self._pool.submit(self._guarded, aid)

    def cancel(self, aid: str) -> None:
        self._cancel.add(aid)
        row = self.store.get_analysis(aid)
        if row and row["status"] == "queued":
            self.store.update_analysis(aid, status="cancelled", step="cancelled",
                                       finished_at=time.time())
            self.store.add_event(aid, "cancelled", "Cancelled before it started.", "warn")

    def resume(self) -> None:
        for aid in self.store.recover_after_restart():
            self.submit(aid)

    def shutdown(self) -> None:
        self._pool.shutdown(wait=False, cancel_futures=True)

    def _lock_for(self, key: str) -> threading.Lock:
        with self._locks_guard:
            return self._repo_locks.setdefault(key.lower(), threading.Lock())

    # ------------------------------------------------------------ run
    def _guarded(self, aid: str) -> None:
        row = self.store.get_analysis(aid)
        if not row or row["status"] != "queued":
            return
        if aid in self._cancel:
            return
        # Worker threads don't inherit the request's context: make AI routing/quotas
        # (irtg.web.ai) see the analysis owner as the current user.
        from irtg.web import accounts

        accounts.CURRENT_USER.set(row.get("owner") or None)
        lock = self._lock_for(row["repo"])
        if not lock.acquire(blocking=False):
            self.event(aid, "queued", "Waiting: another analysis of this repository is running.")
            lock.acquire()
        try:
            self._run(aid)
        finally:
            lock.release()
            self._cancel.discard(aid)

    def event(self, aid: str, step: str, message: str, level: str = "info") -> None:
        self.store.add_event(aid, step, message, level)

    def _step(self, aid: str, step: str, message: str) -> None:
        if aid in self._cancel:
            raise Cancelled()
        self.store.update_analysis(aid, step=step)
        self.event(aid, step, message)

    def _run(self, aid: str) -> None:
        row = self.store.get_analysis(aid)
        assert row is not None
        settings = self.settings()
        self.store.update_analysis(aid, status="running", step="fetch")
        meta: dict[str, Any] = dict(row.get("meta") or {})
        try:
            if row["source"] == "github":
                repo_path, base, head, pr = self._prepare_github(aid, row, meta)
            else:
                repo_path, base, head = Path(row["repo"]), row["base_ref"], row["head_ref"]
                pr = {"title": row["title"], "author": row["author"], "body": ""}
                self._step(aid, "clone", f"Using local repository {repo_path}")

            self._step(aid, "diff", "Computing the merge-base diff and the PR's own tests")
            subject = load_subject(repo_path, base, head)
            meta["files"] = [{"path": f.path, "status": f.status, "test": f.is_test}
                             for f in subject.files]
            self.store.update_analysis(aid, meta=meta, head_sha=subject.head_sha)
            self.event(
                aid, "diff",
                f"{len(subject.source_files)} Python source file(s), {len(subject.test_files)} "
                f"test file(s), {len(subject.other_files)} other file(s); "
                f"{len(subject.pr_test_ids)} PR test(s) found.",
                "ok",
            )

            mode = row["mode"]
            python: str | None = None
            sandbox_env: str | None = None
            needs_exec = bool(subject.source_files or subject.test_files) and mode != "static"
            if needs_exec and mode == "docker":
                sandbox_env = self._sandbox_env(aid, row, repo_path, subject, settings, meta)
            elif needs_exec and row["source"] == "github" and settings["install_deps"]:
                self._step(aid, "env", "Preparing a test environment for this repository")
                commit = subject.merge_base if settings["install_from"] == "base" else subject.head_sha
                env = ensure_env(
                    self.paths.envs, repo_path, commit,
                    slug=row["repo"].replace("/", "__"),
                    log_step=lambda level, msg: self.event(aid, "env", msg, level),
                )
                meta["env"] = env.as_dict()
                self.store.update_analysis(aid, meta=meta)
                if env.ok:
                    python = env.python
                else:
                    self.event(aid, "env", "Environment setup failed; checks needing tests "
                               "will be Inconclusive.", "error")
                    python = env.python
            elif mode == "static":
                self.event(aid, "env", "Static-only mode: no PR code will be executed.", "warn")

            def progress(step: str, message: str) -> None:
                self._step(aid, step, message)

            options = Options(
                run=RunConfig(
                    backend="sandbox" if mode == "docker" else "subprocess",
                    timeout=int(settings["timeout"]),
                    python=python,
                    sandbox_env=sandbox_env,
                ),
                title=pr.get("title", ""),
                body=pr.get("body", ""),
                static_only=mode == "static",
                max_regression_files=int(settings["max_regression_files"]),
                regression_budget_seconds=int(settings["regression_budget"]),
                progress=progress,
            )
            report = run_receipts(subject, options)
            report_json = report.model_dump_json()
            self.store.update_analysis(aid, report=report_json, verdict=report.verdict.value)
            self.event(aid, "verdict", f"Verdict: {report.verdict.label}. {report.rule.reason}",
                       "ok" if report.verdict.exit_code == 0 else "warn")

            report_dict = report.model_dump(mode="json")
            if (settings.get("gen_tests", True) and mode != "static" and subject.source_files
                    and report.verdict.value == "unproven"):
                self.generate_tests(aid, report=report_dict, python=python)
            sec = [c for c in report_dict["checks"] if c["check_id"] in ("C6", "C7") and c.get("findings")]
            if sec:
                self.run_jury(aid, report=report_dict)
            self.security_triage(aid, report=report_dict)
            if settings.get("ai_on_complete", True):
                self.explain(aid, pr=pr, report=report_dict, diff=subject.patch)
            self.store.update_analysis(aid, status="done", step="done", finished_at=time.time())
            self.event(aid, "done", "Analysis complete.", "ok")
            self.store.audit("system", "analysis.done", aid, {"verdict": report.verdict.value})
        except Cancelled:
            self.store.update_analysis(aid, status="cancelled", step="cancelled",
                                       finished_at=time.time())
            self.event(aid, "cancelled", "Cancelled.", "warn")
        except (GitHubError, SubjectError) as exc:
            hint = getattr(exc, "hint", "")
            if getattr(exc, "status", None) == 401 and row.get("owner"):
                hint = "Your GitHub sign-in has expired or was revoked: sign out and sign in with GitHub again."
            self._fail(aid, f"{exc}" + (f" {hint}" if hint else ""))
        except Exception as exc:  # noqa: BLE001 - surfaced to the user, logged in full
            log.exception("analysis %s crashed", aid)
            self._fail(aid, f"{type(exc).__name__}: {exc}", traceback.format_exc()[-1500:])

    def _sandbox_env(self, aid: str, row: dict[str, Any], repo_path: Path, subject: Any,
                     settings: dict[str, Any], meta: dict[str, Any]) -> str | None:
        """Dependencies installed INSIDE the Docker sandbox, from the base commit, cached per repo."""
        from irtg.receipts import sandbox
        from irtg.vcs import add_worktree, remove_worktree
        from irtg.web.envs import env_key

        iso = sandbox.isolation()
        self._step(aid, "env", f"Sandbox mode: PR code runs isolated, {iso['label']} [runtime {iso['runtime']}]; "
                   "no network, read-only source, non-root, resource limits")
        meta["isolation"] = iso
        commit = subject.merge_base if settings["install_from"] == "base" else subject.head_sha
        if not settings["install_deps"]:
            sandbox.ensure_image(lambda lvl, msg: self.event(aid, "env", msg, lvl))
            return None
        tree = self.paths.envs / "_sbsrc" / uuid.uuid4().hex[:8]
        try:
            add_worktree(repo_path, commit, tree)
            vol = sandbox.ensure_env(tree, row["repo"], env_key(repo_path, commit),
                                     lambda lvl, msg: self.event(aid, "env", msg, lvl))
        except Exception as exc:  # noqa: BLE001 - tests will then be Inconclusive, never a wrong verdict
            self.event(aid, "env", f"Sandbox environment failed: {exc}", "error")
            vol = None
        finally:
            remove_worktree(repo_path, tree)
        meta["env"] = {"sandbox": True, "volume": vol, "image": sandbox.IMAGE, "ok": bool(vol)}
        self.store.update_analysis(aid, meta=meta)
        return vol

    def _fail(self, aid: str, message: str, detail: str = "") -> None:
        self.store.update_analysis(aid, status="failed", step="failed", error=message,
                                   finished_at=time.time())
        self.event(aid, "failed", message + (f"\n{detail}" if detail else ""), "error")

    def _prepare_github(
        self, aid: str, row: dict[str, Any], meta: dict[str, Any]
    ) -> tuple[Path, str, str, dict[str, Any]]:
        owner, name = row["repo"].split("/", 1)
        ref = RepoRef(owner, name, row["pr_number"])
        token = self.token_provider(row.get("owner") or None)
        self._step(aid, "fetch", f"Fetching {ref.full}#{ref.pr} from GitHub"
                   + (" (authenticated)" if token else " (anonymous: public repos only)"))
        gh = GitHub(token)
        try:
            try:
                pr = gh.pull(ref, int(row["pr_number"]))
            except GitHubError as exc:
                if exc.status != 401 or not token:
                    raise
                # Stored sign-in revoked or expired: public repositories still work without it.
                self.event(aid, "fetch", "Your GitHub sign-in is no longer valid; continuing without it "
                           "(public repositories only). Sign out and in again to restore private access.",
                           "warn")
                gh.close()
                token = None
                gh = GitHub(None)
                pr = gh.pull(ref, int(row["pr_number"]))
        finally:
            gh.close()
        meta["pr"] = {k: pr[k] for k in ("additions", "deletions", "changed_files", "commits",
                                         "state", "draft", "author_association", "base_label",
                                         "head_label", "html_url")}
        self.store.update_analysis(
            aid, title=pr["title"], author=pr["author"], url=pr["html_url"],
            base_ref=pr["base_ref"], head_ref=pr["head_label"], head_sha=pr["head_sha"], meta=meta,
        )
        self.event(aid, "fetch", f"\"{pr['title']}\" by @{pr['author']}: +{pr['additions']} "
                   f"-{pr['deletions']} in {pr['changed_files']} file(s)", "ok")
        self._step(aid, "clone", "Cloning / fetching the repository (blobless, cached)")
        started = time.perf_counter()
        path = sync_pr(self.paths.repos, ref, int(row["pr_number"]), pr["base_sha"],
                       pr["head_sha"], token)
        self.event(aid, "clone", f"Repository ready in {time.perf_counter() - started:.0f}s", "ok")
        return path, pr["base_sha"], pr["head_sha"], pr

    # ------------------------------------------------------------ AI tests
    def generate_tests(self, aid: str, *, report: dict[str, Any] | None = None,
                       python: str | None = None) -> dict[str, Any]:
        from irtg.web import gentests

        row = self.store.get_analysis(aid)
        assert row is not None
        report = report or row.get("report")
        if not report:
            raise ValueError("no report yet")
        meta = dict(row.get("meta") or {})
        if python is None and row["mode"] != "docker":
            python = (meta.get("env") or {}).get("python")
        self.store.update_analysis(aid, step="gentests")
        self.event(aid, "gentests", "The PR does not prove its change, so the AI will write tests "
                   "and Receipts will run them with and without the change")
        try:
            result = gentests.generate(
                self.store, report, python=python,
                timeout=min(int(self.settings()["timeout"]), 300),
                sandboxed=row["mode"] == "docker", sandbox_env=(meta.get("env") or {}).get("volume"),
                log=lambda level, msg: self.event(aid, "gentests", msg, level),
            )
        except Exception as exc:  # noqa: BLE001 - never lose the analysis over this
            log.exception("test generation failed for %s", aid)
            result = {"ok": False, "summary": f"Test generation failed: {type(exc).__name__}: {exc}"}
            self.event(aid, "gentests", result["summary"], "error")
        meta = dict((self.store.get_analysis(aid) or {}).get("meta") or {})
        meta["generated"] = result
        self.store.update_analysis(aid, meta=meta)
        return result

    # ------------------------------------------------------------ security jury
    def run_jury(self, aid: str, *, report: dict[str, Any] | None = None) -> dict[str, Any]:
        from irtg.web import jury

        row = self.store.get_analysis(aid)
        assert row is not None
        report = report or row.get("report")
        if not report:
            raise ValueError("no report yet")
        self.store.update_analysis(aid, step="jury")
        self.event(aid, "jury", "Security jury: rules first, then small AI jurors, foreman only on disagreement")
        try:
            result = jury.deliberate(self.store, report,
                                     log_step=lambda level, msg: self.event(aid, "jury", msg, level))
        except Exception as exc:  # noqa: BLE001
            log.exception("jury failed for %s", aid)
            result = {"summary": f"Jury failed: {type(exc).__name__}: {exc}", "items": []}
            self.event(aid, "jury", result["summary"], "error")
        meta = dict((self.store.get_analysis(aid) or {}).get("meta") or {})
        meta["jury"] = result
        self.store.update_analysis(aid, meta=meta)
        return result

    # ------------------------------------------------------------ risk + moderation queue
    def security_triage(self, aid: str, *, report: dict[str, Any] | None = None) -> dict[str, Any]:
        from irtg.web import intel

        row = self.store.get_analysis(aid)
        assert row is not None
        report = report or row.get("report")
        if not report:
            raise ValueError("no report yet")
        try:
            res = intel.enrich(report, blob_base=_blob_base(row, report))
        except Exception as exc:  # noqa: BLE001
            log.exception("intel failed for %s", aid)
            self.event(aid, "jury", f"Risk scoring failed: {exc}", "warn")
            return {}
        meta = dict((self.store.get_analysis(aid) or {}).get("meta") or {})
        jury_map = {f"{i['code']}|{i.get('path') or ''}|{(i.get('text') or '')[:120]}": i["final"]
                    for i in (meta.get("jury") or {}).get("items", [])}
        meta["intel"] = res
        self.store.update_analysis(aid, meta=meta)
        n = self.store.upsert_reviews(aid, row["repo"], row.get("pr_number"), res["items"], jury_map)
        incidents = {i["id"] for it in res["items"] for i in it["incidents"]}
        self.event(aid, "jury", f"Security risk {res['score']}/100 ({res['level']}); {n} finding(s) in the "
                   f"moderator queue; linked to {len(incidents)} known incident(s)",
                   "warn" if res["score"] >= 35 else "info")
        self.store.audit("system", "security.triage", aid, {"score": res["score"], "findings": n})
        return res

    # ------------------------------------------------------------ AI
    def explain(self, aid: str, *, pr: dict[str, Any] | None = None,
                report: dict[str, Any] | None = None, diff: str | None = None) -> dict[str, Any]:
        row = self.store.get_analysis(aid)
        assert row is not None
        report = report or row.get("report")
        if not report:
            raise ValueError("no report to explain yet")
        if pr is None:
            pr = {"title": row["title"], "author": row["author"], "body": ""}
        if diff is None:
            diff = _diff_for(row, report)
        self.store.update_analysis(aid, step="ai")
        self.event(aid, "ai", "Asking the AI chain for a plain-English explanation "
                   "(the verdict above is final and does not depend on this)")

        def on_attempt(a: ai.Attempt) -> None:
            if a.ok:
                self.event(aid, "ai", f"{a.provider} ({a.model}) answered in {a.seconds:.1f}s", "ok")
            else:
                self.event(aid, "ai", f"{a.provider} key {a.key}: {a.status} - "
                           f"{a.message[:140]}; trying the next one", "warn")

        meta_now = (self.store.get_analysis(aid) or {}).get("meta") or {}
        generated = meta_now.get("generated")
        jury_res = meta_now.get("jury") or {}
        risk = meta_now.get("intel") or {}
        if risk:
            diff = (f"SECURITY RISK SCORE: {risk.get('score')}/100 ({risk.get('level')}). Related real "
                    "incidents: " + ", ".join(sorted({i['title'] for it in risk.get('items', [])
                                                       for i in it.get('incidents', [])}))[:600]
                    + "\n\n" + (diff or ""))
        prompt = ai.build_prompt(report, pr, diff, generated)
        if jury_res.get("items"):
            prompt += "\n\nSECURITY JURY (AI jurors reviewed the C6 findings):\n" + "\n".join(
                f"  * {it['code']} at {it.get('path')}:{it.get('line')}: {it['final']} ({it['decided_by']}) - "
                f"{it.get('reason', '')}" for it in jury_res["items"][:10])
        result = ai.complete(self.store, ai.system_for(report), prompt,
                             on_attempt=on_attempt, max_tokens=1400)
        payload = result.as_dict()
        payload["quality"] = ai.parse_quality(result.text)
        if payload["quality"] is not None:
            payload["text"] = payload["text"].replace(
                "Code quality: N/10", f"Code quality: {payload['quality']:g}/10")
        if not result.ok:
            reason = "AI is turned off in Settings." if not ai.load_config(self.store)["enabled"] \
                else "No AI provider answered. The verdict and evidence are unaffected."
            payload["error"] = reason
            self.event(aid, "ai", reason, "warn")
        self.store.update_analysis(aid, ai=_json(payload))
        return payload


def _blob_base(row: dict[str, Any], report: dict[str, Any]) -> str | None:
    """GitHub permalink base pinned to the analysed commit (None for local repositories)."""
    from irtg.receipts.evidence import blob_url

    if row.get("source") != "github":
        return None
    return blob_url(row.get("repo"), (report.get("subject") or {}).get("head_sha"))


def _json(value: Any) -> str:
    import json

    return json.dumps(value)


def _diff_for(row: dict[str, Any], report: dict[str, Any]) -> str:
    from irtg.vcs import git

    s = report.get("subject", {})
    try:
        return git(["diff", "--no-color", s["merge_base_sha"], s["head_sha"]],
                   s["repo_path"]).stdout.decode("utf-8", "replace")
    except Exception:  # noqa: BLE001 - the explanation can go ahead without a diff
        return ""
