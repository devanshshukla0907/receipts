"""Multi-user ("public") mode: GitHub sign-in, sessions, ownership, quotas.

Off by default: the local single-user app behaves exactly as before. Turn it on
for a hosted deployment with ``IRTG_PUBLIC_MODE=true`` (see docs/DEPLOY.md).

In public mode
* every page except /login and /auth/* needs a signed-in GitHub user;
* every analysis has an owner; users only see and act on their own;
* the GitHub token used for clones/API calls is the signed-in user's OAuth token,
  so private repositories work exactly where that user has access;
* PR code always runs in the sandbox (Docker, ideally with gVisor);
* each user gets daily quotas for analyses and platform AI calls;
* AI is either the platform's models (our keys, metered) or the user's own key;
* admin-only areas (global settings, audit log, request log, sandbox self-test)
  are restricted to the logins in ``IRTG_ADMINS``.
"""

from __future__ import annotations

import os
import secrets as pysecrets
from contextvars import ContextVar
from dataclasses import dataclass
from functools import cache
from urllib.parse import urlencode

import httpx

CURRENT_USER: ContextVar[str | None] = ContextVar("receipts_user", default=None)
SESSION_COOKIE = "receipts_session"
STATE_COOKIE = "receipts_oauth_state"
AI_MODES = ("platform", "own", "off")


def _env_bool(name: str, default: bool = False) -> bool:
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


@dataclass(frozen=True, slots=True)
class PublicConfig:
    enabled: bool
    public_url: str
    client_id: str
    client_secret: str
    admins: frozenset[str]
    daily_analyses: int
    max_concurrent: int
    daily_ai_calls: int
    session_days: int

    @property
    def secure_cookies(self) -> bool:
        return self.public_url.startswith("https://")


@cache
def config() -> PublicConfig:
    return PublicConfig(
        enabled=_env_bool("IRTG_PUBLIC_MODE"),
        public_url=os.environ.get("IRTG_PUBLIC_URL", "").rstrip("/"),
        client_id=os.environ.get("IRTG_GITHUB_OAUTH_CLIENT_ID", ""),
        client_secret=os.environ.get("IRTG_GITHUB_OAUTH_CLIENT_SECRET", ""),
        admins=frozenset(a.strip().lower() for a in os.environ.get("IRTG_ADMINS", "").split(",") if a.strip()),
        daily_analyses=int(os.environ.get("IRTG_DAILY_ANALYSES", "20")),
        max_concurrent=int(os.environ.get("IRTG_MAX_CONCURRENT_PER_USER", "2")),
        daily_ai_calls=int(os.environ.get("IRTG_DAILY_AI_CALLS", "60")),
        session_days=int(os.environ.get("IRTG_SESSION_DAYS", "14")),
    )


def reset_config() -> None:
    config.cache_clear()


def is_admin(login: str | None) -> bool:
    return bool(login) and login.lower() in config().admins


# Paths reachable without signing in (public mode).
PUBLIC_PATHS = ("/login", "/auth/", "/static/", "/healthz", "/favicon.ico")
# API prefixes only admins may use (public mode).
ADMIN_PATHS = ("/api/settings", "/api/audit", "/api/requests", "/api/sandbox", "/api/history",
               "/api/github/token", "/api/github/import-gh-cli", "/api/github/device", "/api/ai/ollama",
               "/api/jury/config", "/activity", "/research")


# ---------------------------------------------------------------- GitHub OAuth (web flow)
def authorize_url(state: str) -> str:
    cfg = config()
    return "https://github.com/login/oauth/authorize?" + urlencode({
        "client_id": cfg.client_id, "redirect_uri": f"{cfg.public_url}/auth/callback",
        "scope": "repo read:user", "state": state, "allow_signup": "true"})


def new_state() -> str:
    return pysecrets.token_urlsafe(24)


def exchange_code(code: str) -> str:
    cfg = config()
    r = httpx.post("https://github.com/login/oauth/access_token", timeout=15,
                   headers={"Accept": "application/json"},
                   data={"client_id": cfg.client_id, "client_secret": cfg.client_secret, "code": code,
                         "redirect_uri": f"{cfg.public_url}/auth/callback"})
    token = r.json().get("access_token") if r.status_code == 200 else None
    if not token:
        raise PermissionError("GitHub did not return an access token")
    return token


def github_profile(token: str) -> dict:
    r = httpx.get("https://api.github.com/user", timeout=15,
                  headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
    r.raise_for_status()
    return r.json()
