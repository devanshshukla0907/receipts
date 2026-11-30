"""Security jury with cloud (Gemini) jurors: used when no local Ollama models exist."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from irtg.web import accounts, ai, jury
from irtg.web.db import WebStore


def _finding(code: str, line: int) -> dict:
    detail = {"text": f"line {line}", "confidence": "MEDIUM", "layer": "code", "level": "MEDIUM"}
    return {"code": code, "severity": "warning", "message": f"{code} message", "path": "app.py",
            "line": line, "detail": json.dumps(detail)}


REPORT = {"subject": {"repo_path": ".", "head_sha": "HEAD"},
          "checks": [{"check_id": "C6", "findings": [_finding("C6.B101", 1), _finding("C6.B102", 2)]}]}


@pytest.fixture()
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> WebStore:
    monkeypatch.delenv("IRTG_PUBLIC_MODE", raising=False)
    monkeypatch.delenv("IRTG_GEMINI_API_KEY", raising=False)
    accounts.reset_config()
    monkeypatch.setattr(ai, "ollama_models", lambda *_a, **_k: [])
    monkeypatch.setattr(jury, "_context", lambda report, item: item["text"])
    return WebStore(tmp_path / "w.sqlite3")


def _answers(per_model: dict[str, list[str]]):
    def fake(provider, cfg, key, system, prompt, max_tokens, timeout, **_kw):  # noqa: ANN001, ANN202
        verdicts = per_model[cfg["model"]]
        return json.dumps([{"id": i + 1, "verdict": v, "severity": "medium", "reason": f"{cfg['model']} says {v}"}
                           for i, v in enumerate(verdicts)])
    return fake


def test_no_key_and_no_ollama_means_no_jurors(store: WebStore) -> None:
    cfg = jury.config(store)
    assert cfg["jurors"] == [] and cfg["foreman"] is None
    res = jury.deliberate(store, REPORT)
    assert {i["final"] for i in res["items"]} == {"unreviewed"}


def test_two_different_cloud_jurors_and_foreman_breaks_tie(store: WebStore, monkeypatch: pytest.MonkeyPatch) -> None:
    store.add_secret("ai", "gemini", "test-key-12345", label="admin")
    cfg = jury.config(store)
    assert cfg["mode"] == "cloud"
    assert len(set(cfg["jurors"])) == 2 and cfg["foreman"] not in cfg["jurors"]
    a, b = (m.removeprefix("gemini:") for m in cfg["jurors"])
    foreman = cfg["foreman"].removeprefix("gemini:")
    # finding 1: both agree; finding 2: jurors disagree, foreman says false_positive
    monkeypatch.setattr(ai, "_call", _answers({a: ["real", "real"], b: ["real", "false_positive"],
                                               foreman: ["false_positive"]}))
    res = jury.deliberate(store, REPORT)
    first, second = res["items"]
    assert (first["final"], first["decided_by"]) == ("real", "jury")
    assert (second["final"], second["decided_by"]) == ("false_positive", "foreman")
    assert [v["model"] for v in second["votes"]] == [*cfg["jurors"], cfg["foreman"]]
    assert [row["role"] for row in res["ledger"]] == ["juror", "juror", "foreman"]
    assert res["cost"]["calls"] == 3


def test_named_call_never_substitutes_another_model(store: WebStore, monkeypatch: pytest.MonkeyPatch) -> None:
    store.add_secret("ai", "gemini", "test-key-12345", label="admin")
    seen: list[bool] = []

    def fake(provider, cfg, key, system, prompt, max_tokens, timeout, *, allow_fallback=True):  # noqa: ANN001, ANN202
        seen.append(allow_fallback)
        return "[]"

    monkeypatch.setattr(ai, "_call", fake)
    ai.call_named(store, "gemini", "gemini-3.5-flash", "s", "p")
    assert seen == [False]
