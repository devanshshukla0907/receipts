"""FastAPI application: JSON API under /api, HTML pages everywhere else.

Every page is a thin server-rendered shell; all data comes from the same JSON
API the pages call with `fetch`. That keeps one source of truth, and anything the
UI can do, a script can do too (OpenAPI docs at /docs).

Security for a local, single-user tool:
* bind to 127.0.0.1 by default (see `serve`);
* `Host` header allow-list -> blocks DNS-rebinding attacks from web pages;
* every non-GET API call must carry `X-Receipts: 1`. Browsers cannot add custom
  headers to cross-site form posts, and the custom header makes a cross-site
  `fetch` a CORS preflight that we never approve -> blocks CSRF;
* optional `IRTG_WEB_TOKEN`: when set, every request needs it (cookie set by
  visiting `/?token=...`, or `Authorization: Bearer`). Required for non-local binds.
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import shutil
import subprocess
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import (
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown_it import MarkdownIt
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from irtg.config import get_settings
from irtg.log import get_logger
from irtg.receipts.evidence import blob_url, security_evidence
from irtg.receipts.models import TOOL_VERSION, ReceiptsReport, Verdict
from irtg.receipts.render import COMMENT_MARKER, to_markdown
from irtg.receipts.verdict import RULES
from irtg.web import accounts, ai
from irtg.web.db import WebStore
from irtg.web.github import GitHub, GitHubError, RepoRef, gh_cli_token, parse_target
from irtg.web.jobs import STEPS, JobManager, Paths

log = get_logger(__name__)
HERE = Path(__file__).parent
_MD = MarkdownIt("commonmark", {"html": False, "linkify": False}).enable("table")



# request bodies (module level so FastAPI can resolve the annotations)

class Target(BaseModel):
    target: str = Field(..., max_length=300)


class TokenBody(BaseModel):
    token: str = Field(..., min_length=10, max_length=300)


class NewAnalysis(BaseModel):
    source: Literal["github", "local"] = "github"
    repo: str | None = Field(None, max_length=200)          # owner/name
    pr_number: int | None = Field(None, ge=1)
    path: str | None = Field(None, max_length=500)          # local
    base: str | None = Field(None, max_length=200)
    head: str | None = Field(None, max_length=200)
    mode: Literal["local", "docker", "static"] | None = None


class CommentBody(BaseModel):
    include_ai: bool = False


class RunSettings(BaseModel):
    mode: Literal["local", "docker", "static"] = "local"
    install_from: Literal["base", "head"] = "base"
    install_deps: bool = True
    timeout: int = Field(300, ge=30, le=3600)
    regression_budget: int = Field(300, ge=0, le=3600)
    max_regression_files: int = Field(10, ge=0, le=100)
    parallel: int = Field(1, ge=1, le=4)
    ai_on_complete: bool = True
    gen_tests: bool = True


class ProviderCfg(BaseModel):
    enabled: bool = True
    model: str = Field("", max_length=200)
    base_url: str = Field("", max_length=300)
    region: str = Field("", max_length=40)


class AISettings(BaseModel):
    enabled: bool = True
    order: list[str]
    providers: dict[str, ProviderCfg]


class AIModeBody(BaseModel):
    mode: Literal["platform", "own", "off"]


class UserKeyBody(BaseModel):
    provider: str = Field(..., max_length=20)
    key: str = Field(..., min_length=8, max_length=4000)


class ReviewBody(BaseModel):
    status: Literal["open", "confirmed", "dismissed", "fixed", "accepted_risk"]
    note: str = Field("", max_length=2000)


class DecisionBody(BaseModel):
    decision: Literal["approve", "request_changes", "block"]
    note: str = Field("", max_length=2000)


class KeyBody(BaseModel):
    key: str = Field(..., min_length=8, max_length=4000)
    label: str = Field("", max_length=60)



# ---------------------------------------------------------------------------
# state
# ---------------------------------------------------------------------------


class State:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir
        self.store = WebStore(data_dir / "web.sqlite3")
        self.jobs = JobManager(
            self.store,
            Paths(data_dir=data_dir, repos=data_dir / "web-repos", envs=data_dir / "web-envs"),
            self.github_token,
        )
        self._docker: tuple[float, bool, str] = (0.0, False, "")

    def github_token(self, owner: str | None = None) -> str | None:
        if accounts.config().enabled:      # hosted: always the analysing user's own OAuth token
            login = owner or accounts.CURRENT_USER.get()
            return self.store.user_token(login) if login else None
        rows = self.store.list_secrets(kind="github")
        if rows:
            try:
                return self.store.reveal_secret(rows[-1]["id"])
            except Exception:  # noqa: BLE001
                log.warning("saved GitHub token cannot be decrypted")
        return get_settings().github_token or os.environ.get("GITHUB_TOKEN") or None

    def github_source(self) -> str:
        if self.store.list_secrets(kind="github"):
            return "saved"
        if get_settings().github_token or os.environ.get("GITHUB_TOKEN"):
            return "environment"
        return "none"

    def docker(self) -> tuple[bool, str]:
        ts, ok, msg = self._docker
        if time.time() - ts < 30:
            return ok, msg
        exe = shutil.which("docker")
        if not exe:
            ok, msg = False, "Docker is not installed."
        else:
            try:
                proc = subprocess.run([exe, "info", "--format", "{{.ServerVersion}}"],
                                      capture_output=True, timeout=6, check=False,
                                      stdin=subprocess.DEVNULL)
                ok = proc.returncode == 0
                msg = (f"Docker {proc.stdout.decode().strip()}" if ok
                       else "Docker is installed but the daemon is not running.")
            except (OSError, subprocess.TimeoutExpired):
                ok, msg = False, "Docker did not respond."
        self._docker = (time.time(), ok, msg)
        return ok, msg


def _allowed_hosts() -> list[str]:
    extra = [h.strip() for h in os.environ.get("IRTG_WEB_ALLOWED_HOSTS", "").split(",") if h.strip()]
    return ["127.0.0.1", "localhost", "[::1]", "testserver", *extra]


def create_app(data_dir: Path | None = None) -> FastAPI:
    data_dir = Path(data_dir or get_settings().data_dir).resolve()
    state = State(data_dir)

    @asynccontextmanager
    async def lifespan(_: FastAPI):  # noqa: ANN202
        state.jobs.resume()
        yield
        state.jobs.shutdown()

    app = FastAPI(
        title="Receipts",
        version=TOOL_VERSION,
        summary="Execution evidence for pull requests.",
        lifespan=lifespan,
    )
    app.state.receipts = state
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=_allowed_hosts())
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    web_token = os.environ.get("IRTG_WEB_TOKEN") or ""

    @app.middleware("http")
    async def guard(request: Request, call_next):  # noqa: ANN001, ANN202
        path = request.url.path
        pub = accounts.config()
        accounts.CURRENT_USER.set(None)
        if pub.enabled:
            login = await asyncio.to_thread(state.store.session_user,
                                            request.cookies.get(accounts.SESSION_COOKIE, ""))
            accounts.CURRENT_USER.set(login)
            if not login and not path.startswith(accounts.PUBLIC_PATHS) and path != "/api/status":
                if path.startswith("/api/"):
                    return JSONResponse({"detail": "Sign in with GitHub first."}, 401)
                return RedirectResponse("/login")
            if login and path.startswith(accounts.ADMIN_PATHS) and not accounts.is_admin(login):
                return JSONResponse({"detail": "Only administrators can do this on the hosted service."}, 403)
        if web_token and not path.startswith("/static"):
            supplied = (
                request.cookies.get("receipts_token")
                or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
                or request.query_params.get("token", "")
            )
            if not hmac.compare_digest(supplied, web_token):
                return PlainTextResponse("Unauthorized: open /?token=<IRTG_WEB_TOKEN>", 401)
        if path.startswith("/api/") and request.method not in ("GET", "HEAD", "OPTIONS"):
            if request.headers.get("x-receipts") != "1":
                return JSONResponse({"detail": "missing X-Receipts header"}, 403)
        rid = request.headers.get("x-request-id") or uuid.uuid4().hex[:12]
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-ID"] = rid
        if path.startswith("/api/") and not path.endswith("/stream"):
            ms = (time.perf_counter() - started) * 1000
            try:
                await asyncio.to_thread(state.store.log_request, rid, request.method, path,
                                        response.status_code, ms)
            except Exception:  # noqa: BLE001 - tracking must never break a request
                log.debug("request log failed", exc_info=True)
        if web_token and request.query_params.get("token") == web_token:
            response.set_cookie("receipts_token", web_token, httponly=True, samesite="strict")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' https://avatars.githubusercontent.com data:; "
            "style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'",
        )
        return response

    @app.exception_handler(GitHubError)
    async def github_error(_: Request, exc: GitHubError) -> JSONResponse:
        status = exc.status if exc.status in (401, 403, 404, 422, 429) else 502
        hint = exc.hint
        if exc.status == 401 and accounts.config().enabled:
            hint = "Your GitHub sign-in has expired or was revoked: sign out and sign in with GitHub again."
        return JSONResponse({"detail": str(exc), "hint": hint}, status_code=status)

    # ------------------------------------------------------------------ pages
    # Cache-busting: the static URL changes whenever app.js / app.css change, so browsers
    # never keep showing an old UI after a deploy (the tool version alone rarely changes).
    import hashlib

    asset_version = hashlib.sha256(b"".join(
        (HERE / "static" / f).read_bytes() for f in ("app.js", "app.css", "theme.js"))).hexdigest()[:10]

    def page(name: str, request: Request, **ctx: Any) -> HTMLResponse:
        return templates.TemplateResponse(
            request, f"{name}.html", {"page": name, "version": TOOL_VERSION, "asset_version": asset_version, **ctx}
        )

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def p_home(request: Request) -> HTMLResponse:
        return page("analyze", request)

    @app.get("/repos", response_class=HTMLResponse, include_in_schema=False)
    def p_repos(request: Request) -> HTMLResponse:
        return page("repos", request)

    @app.get("/r/{owner}/{repo}", response_class=HTMLResponse, include_in_schema=False)
    def p_repo(request: Request, owner: str, repo: str) -> HTMLResponse:
        return page("repo", request, owner=owner, repo=repo)

    @app.get("/a/{aid}", response_class=HTMLResponse, include_in_schema=False)
    def p_analysis(request: Request, aid: str) -> HTMLResponse:
        if not state.store.get_analysis(aid):
            raise HTTPException(404, "analysis not found")
        return page("analysis", request, aid=aid, steps=STEPS)

    @app.get("/history", response_class=HTMLResponse, include_in_schema=False)
    def p_history(request: Request) -> HTMLResponse:
        return page("history", request)

    @app.get("/rules", response_class=HTMLResponse, include_in_schema=False)
    def p_rules(request: Request) -> HTMLResponse:
        return page("rules", request, rules=RULES)

    @app.get("/research", response_class=HTMLResponse, include_in_schema=False)
    def p_research(request: Request) -> HTMLResponse:
        return page("research", request)

    @app.get("/security", response_class=HTMLResponse, include_in_schema=False)
    def p_security(request: Request) -> HTMLResponse:
        return page("security", request)

    @app.get("/activity", response_class=HTMLResponse, include_in_schema=False)
    def p_activity(request: Request) -> HTMLResponse:
        return page("activity", request)

    @app.get("/settings", response_class=HTMLResponse, include_in_schema=False)
    def p_settings(request: Request) -> HTMLResponse:
        return page("settings", request)

    @app.get("/healthz", include_in_schema=False)
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": TOOL_VERSION}

    # ------------------------------------------------------------------ status
    @app.get("/api/status", tags=["status"])
    def status() -> dict[str, Any]:
        """What the top bar shows: GitHub, AI, execution mode, docker."""
        docker_ok, docker_msg = state.docker()
        providers = ai.provider_status(state.store)
        cfg = ai.load_config(state.store)
        first = next((p for p in providers if p["enabled"] and p["ready"]), None)
        if accounts.config().enabled:
            login = accounts.CURRENT_USER.get()
            user = state.store.get_user(login) if login else None
            github = {"connected": bool(user), "source": "oauth" if user else "none",
                      "user": user and {"login": user["login"], "name": user["name"],
                                        "avatar_url": user["avatar"]},
                      "device_flow": False, "gh_cli": False}
        else:
            github = None
        return {
            "version": TOOL_VERSION,
            "github": github or {
                "connected": state.github_source() != "none",
                "source": state.github_source(),
                "user": state.store.get_setting("github_user"),
                "device_flow": bool(os.environ.get("IRTG_GITHUB_OAUTH_CLIENT_ID")),
                "gh_cli": bool(shutil.which("gh")),
            },
            "ai": {
                "enabled": cfg["enabled"],
                "primary": first and {"name": first["name"], "label": first["label"],
                                      "model": first["model"]},
                "chain": [p["name"] for p in providers if p["enabled"] and p["ready"]],
            },
            "run": state.jobs.settings(),
            "docker": {"available": docker_ok, "message": docker_msg},
            "stats": state.store.stats(owner=scope()),
            "public": public_info(),
        }

    def scope() -> str | None:
        """Owner filter: the signed-in user in public mode, everything in local mode."""
        return (accounts.CURRENT_USER.get() or "") if accounts.config().enabled else None

    def public_info() -> dict[str, Any] | None:
        pub = accounts.config()
        if not pub.enabled:
            return None
        login = accounts.CURRENT_USER.get()
        user = state.store.get_user(login) if login else None
        return {
            "user": user, "admin": accounts.is_admin(login),
            "quota": user and {
                "analyses_used": state.store.usage_today(login, "analysis"), "analyses_limit": pub.daily_analyses,
                "ai_used": state.store.usage_today(login, "ai_call"), "ai_limit": pub.daily_ai_calls,
                "max_concurrent": pub.max_concurrent},
            "platform_ai": ai.platform_label(state.store),
        }

    # ------------------------------------------------------------------ accounts (public mode)
    @app.get("/login", response_class=HTMLResponse, include_in_schema=False)
    def p_login(request: Request) -> HTMLResponse:
        return page("login", request, public=accounts.config())

    @app.get("/auth/login", include_in_schema=False)
    def auth_login() -> RedirectResponse:
        pub = accounts.config()
        if not (pub.enabled and pub.client_id and pub.client_secret and pub.public_url):
            raise HTTPException(503, "Sign-in is not configured on this server.")
        st = accounts.new_state()
        resp = RedirectResponse(accounts.authorize_url(st))
        resp.set_cookie(accounts.STATE_COOKIE, st, max_age=600, httponly=True, samesite="lax",
                        secure=pub.secure_cookies)
        return resp

    @app.get("/auth/callback", include_in_schema=False)
    def auth_callback(request: Request, code: str = "", state_: str = Query("", alias="state")) -> Response:
        pub = accounts.config()
        expected = request.cookies.get(accounts.STATE_COOKIE, "")
        if not code or not expected or not hmac.compare_digest(expected, state_):
            raise HTTPException(400, "Sign-in expired or was tampered with. Try again.")
        try:
            token = accounts.exchange_code(code)
            prof = accounts.github_profile(token)
        except Exception as exc:  # noqa: BLE001
            log.warning("oauth failed: %s", exc)
            raise HTTPException(502, "GitHub sign-in failed.") from exc
        user = state.store.upsert_user(int(prof["id"]), prof["login"], prof.get("name") or "",
                                       prof.get("avatar_url") or "", token)
        sid = state.store.create_session(user["login"], pub.session_days * 86400)
        state.store.audit(user["login"], "auth.login", user["login"], "GitHub OAuth")
        resp = RedirectResponse("/")
        resp.set_cookie(accounts.SESSION_COOKIE, sid, max_age=pub.session_days * 86400, httponly=True,
                        samesite="lax", secure=pub.secure_cookies)
        resp.delete_cookie(accounts.STATE_COOKIE)
        return resp

    @app.post("/auth/logout", include_in_schema=False)
    def auth_logout(request: Request) -> Response:
        state.store.delete_session(request.cookies.get(accounts.SESSION_COOKIE, ""))
        resp = JSONResponse({"signed_out": True})
        resp.delete_cookie(accounts.SESSION_COOKIE)
        return resp

    @app.get("/api/me", tags=["account"])
    def me() -> dict[str, Any]:
        info = public_info()
        if not info:
            raise HTTPException(404, "accounts are only used in public mode")
        login = accounts.CURRENT_USER.get() or ""
        info["keys"] = [{"id": s["id"], "provider": s["provider"], "masked": s["masked"]}
                        for s in state.store.list_secrets(kind="ai") if s["label"] == f"user:{login}"]
        info["byok_providers"] = [p for p in ai.PROVIDERS if ai.PROVIDERS[p]["needs_key"]]
        return info

    @app.put("/api/me/ai", tags=["account"])
    def me_ai(body: AIModeBody) -> dict[str, Any]:
        login = accounts.CURRENT_USER.get() or ""
        state.store.set_user_ai_mode(login, body.mode)
        state.store.audit(login, "account.ai_mode", login, body.mode)
        return me()

    @app.post("/api/me/keys", tags=["account"], status_code=201)
    def me_add_key(body: UserKeyBody) -> dict[str, Any]:
        if body.provider not in ai.PROVIDERS or not ai.PROVIDERS[body.provider]["needs_key"]:
            raise HTTPException(422, "unknown provider")
        login = accounts.CURRENT_USER.get() or ""
        state.store.add_secret("ai", body.provider, body.key.strip(), label=f"user:{login}")
        state.store.audit(login, "account.key_add", body.provider, "value never logged")
        return me()

    @app.delete("/api/me/keys/{sid}", tags=["account"])
    def me_delete_key(sid: str) -> dict[str, Any]:
        login = accounts.CURRENT_USER.get() or ""
        if not any(s["id"] == sid and s["label"] == f"user:{login}" for s in state.store.list_secrets(kind="ai")):
            raise HTTPException(404, "key not found")
        state.store.delete_secret(sid)
        return me()

    # ------------------------------------------------------------------ github

    @app.post("/api/resolve", tags=["github"])
    def resolve(body: Target) -> dict[str, Any]:
        """Parse whatever the user pasted into owner/repo(/PR)."""
        ref = parse_target(body.target)
        return {"owner": ref.owner, "repo": ref.name, "pr": ref.pr, "full_name": ref.full}

    def gh() -> GitHub:
        return GitHub(state.github_token())

    @app.get("/api/github/repos/{owner}/{repo}", tags=["github"])
    def gh_repo(owner: str, repo: str) -> dict[str, Any]:
        client = gh()
        try:
            data = client.repo(RepoRef(owner, repo))
            data["rate"] = client.rate
            return data
        finally:
            client.close()

    @app.get("/api/github/repos/{owner}/{repo}/pulls", tags=["github"])
    def gh_pulls(
        owner: str, repo: str,
        state_: Literal["open", "closed", "all"] = Query("open", alias="state"),
        page: int = Query(1, ge=1, le=100),
    ) -> dict[str, Any]:
        client = gh()
        try:
            pulls = client.pulls(RepoRef(owner, repo), state=state_, page=page)
            rate = client.rate
        finally:
            client.close()
        latest = state.store.latest_by_pr(f"{owner}/{repo}", owner=scope())
        for p in pulls:
            a = latest.get(p["number"])
            p["analysis"] = a and {
                "id": a["id"], "status": a["status"], "verdict": a["verdict"],
                "stale": a["head_sha"] not in ("", p["head_sha"]),
            }
        return {"pulls": pulls, "page": page, "has_more": len(pulls) == 25, "rate": rate}

    @app.get("/api/github/me/repos", tags=["github"])
    def gh_my_repos(q: str = "", page: int = Query(1, ge=1, le=50)) -> dict[str, Any]:
        client = gh()
        try:
            return {"repos": client.my_repos(page=page, q=q), "page": page}
        finally:
            client.close()


    def _save_github_token(token: str) -> dict[str, Any]:
        client = GitHub(token)
        try:
            user = client.viewer()
        finally:
            client.close()
        state.store.delete_secrets("github")
        state.store.add_secret("github", "github", token, label=user["login"])
        state.store.set_setting("github_user", user)
        state.store.audit(user["login"], "github.connect", user["login"], "token saved (encrypted)")
        return {"connected": True, "user": user}

    @app.post("/api/github/token", tags=["github"])
    def gh_set_token(body: TokenBody) -> dict[str, Any]:
        """Save a personal access token after verifying it with GitHub."""
        return _save_github_token(body.token.strip())

    @app.post("/api/github/import-gh-cli", tags=["github"])
    def gh_import_cli() -> dict[str, Any]:
        """Use the token of a local `gh auth login`."""
        token = gh_cli_token()
        if not token:
            raise HTTPException(404, "GitHub CLI is not installed or not logged in "
                                     "(run `gh auth login` first).")
        return _save_github_token(token)

    @app.delete("/api/github/token", tags=["github"])
    def gh_disconnect() -> dict[str, Any]:
        state.store.delete_secrets("github")
        state.store.set_setting("github_user", None)
        return {"connected": state.github_source() != "none", "source": state.github_source()}

    @app.post("/api/github/device/start", tags=["github"])
    def gh_device_start() -> dict[str, Any]:
        """OAuth device flow (needs IRTG_GITHUB_OAUTH_CLIENT_ID of a GitHub OAuth app)."""
        client_id = os.environ.get("IRTG_GITHUB_OAUTH_CLIENT_ID")
        if not client_id:
            raise HTTPException(400, "Set IRTG_GITHUB_OAUTH_CLIENT_ID to enable Sign in with GitHub.")
        r = httpx.post("https://github.com/login/device/code",
                       data={"client_id": client_id, "scope": "repo read:user"},
                       headers={"Accept": "application/json"}, timeout=15)
        data = r.json()
        if "device_code" not in data:
            raise HTTPException(502, data.get("error_description", "GitHub refused the request"))
        state.store.set_setting("device_code", data["device_code"])
        return {k: data[k] for k in ("user_code", "verification_uri", "interval", "expires_in")}

    @app.post("/api/github/device/poll", tags=["github"])
    def gh_device_poll() -> dict[str, Any]:
        client_id = os.environ.get("IRTG_GITHUB_OAUTH_CLIENT_ID")
        code = state.store.get_setting("device_code")
        if not client_id or not code:
            raise HTTPException(400, "Start the sign-in first.")
        r = httpx.post(
            "https://github.com/login/oauth/access_token",
            data={"client_id": client_id, "device_code": code,
                  "grant_type": "urn:ietf:params:oauth:grant-type:device_code"},
            headers={"Accept": "application/json"}, timeout=15,
        )
        data = r.json()
        if "access_token" in data:
            state.store.set_setting("device_code", None)
            return _save_github_token(data["access_token"])
        return {"connected": False, "pending": data.get("error") in ("authorization_pending",
                                                                       "slow_down"),
                "error": data.get("error_description") or data.get("error")}

    # ------------------------------------------------------------------ analyses

    @app.post("/api/analyses", tags=["analyses"], status_code=201)
    def create_analysis(body: NewAnalysis) -> dict[str, Any]:
        """Queue an analysis. Returns immediately; follow `/api/analyses/{id}/stream`."""
        mode = body.mode or state.jobs.settings()["mode"]
        owner = scope()
        if owner is not None:
            # Public mode: strangers' code only ever runs inside the sandbox, never on the host,
            # and nobody may point the server at its own filesystem.
            pub = accounts.config()
            if body.source != "github":
                raise HTTPException(403, "Only GitHub pull requests can be analysed on the hosted service.")
            if mode == "local":
                mode = "docker"
            if state.store.usage_today(owner, "analysis") >= pub.daily_analyses:
                raise HTTPException(429, f"Daily limit reached ({pub.daily_analyses} analyses per 24 h).")
            if state.store.count_active(owner) >= pub.max_concurrent:
                raise HTTPException(429, f"You already have {pub.max_concurrent} analyses running; "
                                         "wait for one to finish.")
        if mode == "docker" and not state.docker()[0]:
            raise HTTPException(400, state.docker()[1] + " Choose local or static mode.")
        if body.source == "github":
            if not body.repo or not body.pr_number:
                raise HTTPException(422, "repo (owner/name) and pr_number are required")
            ref = parse_target(body.repo)
            aid = state.store.create_analysis(
                source="github", repo=ref.full, pr_number=body.pr_number, mode=mode,
                title=f"{ref.full}#{body.pr_number}",
                url=f"https://github.com/{ref.full}/pull/{body.pr_number}",
                owner=owner or "",
            )
            if owner is not None:
                state.store.add_usage(owner, "analysis")
        else:
            if not body.path or not body.base:
                raise HTTPException(422, "path and base are required for a local analysis")
            path = Path(body.path).expanduser()
            if not (path / ".git").exists():
                raise HTTPException(422, f"{path} is not a git repository")
            head = body.head or "HEAD"
            aid = state.store.create_analysis(
                source="local", repo=str(path.resolve()), mode=mode, base_ref=body.base,
                head_ref=head, title=f"{path.name}: {body.base}..{head}",
            )
        state.store.add_event(aid, "queued", f"Queued ({mode} mode).")
        state.store.audit(moderator(), "analysis.create", aid, {"source": body.source, "repo": body.repo or body.path,
                                                                 "pr": body.pr_number, "mode": mode})
        state.jobs.submit(aid)
        return {"id": aid, "url": f"/a/{aid}"}

    @app.get("/api/analyses", tags=["analyses"])
    def list_analyses(
        verdict: str | None = None, q: str | None = None, repo: str | None = None,
        limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0),
    ) -> dict[str, Any]:
        return {"analyses": state.store.list_analyses(limit=limit, offset=offset,
                                                      verdict=verdict, q=q, repo=repo, owner=scope()),
                "stats": state.store.stats(owner=scope())}

    def _get(aid: str) -> dict[str, Any]:
        row = state.store.get_analysis(aid)
        owner = scope()
        if not row or (owner is not None and row.get("owner") != owner):
            raise HTTPException(404, "analysis not found")
        return row

    @app.get("/api/analyses/{aid}", tags=["analyses"])
    def get_analysis(aid: str) -> dict[str, Any]:
        row = _get(aid)
        if row.get("ai") and row["ai"].get("text"):
            row["ai"]["html"] = _MD.render(row["ai"]["text"])
            if row["ai"].get("quality") is None:
                row["ai"]["quality"] = ai.parse_quality(row["ai"]["text"])
            if row["ai"].get("quality") is not None:
                row["ai"]["text"] = row["ai"]["text"].replace(
                    "Code quality: N/10", f"Code quality: {row['ai']['quality']:g}/10")
            row["ai"]["html"] = _MD.render(row["ai"]["text"])
        if row.get("report"):
            row["verdict_label"] = Verdict(row["report"]["verdict"]).label
            row["security"] = security_of(row)
        row["steps"] = STEPS
        return row

    def blob_base(row: dict[str, Any]) -> str | None:
        if row.get("source") != "github" or not row.get("report"):
            return None
        return blob_url(row["repo"], row["report"]["subject"].get("head_sha"))

    def security_of(row: dict[str, Any]) -> dict[str, Any]:
        """Categorised, code-located security risks: saved at triage time, or computed now
        for analyses made before categories existed (reads the cached clone)."""
        saved = ((row.get("meta") or {}).get("intel") or {}).get("evidence")
        if saved:
            return saved
        try:
            return security_evidence(row["report"], base=blob_base(row))
        except Exception:  # noqa: BLE001 - the page must still load
            log.warning("security evidence failed for %s", row.get("id"), exc_info=True)
            return {"total": 0, "errors": 0, "warnings": 0, "categories": []}

    @app.get("/api/analyses/{aid}/events", tags=["analyses"])
    def get_events(aid: str, after: int = 0) -> dict[str, Any]:
        _get(aid)
        return {"events": state.store.events(aid, after)}

    @app.get("/api/analyses/{aid}/stream", tags=["analyses"])
    async def stream(aid: str, request: Request, after: int = 0) -> StreamingResponse:
        """Server-sent events: `event` messages, then one `end` when the run finishes."""
        _get(aid)

        resume = request.headers.get("last-event-id", "")
        start = max(after, int(resume)) if resume.isdigit() else after

        async def gen():  # noqa: ANN202
            last = start
            idle = 0
            while True:
                if await request.is_disconnected():
                    return
                rows = await asyncio.to_thread(state.store.events, aid, last)
                for ev in rows:
                    last = ev["seq"]
                    yield f"id: {ev['seq']}\nevent: log\ndata: {json.dumps(ev)}\n\n"
                row = await asyncio.to_thread(state.store.get_analysis, aid)
                if row is None:
                    return
                if row["status"] in ("done", "failed", "cancelled") and not rows:
                    yield f"event: end\ndata: {json.dumps({'status': row['status']})}\n\n"
                    return
                idle = 0 if rows else idle + 1
                if idle and idle % 15 == 0:
                    yield ": keep-alive\n\n"
                await asyncio.sleep(1.0)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/analyses/{aid}/cancel", tags=["analyses"])
    def cancel(aid: str) -> dict[str, str]:
        row = _get(aid)
        if row["status"] not in ("queued", "running"):
            raise HTTPException(409, f"analysis is already {row['status']}")
        state.jobs.cancel(aid)
        state.store.add_event(aid, row["step"], "Cancel requested; stopping at the next step.",
                              "warn")
        return {"status": "cancelling"}

    @app.post("/api/analyses/{aid}/rerun", tags=["analyses"], status_code=201)
    def rerun(aid: str) -> dict[str, Any]:
        row = _get(aid)
        if row["source"] == "github":
            return create_analysis(NewAnalysis(source="github", repo=row["repo"],
                                               pr_number=row["pr_number"], mode=row["mode"]))
        return create_analysis(NewAnalysis(source="local", path=row["repo"], base=row["base_ref"],
                                           head=row["head_ref"], mode=row["mode"]))

    @app.post("/api/analyses/{aid}/explain", tags=["analyses"])
    async def explain(aid: str) -> dict[str, Any]:
        """Re-run only the AI explanation (e.g. after adding a key)."""
        row = _get(aid)
        if not row.get("report"):
            raise HTTPException(409, "the analysis has no report yet")
        payload = await asyncio.to_thread(state.jobs.explain, aid)
        if payload.get("text"):
            payload["html"] = _MD.render(payload["text"])
        return payload

    @app.get("/api/analyses/{aid}/markdown", tags=["analyses"], response_class=PlainTextResponse)
    def markdown(aid: str) -> str:
        row = _get(aid)
        if not row.get("report"):
            raise HTTPException(409, "no report yet")
        return to_markdown(ReceiptsReport.model_validate(row["report"]), blob_base=blob_base(row))

    @app.get("/api/analyses/{aid}/report.json", tags=["analyses"])
    def report_json(aid: str) -> Response:
        row = _get(aid)
        if not row.get("report"):
            raise HTTPException(409, "no report yet")
        return Response(json.dumps(row["report"], indent=2), media_type="application/json",
                        headers={"Content-Disposition": f'attachment; filename="receipts-{aid}.json"'})


    @app.get("/api/analyses/{aid}/report.html", tags=["analyses"])
    def report_html(aid: str) -> Response:
        """Self-contained HTML report (verdict, evidence, AI tests, explanation, full log)."""
        from irtg.web.export import report_html as build

        row = _get(aid)
        if row.get("report"):
            row["security"] = security_of(row)
        body = build(row, state.store.events(aid))
        return Response(body, media_type="text/html; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="receipts-{aid}.html"'})

    @app.get("/api/analyses/{aid}/log.txt", tags=["analyses"])
    def log_txt(aid: str) -> Response:
        from irtg.web.export import log_text

        row = _get(aid)
        return Response(log_text(row, state.store.events(aid)), media_type="text/plain; charset=utf-8",
                        headers={"Content-Disposition": f'attachment; filename="receipts-{aid}.log"'})

    @app.post("/api/analyses/{aid}/generate-tests", tags=["analyses"])
    async def generate_tests(aid: str) -> dict[str, Any]:
        """Ask the AI to write tests for the change and run them with and without it."""
        row = _get(aid)
        if not row.get("report"):
            raise HTTPException(409, "the analysis has no report yet")
        if row["mode"] == "static":
            raise HTTPException(409, "static-only mode never runs code")
        return await asyncio.to_thread(state.jobs.generate_tests, aid)

    # ------------------------------------------------------------------ security moderation
    def moderator() -> str:
        if accounts.config().enabled:
            return accounts.CURRENT_USER.get() or "anonymous"
        user = state.store.get_setting("github_user") or {}
        return user.get("login") or "local-maintainer"

    @app.get("/api/security/queue", tags=["security"])
    def security_queue(status: str | None = "open", repo: str | None = None,
                       analysis: str | None = None) -> dict[str, Any]:
        """Findings awaiting a moderator decision, highest risk first."""
        return {"items": state.store.review_queue(status or None, repo, analysis, owner=scope()),
                "stats": state.store.review_stats()}

    @app.post("/api/security/reviews/{rid}", tags=["security"])
    def set_review(rid: int, body: ReviewBody) -> dict[str, Any]:
        owning = state.store.review_analysis_id(rid)
        if not owning:
            raise HTTPException(404, "review not found")
        _get(owning)  # 404 when the finding belongs to someone else's analysis
        row = state.store.set_review(rid, body.status, body.note, moderator())
        if not row:
            raise HTTPException(404, "review not found")
        state.store.audit(moderator(), f"review.{body.status}", f"{row['analysis_id']}#{rid}",
                          {"code": row["code"], "path": row["path"], "note": body.note[:300]})
        return row

    @app.post("/api/analyses/{aid}/security-decision", tags=["security"])
    def pr_decision(aid: str, body: DecisionBody) -> dict[str, Any]:
        """Moderator's overall call on a PR: approve, request changes, or block (all logged)."""
        _get(aid)
        meta = dict(state.store.get_analysis(aid)["meta"] or {})
        meta["decision"] = {"decision": body.decision, "note": body.note[:2000], "by": moderator(),
                            "at": time.time()}
        state.store.update_analysis(aid, meta=meta)
        state.store.audit(moderator(), f"pr.{body.decision}", aid, {"note": body.note[:300]})
        state.store.add_event(aid, "done", f"Moderator {moderator()} decided: {body.decision}"
                              + (f" ({body.note[:120]})" if body.note else ""), "ok")
        return meta["decision"]

    @app.post("/api/analyses/{aid}/triage", tags=["security"])
    async def triage(aid: str) -> dict[str, Any]:
        row = _get(aid)
        if not row.get("report"):
            raise HTTPException(409, "no report yet")
        return await asyncio.to_thread(state.jobs.security_triage, aid)

    @app.get("/api/analyses/{aid}/sarif", tags=["security"])
    def sarif_export(aid: str) -> Response:
        """SARIF 2.1.0 for GitHub code scanning or any SAST dashboard."""
        from irtg.web import intel

        row = _get(aid)
        if not row.get("report"):
            raise HTTPException(409, "no report yet")
        body = intel.sarif(row["report"], (row.get("meta") or {}).get("intel"))
        return Response(json.dumps(body, indent=2), media_type="application/sarif+json",
                        headers={"Content-Disposition": f'attachment; filename="receipts-{aid}.sarif"'})

    @app.post("/api/sandbox/selftest", tags=["security"])
    async def sandbox_selftest() -> dict[str, Any]:
        """Try to escape the sandbox (internet, write source/system, root, docker socket, fork bomb)."""
        from irtg.receipts import sandbox

        ok, msg = sandbox.available()
        if not ok:
            raise HTTPException(400, msg)
        result = await asyncio.to_thread(sandbox.selftest)
        state.store.audit(moderator(), "sandbox.selftest", "sandbox", result)
        return {"docker": msg, "image": sandbox.IMAGE, "checks": result}

    @app.get("/api/security/incidents", tags=["security"])
    def incidents() -> list[dict[str, Any]]:
        from irtg.web.intel import KB

        return KB

    @app.get("/api/audit", tags=["status"])
    def audit(target: str | None = None, limit: int = Query(200, ge=1, le=1000)) -> dict[str, Any]:
        return {"entries": state.store.audit_entries(limit, target)}

    @app.get("/api/requests", tags=["status"])
    def requests_log(limit: int = Query(100, ge=1, le=1000)) -> dict[str, Any]:
        return state.store.request_stats(limit)

    @app.post("/api/analyses/{aid}/jury", tags=["analyses"])
    async def security_jury(aid: str) -> dict[str, Any]:
        """Re-run the security jury on this analysis's C6 findings."""
        row = _get(aid)
        if not row.get("report"):
            raise HTTPException(409, "the analysis has no report yet")
        return await asyncio.to_thread(state.jobs.run_jury, aid)

    @app.get("/api/jury/config", tags=["settings"])
    def jury_config() -> dict[str, Any]:
        from irtg.web import jury

        return jury.config(state.store)

    @app.post("/api/analyses/{aid}/comment", tags=["analyses"])
    def post_comment(aid: str, body: CommentBody) -> dict[str, str]:
        """Post (or update) the report as a comment on the PR. Needs a connected token."""
        row = _get(aid)
        if row["source"] != "github" or not row.get("report"):
            raise HTTPException(409, "only finished GitHub analyses can be posted")
        md = to_markdown(ReceiptsReport.model_validate(row["report"]), blob_base=blob_base(row))
        if body.include_ai and row.get("ai") and row["ai"].get("text"):
            md += ("\n<details><summary>AI explanation (does not affect the verdict)</summary>"
                   f"\n\n{row['ai']['text'][:6000]}\n\n</details>\n")
        owner, name = row["repo"].split("/", 1)
        client = gh()
        try:
            url = client.upsert_comment(RepoRef(owner, name), row["pr_number"], md, COMMENT_MARKER)
        finally:
            client.close()
        state.store.add_event(aid, "done", f"Posted the report to {url}", "ok")
        state.store.audit(moderator(), "github.comment", aid, {"url": url})
        return {"url": url}

    @app.delete("/api/analyses/{aid}", tags=["analyses"])
    def delete(aid: str) -> dict[str, bool]:
        row = _get(aid)
        if row["status"] in ("queued", "running"):
            raise HTTPException(409, "cancel the analysis before deleting it")
        state.store.delete_analysis(aid)
        state.store.audit(moderator(), "analysis.delete", aid, {"repo": row["repo"], "pr": row["pr_number"]})
        return {"deleted": True}

    @app.delete("/api/history", tags=["analyses"])
    def clear_history() -> dict[str, bool]:
        state.store.clear_history()
        return {"cleared": True}

    # ------------------------------------------------------------------ settings
    @app.get("/api/settings", tags=["settings"])
    def get_settings_() -> dict[str, Any]:
        cfg = ai.load_config(state.store)
        return {
            "run": state.jobs.settings(),
            "ai": {"enabled": cfg["enabled"], "providers": ai.provider_status(state.store)},
            "github": {"source": state.github_source(),
                       "user": state.store.get_setting("github_user"),
                       "saved": [{"id": s["id"], "masked": s["masked"], "label": s["label"]}
                                 for s in state.store.list_secrets(kind="github")]},
        }


    @app.put("/api/settings/run", tags=["settings"])
    def put_run(body: RunSettings) -> dict[str, Any]:
        state.store.set_setting("run", body.model_dump())
        state.store.audit(moderator(), "settings.run", "run", body.model_dump())
        return state.jobs.settings()



    @app.put("/api/settings/ai", tags=["settings"])
    def put_ai(body: AISettings) -> dict[str, Any]:
        unknown = (set(body.order) | set(body.providers)) - set(ai.PROVIDERS)
        if unknown:
            raise HTTPException(422, f"unknown providers: {sorted(unknown)}")
        for name, cfg in body.providers.items():
            if cfg.base_url and not cfg.base_url.startswith(("http://", "https://")):
                raise HTTPException(422, f"{name}: base URL must start with http(s)://")
        ai.save_config(state.store, {
            "enabled": body.enabled, "order": body.order,
            "providers": {k: v.model_dump() for k, v in body.providers.items()},
        })
        return {"providers": ai.provider_status(state.store)}


    @app.post("/api/settings/ai/{provider}/keys", tags=["settings"], status_code=201)
    def add_key(provider: str, body: KeyBody) -> dict[str, Any]:
        if provider not in ai.PROVIDERS or not ai.PROVIDERS[provider]["needs_key"]:
            raise HTTPException(404, "unknown provider or provider needs no key")
        sid = state.store.add_secret("ai", provider, body.key.strip(), body.label)
        state.store.audit(moderator(), "ai.key_add", provider, f"key {sid} (value never logged)")
        return {"id": sid, "providers": ai.provider_status(state.store)}

    @app.delete("/api/settings/ai/keys/{sid}", tags=["settings"])
    def delete_key(sid: str) -> dict[str, Any]:
        state.store.delete_secret(sid)
        return {"providers": ai.provider_status(state.store)}

    @app.post("/api/settings/ai/{provider}/test", tags=["settings"])
    async def test_provider(provider: str) -> dict[str, Any]:
        """Send a tiny prompt through every key of one provider."""
        if provider not in ai.PROVIDERS:
            raise HTTPException(404, "unknown provider")
        result = await asyncio.to_thread(
            ai.complete, state.store, "Answer in at most five words.",
            "Say: Receipts connection OK", max_tokens=20, only=provider,
        )
        return result.as_dict()

    @app.post("/api/settings/ai/reset-cooldowns", tags=["settings"])
    def reset_cooldowns() -> dict[str, bool]:
        ai.reset_cooldowns()
        return {"ok": True}

    @app.get("/api/ai/ollama/models", tags=["settings"])
    def ollama_models() -> dict[str, Any]:
        base = ai.load_config(state.store)["providers"]["ollama"]["base_url"]
        models = ai.ollama_models(base)
        return {"models": models, "reachable": bool(models)}

    # ------------------------------------------------------------------ misc
    @app.get("/api/rules", tags=["status"])
    def rules() -> list[dict[str, Any]]:
        return [{"number": r.number, "verdict": r.verdict.value, "label": r.verdict.label,
                 "description": r.description} for r in RULES]

    @app.get("/api/research", tags=["status"])
    def research() -> dict[str, Any]:
        """IRTG benchmark runs (the research engine Receipts is built on)."""
        try:
            from irtg.db import get_store

            store = get_store()
            runs = store.list_runs()[:20]
            out = []
            for run in runs:
                metrics = store.load_metrics(run["run_id"])
                out.append({
                    "run_id": run["run_id"], "dataset": run["dataset"],
                    "n_instances": run["n_instances"], "started_at": run.get("started_at"),
                    "generation_backend": run.get("generation_backend"),
                    "conditions": [{"condition": str(m.condition), "n": m.n_instances,
                                    "fault_revealing_rate": m.fault_revealing_rate,
                                    "n_tests": m.n_tests} for m in metrics],
                })
            return {"runs": out}
        except Exception as exc:  # noqa: BLE001
            return {"runs": [], "error": str(exc)}

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> RedirectResponse:
        return RedirectResponse("/static/favicon.svg")

    return app
