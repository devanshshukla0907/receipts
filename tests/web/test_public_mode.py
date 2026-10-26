"""Hosted ("public") mode: sign-in guard, per-user isolation, quotas, AI routing, admin areas."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from irtg.web import accounts, ai
from irtg.web.app import create_app
from irtg.web.db import WebStore

H = {"X-Receipts": "1"}


@pytest.fixture()
def public_env(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("IRTG_PUBLIC_MODE", "true")
    monkeypatch.setenv("IRTG_PUBLIC_URL", "https://receipts.test")
    monkeypatch.setenv("IRTG_GITHUB_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("IRTG_GITHUB_OAUTH_CLIENT_SECRET", "csecret")
    monkeypatch.setenv("IRTG_ADMINS", "boss")
    monkeypatch.setenv("IRTG_DAILY_ANALYSES", "2")
    monkeypatch.setenv("IRTG_MAX_CONCURRENT_PER_USER", "5")
    monkeypatch.setenv("IRTG_DAILY_AI_CALLS", "1")
    for env in ("IRTG_GEMINI_API_KEY", "IRTG_GROQ_API_KEY", "IRTG_BEDROCK_API_KEY",
                "IRTG_OPENAI_API_KEY", "IRTG_PLATFORM_OLLAMA_URL"):
        monkeypatch.delenv(env, raising=False)
    accounts.reset_config()
    ai.reset_cooldowns()
    yield
    accounts.reset_config()


@pytest.fixture()
def app(public_env, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    application = create_app(tmp_path / "data")
    state = application.state.receipts
    monkeypatch.setattr(state.jobs, "submit", lambda aid: None)       # never run real jobs
    monkeypatch.setattr(state, "docker", lambda: (True, "ok"))
    return application


def sign_in(app, login: str) -> TestClient:
    store: WebStore = app.state.receipts.store
    store.upsert_user(abs(hash(login)) % 10**8, login, login.title(), "", f"gho_{login}")
    sid = store.create_session(login, 3600)
    c = TestClient(app, base_url="https://receipts.test")
    c.cookies.set(accounts.SESSION_COOKIE, sid)
    return c


def new_pr(c: TestClient, pr: int = 1):
    return c.post("/api/analyses", headers=H, json={"source": "github", "repo": "acme/app", "pr_number": pr})


@pytest.fixture(autouse=True)
def _allow_test_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("IRTG_WEB_ALLOWED_HOSTS", "receipts.test")


# ------------------------------------------------------------------ sign-in guard
def test_anonymous_is_sent_to_login(app) -> None:
    c = TestClient(app, base_url="https://receipts.test")
    assert c.get("/api/analyses").status_code == 401
    r = c.get("/", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/login"
    assert c.get("/login").status_code == 200
    assert c.get("/api/status").json()["public"]["user"] is None


def test_oauth_redirect_sets_state(app) -> None:
    c = TestClient(app, base_url="https://receipts.test")
    r = c.get("/auth/login", follow_redirects=False)
    assert r.headers["location"].startswith("https://github.com/login/oauth/authorize?")
    assert accounts.STATE_COOKIE in r.headers["set-cookie"]


def test_callback_rejects_bad_state(app) -> None:
    c = TestClient(app, base_url="https://receipts.test")
    assert c.get("/auth/callback?code=x&state=forged").status_code == 400


# ------------------------------------------------------------------ isolation
def test_users_only_see_their_own_analyses(app) -> None:
    alice, bob = sign_in(app, "alice"), sign_in(app, "bob")
    aid = new_pr(alice).json()["id"]
    assert alice.get(f"/api/analyses/{aid}").status_code == 200
    assert bob.get(f"/api/analyses/{aid}").status_code == 404
    assert bob.delete(f"/api/analyses/{aid}", headers=H).status_code == 404
    assert [a["id"] for a in alice.get("/api/analyses").json()["analyses"]] == [aid]
    assert bob.get("/api/analyses").json()["analyses"] == []


def test_public_mode_forces_sandbox_and_rejects_local_paths(app) -> None:
    alice = sign_in(app, "alice")
    r = alice.post("/api/analyses", headers=H, json={"source": "github", "repo": "acme/app",
                                                     "pr_number": 1, "mode": "local"})
    assert r.status_code == 201
    assert app.state.receipts.store.get_analysis(r.json()["id"])["mode"] == "docker"
    r = alice.post("/api/analyses", headers=H, json={"source": "local", "path": ".", "base": "main"})
    assert r.status_code == 403


def test_daily_quota(app) -> None:
    alice = sign_in(app, "alice")
    assert new_pr(alice, 1).status_code == 201
    assert new_pr(alice, 2).status_code == 201
    assert new_pr(alice, 3).status_code == 429
    assert new_pr(sign_in(app, "bob"), 1).status_code == 201     # quotas are per user


# ------------------------------------------------------------------ admin areas
def test_admin_paths(app) -> None:
    alice, boss = sign_in(app, "alice"), sign_in(app, "boss")
    assert alice.get("/api/settings").status_code == 403
    assert alice.get("/api/audit").status_code == 403
    assert alice.delete("/api/history", headers=H).status_code == 403
    assert boss.get("/api/settings").status_code == 200
    assert alice.get("/api/me").json()["admin"] is False
    assert boss.get("/api/me").json()["admin"] is True


# ------------------------------------------------------------------ AI routing
def test_ai_mode_and_own_keys(app, monkeypatch: pytest.MonkeyPatch) -> None:
    store: WebStore = app.state.receipts.store
    alice = sign_in(app, "alice")
    store.add_secret("ai", "gemini", "platform-key-123", label="admin")
    alice.post("/api/me/keys", headers=H, json={"provider": "gemini", "key": "alice-key-456"})
    assert len(alice.get("/api/me").json()["keys"]) == 1
    assert sign_in(app, "bob").get("/api/me").json()["keys"] == []      # not visible to others

    used: list[str | None] = []

    def fake_call(provider, cfg, key, system, prompt, max_tokens, timeout):  # noqa: ANN001, ANN202
        used.append(key)
        return "ok"

    monkeypatch.setattr(ai, "_call", fake_call)
    token = accounts.CURRENT_USER.set("alice")
    try:
        # platform mode: our key, metered (limit 1/day in this test)
        assert ai.complete(store, "s", "p").ok
        assert used[-1] == "platform-key-123"
        assert not ai.complete(store, "s", "p").ok          # quota exhausted
        # own mode: only alice's key, no platform quota
        store.set_user_ai_mode("alice", "own")
        assert ai.complete(store, "s", "p").ok
        assert used[-1] == "alice-key-456"
        # off
        store.set_user_ai_mode("alice", "off")
        assert not ai.complete(store, "s", "p").ok
    finally:
        accounts.CURRENT_USER.reset(token)


def test_local_mode_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("IRTG_PUBLIC_MODE", raising=False)
    accounts.reset_config()
    with TestClient(create_app(tmp_path / "d")) as c:
        assert c.get("/api/analyses").status_code == 200
        assert c.get("/api/status").json()["public"] is None
