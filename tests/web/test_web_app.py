"""Web app: security middleware, secrets, AI fallback, and a full analysis via the API."""

from __future__ import annotations

import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from irtg.web import ai
from irtg.web.app import create_app
from irtg.web.db import WebStore
from irtg.web.github import GitHubError, parse_target

H = {"X-Receipts": "1"}


@pytest.fixture()
def client(tmp_path: Path):
    app = create_app(tmp_path / "data")
    with TestClient(app) as c:
        yield c


# ------------------------------------------------------------------ pages + security
@pytest.mark.parametrize("path", ["/", "/repos", "/history", "/rules", "/research", "/settings",
                                  "/security", "/activity", "/api/security/queue", "/api/audit",
                                  "/api/requests", "/api/security/incidents",
                                  "/r/pallets/click", "/healthz", "/docs"])
def test_pages_render(client: TestClient, path: str) -> None:
    r = client.get(path)
    assert r.status_code == 200, r.text[:300]


def test_security_headers(client: TestClient) -> None:
    r = client.get("/")
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-frame-options"] == "DENY"


def test_state_changes_need_custom_header(client: TestClient) -> None:
    r = client.post("/api/resolve", json={"target": "pallets/click"})
    assert r.status_code == 403
    assert client.post("/api/resolve", json={"target": "pallets/click"}, headers=H).status_code == 200


def test_unknown_host_is_rejected(client: TestClient) -> None:
    assert client.get("/", headers={"host": "evil.example"}).status_code == 400


def test_unknown_analysis_is_404(client: TestClient) -> None:
    assert client.get("/a/nope").status_code == 404
    assert client.get("/api/analyses/nope").status_code == 404


# ------------------------------------------------------------------ target parsing
@pytest.mark.parametrize(
    ("text", "full", "pr"),
    [
        ("pallets/click", "pallets/click", None),
        ("pallets/click#12", "pallets/click", 12),
        ("https://github.com/pallets/click/pull/2800", "pallets/click", 2800),
        ("https://github.com/pallets/click/pull/2800/files", "pallets/click", 2800),
        ("https://github.com/psf/requests.git", "psf/requests", None),
        ("github.com/a-b/c.d/", "a-b/c.d", None),
    ],
)
def test_parse_target(text: str, full: str, pr: int | None) -> None:
    ref = parse_target(text)
    assert (ref.full, ref.pr) == (full, pr)


@pytest.mark.parametrize("text", ["", "click", "https://gitlab.com/a/b", "a/b c"])
def test_parse_target_rejects(text: str) -> None:
    with pytest.raises(GitHubError):
        parse_target(text)


# ------------------------------------------------------------------ secrets
def test_keys_are_encrypted_and_never_returned(client: TestClient, tmp_path: Path) -> None:
    secret = "AIzaSy-test-key-1234567890-ABCD"
    r = client.post("/api/settings/ai/gemini/keys", json={"key": secret}, headers=H)
    assert r.status_code == 201
    body = client.get("/api/settings").text
    assert secret not in body and "ABCD" in body          # masked tail only
    raw = (tmp_path / "data" / "web.sqlite3").read_bytes()
    assert secret.encode() not in raw                    # encrypted at rest


def test_keyless_provider_rejects_keys(client: TestClient) -> None:
    r = client.post("/api/settings/ai/ollama/keys", json={"key": "x" * 20}, headers=H)
    assert r.status_code == 404


# ------------------------------------------------------------------ AI fallback chain
def test_fallback_moves_past_rate_limit_and_bad_key(tmp_path: Path, monkeypatch) -> None:
    store = WebStore(tmp_path / "w.sqlite3")
    ai.reset_cooldowns()
    for name in ("bedrock", "groq", "openai", "gemini"):
        monkeypatch.delenv(ai.PROVIDERS[name]["env"], raising=False)
    monkeypatch.setattr("irtg.config.get_settings", lambda: type("S", (), {
        "bedrock_api_key": None, "groq_api_key": None})())
    store.add_secret("ai", "gemini", "gemini-key-one-1111")
    store.add_secret("ai", "gemini", "gemini-key-two-2222")
    store.add_secret("ai", "groq", "groq-key-3333-abcd")
    ai.save_config(store, {"enabled": True, "order": ["ollama", "gemini", "groq"],
                           "providers": {"ollama": {"enabled": True}}})

    calls: list[tuple[str, str | None]] = []

    def fake(provider, cfg, key, system, prompt, max_tokens, timeout):  # noqa: ANN001
        calls.append((provider, key))
        if provider == "ollama":
            raise ai._Fail("unreachable", "connection refused", "key")
        if key == "gemini-key-one-1111":
            raise ai._Fail("429", "Too many tokens per day", "key")
        if key == "gemini-key-two-2222":
            raise ai._Fail("401", "invalid key", "bad_key")
        return "### In one line\nfine"

    monkeypatch.setattr(ai, "_call", fake)
    result = ai.complete(store, "sys", "prompt")
    assert result.ok and result.provider == "groq"
    assert [a.status for a in result.attempts] == ["unreachable", "429", "401", "ok"]
    # Cooled-down keys are skipped on the next call without being called again.
    calls.clear()
    again = ai.complete(store, "sys", "prompt")
    assert again.provider == "groq"
    assert ("gemini", "gemini-key-one-1111") not in calls
    assert [a.status for a in again.attempts][1:3] == ["cooldown", "cooldown"]
    ai.reset_cooldowns()


def test_ai_disabled_returns_nothing(tmp_path: Path) -> None:
    store = WebStore(tmp_path / "w.sqlite3")
    ai.save_config(store, {"enabled": False, "order": [], "providers": {}})
    assert not ai.complete(store, "s", "p").ok


# ------------------------------------------------------------------ end to end
@pytest.mark.slow
def test_local_analysis_end_to_end(client: TestClient, tmp_path: Path) -> None:
    from irtg.receipts.demo import build

    repo = build(tmp_path / "calc")
    client.put("/api/settings/ai", headers=H,
               json={"enabled": False, "order": ai.DEFAULT_ORDER, "providers": {}})
    r = client.post("/api/analyses", headers=H,
                    json={"source": "local", "path": str(repo), "base": "main", "head": "genuine"})
    assert r.status_code == 201, r.text
    aid = r.json()["id"]
    deadline = time.time() + 240
    row = {}
    while time.time() < deadline:
        row = client.get(f"/api/analyses/{aid}").json()
        if row["status"] in ("done", "failed", "cancelled"):
            break
        time.sleep(1)
    assert row["status"] == "done", row.get("error")
    assert row["verdict"] == "verified"
    steps = {e["step"] for e in client.get(f"/api/analyses/{aid}/events").json()["events"]}
    assert {"diff", "static", "gate", "regression", "verdict", "done"} <= steps
    md = client.get(f"/api/analyses/{aid}/markdown").text
    assert md.startswith("<!-- receipts-report -->")
    assert client.get(f"/api/analyses/{aid}/report.json").json()["verdict"] == "verified"
    # history + stats
    assert client.get("/api/analyses?verdict=verified").json()["analyses"][0]["id"] == aid
    assert client.delete(f"/api/analyses/{aid}", headers=H).json() == {"deleted": True}
