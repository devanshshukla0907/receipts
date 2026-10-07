"""Phase 2: the generation baseline.

`RegressionTestGenerator` is condition-agnostic on purpose. It takes whatever context it is
handed -- none for `llm_only`, retrieved chunks for the RAG arms -- so the only
thing that differs between the three arms of the ablation is the context string,
not the prompt scaffold, the model, the temperature, or the repair budget.

Candidate generation is diversified rather than resampled: each attempt is told
what the previous attempts asserted and asked for a materially different test.
Plain resampling at temperature 0.2 mostly returns the same test again.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from irtg.config import Settings, get_settings
from irtg.diff.parse import render_diff_for_prompt
from irtg.generation.extract import (
    choose_test_path,
    describe_tests,
    extract_code_block,
    extract_rationale,
    parse_change_summary,
    sanitise_test_code,
    validate_test_code,
)
from irtg.generation.llm import LLMClient, LLMResponse, get_llm_client
from irtg.generation.prompts import (
    generate_messages,
    module_hint_from_diff,
    repair_messages,
    understand_messages,
)
from irtg.log import get_logger
from irtg.models import (
    BenchInstance,
    ChangeSummary,
    Condition,
    GeneratedTest,
    ParsedDiff,
)

log = get_logger(__name__)


class RegressionTestGenerator:
    def __init__(self, client: LLMClient | None = None, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()
        self.client = client or get_llm_client()
        self.llm_calls = 0
        self.prompt_tokens = 0
        self.completion_tokens = 0

    # ------------------------------------------------------------------ helpers
    @property
    def backend(self) -> str:
        return getattr(self.client, "backend", "unknown")

    def _complete(self, messages: Sequence, *, role: str, cache_key: str) -> LLMResponse:
        response = self.client.complete(messages, role=role, cache_key=cache_key)  # type: ignore[arg-type]
        self.llm_calls += 1
        self.prompt_tokens += response.prompt_tokens
        self.completion_tokens += response.completion_tokens
        if response.error:
            log.warning("generation call %s failed: %s", cache_key, response.error)
        return response

    # ------------------------------------------------------- change understanding
    def understand(
        self,
        instance: BenchInstance,
        parsed: ParsedDiff,
        *,
        anchors: Sequence[str] = (),
    ) -> ChangeSummary:
        """Free-text analysis of the diff (reasoning model)."""
        diff_text = render_diff_for_prompt(parsed)
        messages = understand_messages(instance, diff_text, anchors=anchors)
        response = self._complete(
            messages, role="reasoning", cache_key=f"{instance.instance_id}:understand"
        )
        if not response.ok:
            return ChangeSummary(model=response.model, raw=response.error)
        summary = parse_change_summary(response.text, model=response.model)
        log.info(
            "change understood for %s: %s",
            instance.instance_id,
            (summary.summary or "<no summary>")[:120],
        )
        return summary

    # -------------------------------------------------------------- test synthesis
    def generate(
        self,
        instance: BenchInstance,
        parsed: ParsedDiff,
        condition: Condition,
        *,
        repo_root: Path | str,
        anchors: Sequence[str] = (),
        retrieved_context: str = "",
        summary: ChangeSummary | None = None,
        n: int | None = None,
    ) -> list[GeneratedTest]:
        """Produce up to `n` distinct candidate test modules."""
        n = n or self.settings.max_tests_per_instance
        diff_text = render_diff_for_prompt(parsed)
        module_hint = module_hint_from_diff(parsed)

        out: list[GeneratedTest] = []
        accepted_codes: list[str] = []

        for attempt in range(n):
            messages = generate_messages(
                instance,
                diff_text,
                summary=summary,
                anchors=anchors,
                retrieved_context=retrieved_context,
                module_hint=module_hint,
                attempt=attempt,
                avoid=describe_tests(accepted_codes),
            )
            response = self._complete(
                messages,
                role="codegen",
                cache_key=f"{instance.instance_id}:{condition}:gen{attempt}",
            )
            if not response.ok:
                continue

            code = sanitise_test_code(extract_code_block(response.text))
            if not code:
                log.warning(
                    "no code block in response for %s attempt %d", instance.instance_id, attempt
                )
                continue
            if any(code.strip() == prior.strip() for prior in accepted_codes):
                log.debug("attempt %d duplicated an earlier candidate; skipping", attempt)
                continue

            ok, error, names = validate_test_code(code)
            test = GeneratedTest(
                instance_id=instance.instance_id,
                condition=condition,
                attempt=attempt,
                test_name=names[0] if names else "",
                target_path=choose_test_path(repo_root, instance, suffix=str(attempt)),
                code=code,
                rationale=extract_rationale(response.text, code),
                imports=list(summary.suggested_imports) if summary else [],
                model=response.model,
                prompt_tokens=response.prompt_tokens,
                completion_tokens=response.completion_tokens,
                syntax_ok=ok,
                syntax_error=error,
            )
            out.append(test)
            accepted_codes.append(code)
            log.info(
                "generated %s for %s [%s]: %s%s",
                test.test_name or "<unnamed>",
                instance.instance_id,
                condition,
                "ok" if ok else "REJECTED",
                "" if ok else f" ({error})",
            )
        return out

    # --------------------------------------------------------------------- repair
    def repair(
        self,
        test: GeneratedTest,
        error_output: str,
        *,
        anchors: Sequence[str] = (),
        module_hint: str = "",
        attempt: int = 0,
    ) -> GeneratedTest | None:
        """One repair round for a test that errored rather than asserted.

        Only ever called for `ERROR`-class outcomes (bad import, wrong signature).
        A test that *failed an assertion* on the buggy tree is doing its job and is
        never sent here -- repairing that would be fitting the test to the bug.
        """
        messages = repair_messages(
            test.code, error_output, anchors=anchors, module_hint=module_hint
        )
        response = self._complete(
            messages,
            role="codegen",
            cache_key=f"{test.instance_id}:{test.condition}:repair{attempt}",
        )
        if not response.ok:
            return None
        code = sanitise_test_code(extract_code_block(response.text))
        if not code or code.strip() == test.code.strip():
            return None
        ok, error, names = validate_test_code(code)
        repaired = test.model_copy(
            update={
                "test_id": "",
                "code": code,
                "test_name": names[0] if names else test.test_name,
                "rationale": extract_rationale(response.text, code) or test.rationale,
                "syntax_ok": ok,
                "syntax_error": error,
                "prompt_tokens": response.prompt_tokens,
                "completion_tokens": response.completion_tokens,
            }
        )
        # test_id is content-derived; clearing it above forces a fresh one.
        repaired = GeneratedTest.model_validate(repaired.model_dump(exclude={"test_id"}))
        log.info("repaired %s (%s)", test.test_id[:8], "ok" if ok else error)
        return repaired

    # ---------------------------------------------------------------------- stats
    def usage(self) -> dict[str, int | str]:
        return {
            "backend": self.backend,
            "llm_calls": self.llm_calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
        }
