"""AI explanations with an ordered provider chain and per-key fallback.

The AI never decides anything. Receipts' verdict is computed by fixed rules
from executed tests *before* any model is called; the model only turns that
evidence into plain English and, for Unproven PRs, sketches a test that would
prove the fix. If every provider fails, the analysis still completes.

Chain semantics
---------------
Providers are tried in the configured order. Inside a provider each key is tried
in turn (keys saved in Settings first, then the environment variable). Failures
are classified:

* ``429``, ``5xx``, timeouts, connection errors -> the key cools down (60 s, or
  1 h when the message says the *daily* quota is gone) and we move on;
* ``401`` / ``403`` -> the key is marked bad until it is replaced;
* ``400`` / ``404`` (bad model name, bad request) -> the provider is skipped for
  this call, its keys are fine.

Every attempt is returned in ``attempts`` so the UI can show exactly what
happened ("bedrock key ••••Ab12: 429 daily quota -> ollama: ok in 3.1 s").

Default order is local first: Ollama costs nothing, needs no key, and keeps the
PR's code on this machine. Cloud providers are fallbacks the user opts into by
adding a key.
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from irtg.log import get_logger
from irtg.web.db import WebStore

log = get_logger(__name__)

PROVIDERS: dict[str, dict[str, Any]] = {
    "ollama": {
        "label": "Ollama (local)",
        "needs_key": False,
        "model": "qwen2.5:7b-instruct-q4_K_M",
        "base_url": "http://127.0.0.1:11434",
        "env": None,
        "help": "Free, runs on this machine. Install from ollama.com, then `ollama pull <model>`.",
    },
    "gemini": {
        "label": "Google Gemini",
        "needs_key": True,
        "model": "gemini-flash-lite-latest",
        "base_url": "https://generativelanguage.googleapis.com",
        "env": "IRTG_GEMINI_API_KEY",
        "help": "Free tier available. Get a key at aistudio.google.com/apikey.",
    },
    "bedrock": {
        "label": "AWS Bedrock",
        "needs_key": True,
        "model": "us.meta.llama3-3-70b-instruct-v1:0",
        "base_url": "",
        "region": "us-east-1",
        "env": "IRTG_BEDROCK_API_KEY",
        "help": "Bedrock API key (bearer token). Region is configurable.",
    },
    "groq": {
        "label": "Groq",
        "needs_key": True,
        "model": "llama-3.3-70b-versatile",
        "base_url": "https://api.groq.com/openai/v1",
        "env": "IRTG_GROQ_API_KEY",
        "help": "Fast hosted Llama. Keys at console.groq.com/keys.",
    },
    "openai": {
        "label": "OpenAI-compatible",
        "needs_key": True,
        "model": "gpt-4o-mini",
        "base_url": "https://api.openai.com/v1",
        "env": "IRTG_OPENAI_API_KEY",
        "help": "Any /chat/completions API: OpenAI, OpenRouter, Together, LM Studio, vLLM.",
    },
}
DEFAULT_ORDER = ["ollama", "gemini", "bedrock", "groq", "openai"]


@dataclass(slots=True)
class Attempt:
    provider: str
    key: str               # masked, or "-" when keyless
    model: str
    ok: bool
    status: str            # "ok", "429", "timeout", ...
    message: str
    seconds: float

    def as_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider, "key": self.key, "model": self.model, "ok": self.ok,
            "status": self.status, "message": self.message[:300], "seconds": round(self.seconds, 2),
        }


@dataclass(slots=True)
class AIResult:
    text: str = ""
    provider: str | None = None
    model: str | None = None
    attempts: list[Attempt] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.text)

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "text": self.text, "provider": self.provider, "model": self.model,
            "attempts": [a.as_dict() for a in self.attempts], "created_at": time.time(),
        }


class _Fail(Exception):
    def __init__(self, status: str, message: str, scope: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.scope = scope       # "key" (cool down this key) | "bad_key" | "provider"


# key id -> unix time until which it must not be used
_COOLDOWN: dict[str, float] = {}
_COOL_LOCK = threading.Lock()


def _cooling(key_id: str) -> float:
    with _COOL_LOCK:
        return max(0.0, _COOLDOWN.get(key_id, 0.0) - time.time())


def _cool(key_id: str, seconds: float) -> None:
    with _COOL_LOCK:
        _COOLDOWN[key_id] = time.time() + seconds


def reset_cooldowns() -> None:
    with _COOL_LOCK:
        _COOLDOWN.clear()


# ---------------------------------------------------------------------------
# configuration
# ---------------------------------------------------------------------------


def load_config(store: WebStore) -> dict[str, Any]:
    saved = store.get_setting("ai", {}) or {}
    order = [p for p in saved.get("order", DEFAULT_ORDER) if p in PROVIDERS]
    order += [p for p in DEFAULT_ORDER if p not in order]
    providers: dict[str, dict[str, Any]] = {}
    for name, spec in PROVIDERS.items():
        cfg = dict(saved.get("providers", {}).get(name, {}))
        providers[name] = {
            "enabled": cfg.get("enabled", True),
            "model": cfg.get("model") or spec["model"],
            "base_url": cfg.get("base_url") or spec["base_url"],
            "region": cfg.get("region") or spec.get("region", ""),
        }
    return {"enabled": saved.get("enabled", True), "order": order, "providers": providers}


def save_config(store: WebStore, config: dict[str, Any]) -> None:
    store.set_setting("ai", config)


USER_KEY_PREFIX = "user:"
GEMINI_FALLBACK_MODEL = "gemini-flash-lite-latest"


def route(store: WebStore) -> tuple[str | None, str]:
    """(login, AI mode) of the current request/job in public mode; (None, "local") otherwise.

    Modes: ``platform`` = our keys (metered by a daily quota), ``own`` = only the
    user's own keys, ``off`` = no AI. Local single-user mode keeps the old behaviour.
    """
    from irtg.web import accounts

    if not accounts.config().enabled:
        return None, "local"
    login = accounts.CURRENT_USER.get()
    if not login:
        return None, "off"
    user = store.get_user(login) or {}
    mode = user.get("ai_mode") or "platform"
    return login, mode if mode in accounts.AI_MODES else "platform"


def platform_label(store: WebStore) -> str:
    """Human description of the models the platform pays for (shown on the Account page)."""
    cfg = load_config(store)
    names = [PROVIDERS[p]["label"] for p in cfg["order"]
             if cfg["providers"][p]["enabled"] and p != "ollama"
             and keys_for(store, p, mode="platform")]
    if _platform_ollama_url():
        names.append(f"Ollama ({cfg['providers']['ollama']['model']}, on our server)")
    return ", ".join(names) or "none configured"


def _platform_ollama_url() -> str:
    return os.environ.get("IRTG_PLATFORM_OLLAMA_URL", "").strip()


def keys_for(store: WebStore, provider: str, *, login: str | None = None,
             mode: str = "local") -> list[tuple[str, str, str]]:
    """(key id, masked, plaintext) for a provider: saved keys, then the env var.

    ``mode="own"`` keeps only ``login``'s personal keys; ``mode="platform"`` keeps
    only platform keys (env + admin-saved), never another user's key.
    """
    out: list[tuple[str, str, str]] = []
    for row in store.list_secrets(kind="ai", provider=provider):
        label = row.get("label") or ""
        if mode == "own" and label != f"{USER_KEY_PREFIX}{login}":
            continue
        if mode in ("platform", "local") and label.startswith(USER_KEY_PREFIX):
            continue
        try:
            value = store.reveal_secret(row["id"])
        except Exception as exc:  # noqa: BLE001 - undecryptable secret: skip it, keep going
            log.warning("cannot decrypt %s key %s: %s", provider, row["id"], exc)
            continue
        if value:
            out.append((row["id"], row["masked"], value))
    if mode == "own":
        return out
    env = PROVIDERS[provider]["env"]
    value = os.environ.get(env) if env else None
    if not value and provider == "bedrock":
        from irtg.config import get_settings

        value = get_settings().bedrock_api_key
    if not value and provider == "groq":
        from irtg.config import get_settings

        value = get_settings().groq_api_key
    if value:
        out.append((f"env:{env}", f"env ••••{value[-4:]}", value))
    return out


def provider_status(store: WebStore) -> list[dict[str, Any]]:
    cfg = load_config(store)
    rows = []
    for name in cfg["order"]:
        spec = PROVIDERS[name]
        keys = keys_for(store, name) if spec["needs_key"] else []
        rows.append(
            {
                "name": name,
                "label": spec["label"],
                "help": spec["help"],
                "needs_key": spec["needs_key"],
                **cfg["providers"][name],
                "keys": [
                    {"id": kid, "masked": masked, "cooldown": round(_cooling(kid)),
                     "env": kid.startswith("env:")}
                    for kid, masked, _ in keys
                ],
                "ready": (not spec["needs_key"]) or bool(keys),
            }
        )
    return rows


# ---------------------------------------------------------------------------
# provider calls
# ---------------------------------------------------------------------------


def _classify(resp: httpx.Response) -> _Fail:
    text = resp.text[:400]
    lowered = text.lower()
    code = resp.status_code
    if code == 429 or "quota" in lowered or "rate limit" in lowered:
        return _Fail("429", text, "key")
    if code in (401, 403):
        return _Fail(str(code), text, "bad_key")
    if code >= 500:
        return _Fail(str(code), text, "key")
    return _Fail(str(code), text, "provider")


def _post(url: str, *, headers: dict[str, str], body: dict[str, Any], timeout: float) -> Any:
    try:
        resp = httpx.post(url, headers=headers, json=body, timeout=timeout)
    except httpx.TimeoutException as exc:
        raise _Fail("timeout", f"no answer within {timeout:.0f}s", "key") from exc
    except httpx.HTTPError as exc:
        raise _Fail("unreachable", str(exc), "key") from exc
    if resp.status_code >= 400:
        raise _classify(resp)
    try:
        return resp.json()
    except ValueError as exc:
        raise _Fail("bad_json", resp.text[:200], "provider") from exc


def _call(provider: str, cfg: dict[str, Any], key: str | None, system: str, prompt: str,
          max_tokens: int, timeout: float, *, allow_fallback: bool = True) -> str:
    from irtg.receipts.security.secrets import redact

    prompt = redact(prompt)        # no secret from the PR ever leaves for an LLM provider
    model = cfg["model"]
    if provider == "ollama":
        data = _post(
            f"{cfg['base_url'].rstrip('/')}/api/chat",
            headers={},
            body={
                "model": model, "stream": False,
                "options": {"num_predict": max_tokens, "temperature": 0.2, "num_ctx": 8192},
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": prompt}],
            },
            timeout=timeout,
        )
        return (data.get("message") or {}).get("content", "")
    if provider == "gemini":
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"maxOutputTokens": max_tokens, "temperature": 0.2},
        }
        url = f"{cfg['base_url'].rstrip('/')}/v1beta/models/{{}}:generateContent"
        headers = {"x-goog-api-key": key or ""}
        try:
            data = _post(url.format(model), headers=headers, body=body, timeout=timeout)
        except _Fail as fail:
            # Flash is often "experiencing high demand" (503) or retired for new keys (404):
            # the same key usually still works on the lighter model.
            if (not allow_fallback or fail.status not in ("503", "404", "400", "timeout")
                    or model == GEMINI_FALLBACK_MODEL):
                raise
            data = _post(url.format(GEMINI_FALLBACK_MODEL), headers=headers, body=body, timeout=timeout)
        parts = ((data.get("candidates") or [{}])[0].get("content") or {}).get("parts") or []
        return "".join(p.get("text", "") for p in parts)
    if provider == "bedrock":
        region = cfg.get("region") or "us-east-1"
        data = _post(
            f"https://bedrock-runtime.{region}.amazonaws.com/model/{model}/converse",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            body={
                "system": [{"text": system}],
                "messages": [{"role": "user", "content": [{"text": prompt}]}],
                "inferenceConfig": {"maxTokens": max_tokens, "temperature": 0.2},
            },
            timeout=timeout,
        )
        content = ((data.get("output") or {}).get("message") or {}).get("content") or []
        return "".join(c.get("text", "") for c in content)
    # groq + openai-compatible
    data = _post(
        f"{cfg['base_url'].rstrip('/')}/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        body={
            "model": model, "max_tokens": max_tokens, "temperature": 0.2,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": prompt}],
        },
        timeout=timeout,
    )
    return ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""


def juror_key(store: WebStore, provider: str) -> str | None:
    """A key that the current user may spend on a *named* cloud model (used by the jury).

    Follows the same routing as `complete`: ``off`` gives nothing, ``own`` only the user's
    key, ``platform`` our key (counted against the daily AI limit), local mode any key.
    """
    login, mode = route(store)
    if mode == "off":
        return None
    if mode == "platform" and login:
        from irtg.web import accounts

        if store.usage_today(login, "ai_call") >= accounts.config().daily_ai_calls:
            return None
    keys = keys_for(store, provider, login=login, mode=mode)
    return keys[0][2] if keys else None


def call_named(store: WebStore, provider: str, model: str, system: str, prompt: str, *,
               max_tokens: int = 700, timeout: float = 90.0) -> str:
    """One call to exactly this model, no silent substitution; metered like `complete`."""
    key = juror_key(store, provider)
    if not key:
        raise _Fail("no_key", f"no usable {provider} key (or daily AI limit reached)", "provider")
    cfg = {**load_config(store)["providers"][provider], "model": model}
    text = _call(provider, cfg, key, system, prompt, max_tokens, timeout, allow_fallback=False)
    login, mode = route(store)
    if mode == "platform" and login:
        store.add_usage(login, "ai_call")
    return text


def complete(
    store: WebStore,
    system: str,
    prompt: str,
    *,
    max_tokens: int = 900,
    only: str | None = None,
    on_attempt: Any = None,
) -> AIResult:
    """Run the chain. `only` restricts it to one provider (the Settings "Test" button)."""
    cfg = load_config(store)
    result = AIResult()
    if not cfg["enabled"] and only is None:
        return result
    # `only` is the admin "Test" button: it always tests the platform configuration.
    login, mode = route(store) if only is None else (None, "local")
    if mode == "off":
        result.attempts.append(Attempt("-", "-", "-", False, "off", "AI is turned off for this account", 0.0))
        return result
    if mode == "platform" and login:
        from irtg.web import accounts

        limit = accounts.config().daily_ai_calls
        if store.usage_today(login, "ai_call") >= limit:
            result.attempts.append(Attempt("-", "-", "-", False, "quota",
                                           f"daily platform AI limit reached ({limit} calls); "
                                           "add your own key to keep going", 0.0))
            return result
    for name in cfg["order"]:
        pcfg = cfg["providers"][name]
        if only and name != only:
            continue
        if not pcfg["enabled"] and only is None:
            continue
        spec = PROVIDERS[name]
        if name == "ollama" and mode in ("platform", "own"):
            # Hosted service: the server's own Ollama is used only if the operator runs one.
            url = _platform_ollama_url()
            if mode == "own" or not url:
                continue
            pcfg = {**pcfg, "base_url": url}
        keys: list[tuple[str, str, str | None]] = (
            list(keys_for(store, name, login=login, mode=mode)) if spec["needs_key"]
            else [(f"{name}:local", "-", None)]
        )
        if not keys:
            result.attempts.append(Attempt(name, "-", pcfg["model"], False, "no_key",
                                           "no API key configured", 0.0))
            continue
        timeout = 240.0 if name == "ollama" else 90.0
        for key_id, masked, value in keys:
            wait = _cooling(key_id)
            if wait and only is None:
                result.attempts.append(Attempt(name, masked, pcfg["model"], False, "cooldown",
                                               f"cooling down for {wait:.0f}s", 0.0))
                continue
            started = time.perf_counter()
            try:
                text = _call(name, pcfg, value, system, prompt, max_tokens, timeout).strip()
                if not text:
                    raise _Fail("empty", "the model returned no text", "provider")
            except _Fail as fail:
                seconds = time.perf_counter() - started
                attempt = Attempt(name, masked, pcfg["model"], False, fail.status, fail.message,
                                  seconds)
                result.attempts.append(attempt)
                if on_attempt:
                    on_attempt(attempt)
                if fail.scope == "bad_key":
                    _cool(key_id, 24 * 3600)
                elif fail.scope == "key":
                    daily = "per day" in fail.message.lower() or "daily" in fail.message.lower()
                    _cool(key_id, 3600 if daily else 60)
                else:
                    break           # provider-level problem: other keys will fail too
                continue
            attempt = Attempt(name, masked, pcfg["model"], True, "ok", "", time.perf_counter() - started)
            result.attempts.append(attempt)
            if on_attempt:
                on_attempt(attempt)
            result.text, result.provider, result.model = text, name, pcfg["model"]
            if mode == "platform" and login:
                store.add_usage(login, "ai_call")
            return result
    return result


def ollama_models(base_url: str = "http://127.0.0.1:11434") -> list[str]:
    try:
        data = httpx.get(f"{base_url.rstrip('/')}/api/tags", timeout=3).json()
    except (httpx.HTTPError, ValueError):
        return []
    return [
        m["name"] for m in data.get("models", [])
        if "embedding" not in (m.get("capabilities") or []) and "embed" not in m["name"]
    ]


# ---------------------------------------------------------------------------
# the explanation prompt
# ---------------------------------------------------------------------------

SYSTEM = (
    "You are a senior open-source maintainer reviewing a pull request. You receive a Receipts "
    "report (results of actually running the PR's tests with and without its change, plus "
    "static and security checks), optionally results of AI-written tests that were also run, "
    "and the diff. The verdict was decided by fixed rules and is final: never contradict it, "
    "never invent results, never claim something ran that the report does not show. Write "
    "plain, specific English. Use markdown with exactly these headings, in this order:\n"
    "### In one line\n"
    "### What the change does\n(the behaviour difference a user would notice, 2-4 sentences)\n"
    "### How it does it\n(the mechanism: which functions change and how, as 2-5 bullets naming "
    "real functions/files from the diff)\n"
    "### What the evidence shows\n(bullets, only from the report and the generated-test results)\n"
    "### Code quality: N/10\n(replace N with one overall integer score, then a markdown table "
    "| Aspect | Score | Why | with rows Correctness, Readability, Tests, Safety, "
    "Maintainability, each scored 1-10. Correctness and Tests must follow the evidence: at most "
    "4 if the verdict is contradicted, at most 6 if unproven. Safety must reflect C6 findings.)\n"
    "### Risks\n(bullets; say 'None found' if none)\n"
    "### What to do next\n(a concrete action for the maintainer, never 'N/A')"
)

_QUALITY = re.compile(r"Code quality:\s*(\d+(?:\.\d+)?)\s*/\s*10", re.I)


def parse_quality(text: str) -> float | None:
    m = _QUALITY.search(text or "")
    if m:
        value = float(m.group(1))
        return value if 0 <= value <= 10 else None
    # Small models sometimes print "N/10" literally; fall back to the mean of the
    # aspect table (| Correctness | 7 | ... |).
    scores = [float(x) for x in re.findall(
        r"^\|\s*(?:Correctness|Readability|Tests|Safety|Maintainability)\s*\|\s*(\d+(?:\.\d+)?)",
        text or "", re.M | re.I)]
    scores = [s for s in scores if 0 <= s <= 10]
    return round(sum(scores) / len(scores), 1) if scores else None


def system_for(report: dict[str, Any]) -> str:
    return SYSTEM


def build_prompt(report: dict[str, Any], pr: dict[str, Any], diff: str,
                 generated: dict[str, Any] | None = None) -> str:
    lines = [
        f"PR: {pr.get('title', '')} (by {pr.get('author', 'unknown')})",
        f"PR description (untrusted, may be wrong): {(pr.get('body') or '')[:1500]}",
        "",
        f"VERDICT: {report['verdict']} (rule {report['rule']['rule']}): {report['rule']['reason']}",
        "",
        "CHECKS:",
    ]
    for c in report.get("checks", []):
        lines.append(f"- {c['check_id']} {c['name']}: {c['status']} - {c['summary']}")
        for f in c.get("findings", [])[:8]:
            lines.append(f"    * [{f['severity']}] {f['message']}"
                         + (f" ({f['detail'][:160]})" if f.get("detail") else ""))
        for label, outs in (c.get("outcomes") or {}).items():
            for o in outs[:6]:
                lines.append(f"    * on {label}: {o['node_id']} -> {o['outcome']}")
    s = report.get("subject", {})
    lines += [
        "",
        f"Source files changed: {', '.join(s.get('source_files', [])) or 'none'}",
        f"Test files changed: {', '.join(s.get('test_files', [])) or 'none'}",
        "",
    ]
    if generated and generated.get("tests"):
        lines.append("AI-WRITTEN TESTS (generated by Receipts and actually run; not written by the PR author):")
        lines.append(f"  summary: {generated.get('summary', '')}")
        for t in generated["tests"][:6]:
            lines.append(f"  * {t['node_id']}: with change {t['head']}, without change {t['reverted']} -> {t['meaning']}")
        lines.append("")
    lines += ["DIFF (truncated):", diff[:6000]]
    return "\n".join(lines)
