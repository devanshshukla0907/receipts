"""The GENERATIVE role: the only place in IRTG that produces free text.

Two models, both on Groq, chosen for what they are good at:

* ``reasoning_model`` (Llama 3.3 70B) -- change understanding and rationale.
* ``codegen_model``  (Qwen2.5-Coder / DeepSeek-Coder-V2) -- test code synthesis.

Nothing here classifies, filters, scores or gates. Those are `irtg.jev`'s job,
and keeping the two apart is the point of the architecture, not a stylistic
preference: a text model asked for a decision returns a string you must parse and
cannot calibrate.

A `ScriptedClient` replays recorded completions from `fixtures/cassettes`. It
exists so the harness can be verified, and the test suite run, without a key or a
network. Any result produced through it is labelled `scripted` end to end and is
never a measurement of model quality.
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, Field

from irtg.config import Settings, get_settings
from irtg.log import get_logger

log = get_logger(__name__)

Role = Literal["reasoning", "codegen"]


class Message(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str


class LLMResponse(BaseModel):
    text: str = ""
    model: str = ""
    backend: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: float = 0.0
    finish_reason: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.text.strip()) and not self.error


@runtime_checkable
class LLMClient(Protocol):
    backend: str

    def complete(
        self,
        messages: Sequence[Message],
        *,
        role: Role = "codegen",
        temperature: float | None = None,
        max_tokens: int | None = None,
        cache_key: str = "",
    ) -> LLMResponse: ...


# ---------------------------------------------------------------------------
# groq
# ---------------------------------------------------------------------------


class GroqClient:
    """Groq chat-completions, with retry and per-role model selection."""

    backend = "groq"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        if not self.settings.groq_api_key:
            raise RuntimeError("IRTG_GROQ_API_KEY is not set")
        try:
            from groq import Groq
        except ImportError as exc:  # pragma: no cover - dependency is required
            raise RuntimeError("the `groq` package is required for the groq backend") from exc
        self._client = Groq(api_key=self.settings.groq_api_key)

    def model_for(self, role: Role) -> str:
        return (
            self.settings.reasoning_model if role == "reasoning" else self.settings.codegen_model
        )

    def complete(
        self,
        messages: Sequence[Message],
        *,
        role: Role = "codegen",
        temperature: float | None = None,
        max_tokens: int | None = None,
        cache_key: str = "",
    ) -> LLMResponse:
        from tenacity import (
            retry,
            retry_if_exception_type,
            stop_after_attempt,
            wait_exponential,
        )

        model = self.model_for(role)
        payload = [m.model_dump() for m in messages]
        started = time.perf_counter()

        @retry(
            stop=stop_after_attempt(self.settings.generation_retries),
            wait=wait_exponential(min=2, max=30),
            retry=retry_if_exception_type(Exception),
            reraise=True,
        )
        def _call() -> Any:
            return self._client.chat.completions.create(
                model=model,
                messages=payload,
                temperature=(
                    self.settings.generation_temperature if temperature is None else temperature
                ),
                max_tokens=max_tokens or self.settings.generation_max_tokens,
                stream=False,
            )

        try:
            completion = _call()
        except Exception as exc:  # noqa: BLE001 - one bad instance must not kill a sweep
            log.warning("groq call failed for model %s: %s", model, exc)
            return LLMResponse(
                model=model,
                backend=self.backend,
                error=f"{type(exc).__name__}: {exc}",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
            )

        choice = completion.choices[0]
        usage = getattr(completion, "usage", None)
        return LLMResponse(
            text=choice.message.content or "",
            model=model,
            backend=self.backend,
            prompt_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
            completion_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            finish_reason=str(getattr(choice, "finish_reason", "") or ""),
        )


# ---------------------------------------------------------------------------
# aws bedrock
# ---------------------------------------------------------------------------


class BedrockClient:
    """AWS Bedrock via the Converse API.

    Converse rather than InvokeModel because it presents one request shape across
    every provider, so switching the codegen model from Qwen3-Coder to DeepSeek or
    Devstral is a config change and not a new adapter.

    Authentication is a long-term Bedrock API key sent as a bearer token, which
    avoids pulling in boto3 and SigV4 signing for two endpoints.

    Model ids starting with ``us.``/``eu.``/``apac.`` are cross-region inference
    profiles; plain ids are on-demand. Llama 3.3 70B is only offered as a profile,
    which is why the default reasoning model carries the ``us.`` prefix.
    """

    backend = "bedrock"

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        if not self.settings.bedrock_api_key:
            raise RuntimeError("IRTG_BEDROCK_API_KEY is not set")
        self._base = (
            f"https://bedrock-runtime.{self.settings.bedrock_region}.amazonaws.com"
        )

    def model_for(self, role: Role) -> str:
        return (
            self.settings.bedrock_reasoning_model
            if role == "reasoning"
            else self.settings.bedrock_codegen_model
        )

    # ------------------------------------------------------------------ request
    @staticmethod
    def _split(messages: Sequence[Message]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Converse keeps the system prompt outside the message list."""
        system = [
            {"text": m.content} for m in messages if m.role == "system" and m.content.strip()
        ]
        turns: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "system" or not m.content.strip():
                continue
            # Consecutive same-role turns are rejected; merge them.
            if turns and turns[-1]["role"] == m.role:
                turns[-1]["content"][0]["text"] += "\n\n" + m.content
            else:
                turns.append({"role": m.role, "content": [{"text": m.content}]})
        if not turns:
            turns = [{"role": "user", "content": [{"text": " "}]}]
        return system, turns

    def complete(
        self,
        messages: Sequence[Message],
        *,
        role: Role = "codegen",
        temperature: float | None = None,
        max_tokens: int | None = None,
        cache_key: str = "",
    ) -> LLMResponse:
        import httpx
        from tenacity import (
            retry,
            retry_if_exception_type,
            stop_after_attempt,
            wait_exponential,
        )

        model = self.model_for(role)
        system, turns = self._split(messages)
        body: dict[str, Any] = {
            "messages": turns,
            "inferenceConfig": {
                "maxTokens": max_tokens or self.settings.generation_max_tokens,
                "temperature": (
                    self.settings.generation_temperature
                    if temperature is None
                    else temperature
                ),
            },
        }
        if system:
            body["system"] = system

        url = f"{self._base}/model/{model}/converse"
        headers = {
            "Authorization": f"Bearer {self.settings.bedrock_api_key}",
            "Content-Type": "application/json",
        }
        started = time.perf_counter()

        class _Throttled(Exception):
            pass

        @retry(
            stop=stop_after_attempt(self.settings.generation_retries + 2),
            wait=wait_exponential(min=4, max=60),
            retry=retry_if_exception_type((httpx.TransportError, _Throttled)),
            reraise=True,
        )
        def _call() -> dict[str, Any]:
            response = httpx.post(
                url, headers=headers, json=body,
                timeout=self.settings.bedrock_timeout_seconds,
            )
            # Bedrock throttles aggressively on burst; back off rather than
            # recording a generation failure that is really a rate limit.
            if response.status_code in (429, 503):
                raise _Throttled(response.text[:200])
            if response.status_code >= 400:
                raise RuntimeError(
                    f"HTTP {response.status_code}: "
                    f"{(response.json().get('message') if _is_json(response) else response.text)}"
                )
            return response.json()

        try:
            payload = _call()
        except Exception as exc:  # noqa: BLE001 - one instance must not kill a sweep
            log.warning("bedrock call failed for %s: %s", model, str(exc)[:300])
            return LLMResponse(
                model=model,
                backend=self.backend,
                error=f"{type(exc).__name__}: {str(exc)[:300]}",
                latency_ms=round((time.perf_counter() - started) * 1000, 2),
            )

        blocks = (
            (payload.get("output") or {}).get("message", {}).get("content") or []
        )
        text = "\n".join(b.get("text", "") for b in blocks if isinstance(b, dict))
        usage = payload.get("usage") or {}
        return LLMResponse(
            text=text,
            model=model,
            backend=self.backend,
            prompt_tokens=int(usage.get("inputTokens") or 0),
            completion_tokens=int(usage.get("outputTokens") or 0),
            latency_ms=round((time.perf_counter() - started) * 1000, 2),
            finish_reason=str(payload.get("stopReason") or ""),
        )


def _is_json(response: Any) -> bool:
    return "application/json" in (response.headers.get("content-type") or "")


# ---------------------------------------------------------------------------
# scripted (recorded) client
# ---------------------------------------------------------------------------


class Cassette(BaseModel):
    """A recorded completion, keyed by instance + purpose."""

    key: str
    role: Role = "codegen"
    model: str = "recorded"
    text: str = ""
    note: str = ""
    tags: list[str] = Field(default_factory=list)


class ScriptedClient:
    """Replays completions from disk; never contacts a network.

    Lookup order: exact `cache_key`, then `<instance_id>:<purpose>`, then
    `default:<purpose>`. A miss returns an empty response with an error rather
    than inventing text, so a missing cassette fails loudly.
    """

    backend = "scripted"

    def __init__(self, directory: Path | str | None = None) -> None:
        settings = get_settings()
        self.directory = Path(directory or settings.cassette_dir)
        self._cassettes: dict[str, Cassette] = {}
        self._load()

    def _load(self) -> None:
        if not self.directory.exists():
            log.debug("no cassette directory at %s", self.directory)
            return
        for path in sorted(self.directory.rglob("*.json")):
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except json.JSONDecodeError as exc:
                log.warning("bad cassette %s (%s)", path, exc)
                continue
            for item in raw if isinstance(raw, list) else [raw]:
                try:
                    cassette = Cassette.model_validate(item)
                except Exception as exc:  # noqa: BLE001
                    log.warning("bad cassette entry in %s (%s)", path, exc)
                    continue
                self._cassettes[cassette.key] = cassette
        log.info("loaded %d recorded completion(s) from %s",
                 len(self._cassettes), self.directory)

    @property
    def keys(self) -> list[str]:
        return sorted(self._cassettes)

    def complete(
        self,
        messages: Sequence[Message],
        *,
        role: Role = "codegen",
        temperature: float | None = None,
        max_tokens: int | None = None,
        cache_key: str = "",
    ) -> LLMResponse:
        candidates = [cache_key]
        if ":" in cache_key:
            head, purpose = cache_key.split(":", 1)[0], cache_key.rsplit(":", 1)[-1]
            # Condition-agnostic fallback: a recorded completion is a property of
            # the instance and the purpose, not of which RAG arm asked for it.
            candidates.append(f"{head}:{purpose}")
            candidates.append(f"default:{purpose}")
        for key in candidates:
            cassette = self._cassettes.get(key)
            if cassette is None:
                continue
            prompt_chars = sum(len(m.content) for m in messages)
            return LLMResponse(
                text=cassette.text,
                model=f"scripted:{cassette.model}",
                backend=self.backend,
                prompt_tokens=prompt_chars // 4,
                completion_tokens=len(cassette.text) // 4,
                latency_ms=0.0,
                finish_reason="stop",
            )
        log.warning("no recorded completion for key %r (have %d)", cache_key,
                    len(self._cassettes))
        return LLMResponse(
            model="scripted", backend=self.backend,
            error=f"no cassette for {cache_key!r}",
        )


class NullClient:
    """Refuses to generate. Used when no backend is configured at all."""

    backend = "none"

    def complete(
        self,
        messages: Sequence[Message],
        *,
        role: Role = "codegen",
        temperature: float | None = None,
        max_tokens: int | None = None,
        cache_key: str = "",
    ) -> LLMResponse:
        return LLMResponse(
            backend=self.backend,
            error=(
                "no generative backend configured: set IRTG_GROQ_API_KEY, or provide "
                "recorded completions in fixtures/cassettes and set "
                "IRTG_LLM_BACKEND=scripted"
            ),
        )


# ---------------------------------------------------------------------------
# factory
# ---------------------------------------------------------------------------


def build_llm_client(settings: Settings | None = None) -> LLMClient:
    settings = settings or get_settings()
    backend = settings.llm_backend

    if backend in ("auto", "groq") and settings.has_groq:
        try:
            client = GroqClient(settings)
            log.info(
                "generative backend: groq (reasoning=%s, codegen=%s)",
                settings.reasoning_model,
                settings.codegen_model,
            )
            return client
        except RuntimeError as exc:
            if backend == "groq":
                raise
            log.warning("groq unavailable (%s)", exc)

    if backend in ("auto", "bedrock") and settings.has_bedrock:
        try:
            client = BedrockClient(settings)
            log.info(
                "generative backend: bedrock %s (reasoning=%s, codegen=%s)",
                settings.bedrock_region,
                settings.bedrock_reasoning_model,
                settings.bedrock_codegen_model,
            )
            return client
        except RuntimeError as exc:
            if backend == "bedrock":
                raise
            log.warning("bedrock unavailable (%s)", exc)

    if backend in ("auto", "scripted"):
        scripted = ScriptedClient()
        if scripted.keys:
            log.warning(
                "generative backend: SCRIPTED (recorded completions). Results are for "
                "harness verification only, not model measurement."
            )
            return scripted
        if backend == "scripted":
            raise RuntimeError(f"no cassettes found in {settings.cassette_dir}")

    log.error("no generative backend available")
    return NullClient()


_client: LLMClient | None = None


def get_llm_client(refresh: bool = False) -> LLMClient:
    global _client
    if _client is None or refresh:
        _client = build_llm_client()
    return _client


def prompt_fingerprint(messages: Sequence[Message]) -> str:
    """Stable id for a prompt -- used for cache keys and reproducibility logs."""
    joined = "\n\x00".join(f"{m.role}:{m.content}" for m in messages)
    return hashlib.sha256(joined.encode("utf-8", "replace")).hexdigest()[:16]
