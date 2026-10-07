"""Prompt construction for the two generative steps.

Design choices that matter for the result:

* The model is told the fix is **not yet applied** and that its test must fail
  now. Without that framing, models write tests that document current behaviour
  -- which passes on both trees and is worthless as a regression test.
* Output format is labelled sections, not JSON. Test code contains braces,
  quotes and newlines; asking a text model to embed that in JSON trades one
  parsing problem for a worse one.
* Determinism is stated as a hard constraint, because a flaky test cannot be
  proven fault-revealing: the pre/post comparison stops meaning anything.
* Retrieved context is clearly fenced and marked read-only, so the model does not
  start "fixing" the repository instead of testing it.
"""

from __future__ import annotations

from collections.abc import Sequence

from irtg.generation.llm import Message
from irtg.models import BenchInstance, ChangeSummary, ParsedDiff

# ---------------------------------------------------------------------------
# change understanding
# ---------------------------------------------------------------------------

UNDERSTAND_SYSTEM = """\
You are a senior Python maintainer reviewing a bug-fix diff.

Your job is to state precisely what behaviour changed, so that someone else can \
write a regression test for it. You do not write tests and you do not write code.

Answer in exactly this format, with no preamble and no markdown:

SUMMARY: <one sentence naming the faulty behaviour and the code that caused it>
BUGGY: <what the pre-change code does, concretely, with values where possible>
FIXED: <what the post-change code does instead, concretely>
TRIGGERS:
- <a specific input or state that exposes the difference>
- <another, if one exists>
SYMBOLS: <comma-separated importable names the test will need to call>
IMPORTS: <comma-separated import statements a test would need>

Rules:
- Be concrete. "handles edge cases better" is useless; "returns [] instead of \
[[1]] when len(seq) < size" is useful.
- Every trigger must be something a test can actually construct.
- If the diff changes several behaviours, describe the one a regression test \
should target: the one the issue is about.
"""


def understand_messages(
    instance: BenchInstance,
    diff_text: str,
    *,
    anchors: Sequence[str] = (),
    max_problem_chars: int = 3000,
) -> list[Message]:
    parts: list[str] = []
    if instance.problem_statement:
        parts.append(
            "## Reported issue\n" + instance.problem_statement[:max_problem_chars].strip()
        )
    parts.append("## The fix (diff)\n```diff\n" + diff_text.strip() + "\n```")
    if anchors:
        joined = "\n\n".join(a.strip() for a in list(anchors)[:3])
        parts.append(
            "## Code under change, as it exists BEFORE the fix\n```python\n"
            + joined
            + "\n```"
        )
    return [
        Message(role="system", content=UNDERSTAND_SYSTEM),
        Message(role="user", content="\n\n".join(parts)),
    ]


# ---------------------------------------------------------------------------
# test synthesis
# ---------------------------------------------------------------------------

GENERATE_SYSTEM = """\
You write regression tests for Python projects. You are given a bug fix. The fix \
is NOT applied to the code you are testing.

Write a pytest test module that FAILS against the current (unfixed) code and \
PASSES once the fix is applied. A test that passes on the unfixed code is a \
failure on your part, however well written it is.

Answer in exactly this format:

```python
<the complete test module>
```
RATIONALE: <one or two sentences: which input triggers the fault and what the \
assertion pins down>

Hard requirements for the test module:
1. Import only from the project under test and the standard library. pytest \
itself may be imported.
2. Import the code under test by its real module path, exactly as shown in the \
context. Do not invent module paths, helper modules, or fixtures.
3. Assert exact expected values. No `assert result` and no `assert True`.
4. Be deterministic: no sleeps, no randomness without a fixed seed, no network, \
no wall-clock or timezone dependence, no reliance on dict/set iteration order, no \
temporary files outside tmp_path.
5. Do not mock, patch or stub the function under test -- that would hide the \
fault you are supposed to expose.
6. No test may depend on another test, on import order, or on module-level state.
7. Every test function name must start with `test_` and describe the case.
8. If the fixed behaviour is an exception, assert it with \
`pytest.raises(ExactType)`. If the buggy behaviour is a crash, assert the \
fixed return value instead.
9. Keep it small: one to three focused test functions, no parametrised sweeps \
over dozens of inputs.
10. Emit no explanatory comments beyond a short docstring per test.
"""


def generate_messages(
    instance: BenchInstance,
    diff_text: str,
    *,
    summary: ChangeSummary | None = None,
    anchors: Sequence[str] = (),
    retrieved_context: str = "",
    module_hint: str = "",
    attempt: int = 0,
    avoid: Sequence[str] = (),
) -> list[Message]:
    parts: list[str] = []

    if instance.problem_statement:
        parts.append("## Reported issue\n" + instance.problem_statement[:3000].strip())

    if summary and summary.summary:
        block = [f"SUMMARY: {summary.summary}"]
        if summary.buggy_behaviour:
            block.append(f"BUGGY: {summary.buggy_behaviour}")
        if summary.fixed_behaviour:
            block.append(f"FIXED: {summary.fixed_behaviour}")
        if summary.trigger_conditions:
            block.append("TRIGGERS:\n" + "\n".join(f"- {t}" for t in summary.trigger_conditions))
        parts.append("## Change analysis\n" + "\n".join(block))

    parts.append(
        "## The fix that will be applied AFTER your test runs (diff)\n```diff\n"
        + diff_text.strip()
        + "\n```"
    )

    if anchors:
        joined = "\n\n".join(a.strip() for a in list(anchors)[:3])
        parts.append(
            "## Code under test, as it exists NOW (unfixed)\n```python\n" + joined + "\n```"
        )

    if retrieved_context:
        parts.append(
            "## Additional repository context (read-only, for imports and usage patterns)\n"
            + retrieved_context
        )

    if module_hint:
        parts.append(f"## Import hint\nThe code under test lives in: {module_hint}")

    if avoid:
        # Accurate framing matters: at this point these candidates have been
        # generated but NOT executed, so we do not know whether they were any
        # good. Telling the model they were "rejected" would be a false signal and
        # could push it away from a perfectly sound approach.
        parts.append(
            "## Already written for this same fix (not yet run)\n"
            + "\n".join(f"- {a}" for a in list(avoid)[:4])
            + "\n\nWrite a materially different test: a different triggering input, "
            "or a different observable consequence of the same fault. Do not "
            "rewrite the ones above with new names."
        )

    if attempt:
        parts.append(f"(attempt {attempt + 1})")

    return [
        Message(role="system", content=GENERATE_SYSTEM),
        Message(role="user", content="\n\n".join(parts)),
    ]


# ---------------------------------------------------------------------------
# repair
# ---------------------------------------------------------------------------

REPAIR_SYSTEM = """\
A regression test you wrote fails against the code that already contains the fix. \
That means the test itself is wrong, because the fixed code is the definition of \
correct behaviour. Fix the test.

Common causes, in rough order of how often they are the real problem:

* The assertion describes the OLD, buggy behaviour instead of the fixed \
behaviour. Assert what the fixed code actually does.
* The test mocks or patches away the very thing it then asserts -- for example \
patching `sys.exit` and then expecting `SystemExit` to propagate. Remove the mock \
or drop the contradictory assertion.
* A wrong import path, a wrong signature, a missing argument, or a fixture that \
does not exist.
* The test depends on the host: an external binary, a pager, a shell, a path \
separator, a locale, or a terminal. Rewrite it to test the same behaviour without \
that dependency; if the behaviour genuinely cannot be reached portably, test the \
closest observable consequence that can.

Answer in exactly this format:

```python
<the corrected test module>
```
RATIONALE: <one sentence on what you changed and why>

Keep every constraint from the original task: real module paths, exact \
assertions, deterministic, no mocking of the code under test. The repaired test \
must still fail on the unfixed code -- do not weaken the assertion to make it \
pass everywhere.
"""


def repair_messages(
    test_code: str,
    error_output: str,
    *,
    anchors: Sequence[str] = (),
    module_hint: str = "",
    max_error_chars: int = 2500,
) -> list[Message]:
    parts = [
        "## The test\n```python\n" + test_code.strip() + "\n```",
        "## Error from running it against the FIXED code\n```\n"
        + error_output.strip()[-max_error_chars:]
        + "\n```",
    ]
    if anchors:
        parts.append(
            "## Code under test (unfixed)\n```python\n"
            + "\n\n".join(a.strip() for a in list(anchors)[:2])
            + "\n```"
        )
    if module_hint:
        parts.append(f"## Import hint\n{module_hint}")
    return [
        Message(role="system", content=REPAIR_SYSTEM),
        Message(role="user", content="\n\n".join(parts)),
    ]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def module_hint_from_diff(parsed: ParsedDiff) -> str:
    """Best guess at the import path of the code under change."""
    hints: list[str] = []
    for f in parsed.source_files:
        if not f.path.endswith(".py"):
            continue
        dotted = f.path[:-3].replace("/", ".").removesuffix(".__init__")
        symbols = [
            s.qualname
            for s in parsed.changed_symbols
            if s.path == f.path and not s.qualname.startswith("<")
        ]
        if symbols:
            hints.append(f"{dotted} (changed: {', '.join(dict.fromkeys(symbols))})")
        else:
            hints.append(dotted)
    return "; ".join(hints[:5])
