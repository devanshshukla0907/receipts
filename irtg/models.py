"""Domain model for the IRTG pipeline.

Everything that crosses a phase boundary is a pydantic model, so the SQLite
layer, the LangGraph state, the FastAPI reporting layer and the benchmark
runner all agree on shapes without ad-hoc dicts.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, computed_field


def _now() -> datetime:
    return datetime.now(UTC)


def _short_hash(*parts: str, length: int = 12) -> str:
    h = hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()
    return h[:length]


class Base(BaseModel):
    # `ignore` rather than `forbid`: computed fields are serialised into the
    # JSON payloads we persist and post to GitHub, and must be tolerated (and
    # recomputed, not trusted) when those payloads are read back in.
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


# ===========================================================================
# Enums -- fixed answer spaces. These double as the option sets handed to Jev,
# which is exactly why they live in one place.
# ===========================================================================


class Condition(StrEnum):
    """The three arms of the headline RAG ablation."""

    LLM_ONLY = "llm_only"
    RAG_CODE = "rag_code"
    RAG_CODE_HISTORY = "rag_code_history"

    @property
    def uses_rag(self) -> bool:
        return self is not Condition.LLM_ONLY

    @property
    def uses_history(self) -> bool:
        return self is Condition.RAG_CODE_HISTORY

    @property
    def label(self) -> str:
        return {
            Condition.LLM_ONLY: "LLM only",
            Condition.RAG_CODE: "LLM + RAG (code)",
            Condition.RAG_CODE_HISTORY: "LLM + RAG (code + history)",
        }[self]


class FaultClass(StrEnum):
    """Fixed fault taxonomy. Assigned by Jev, never by the generative model."""

    BOUNDARY = "boundary"
    NULL_NONE = "null_none"
    TYPE_MISMATCH = "type_mismatch"
    OFF_BY_ONE = "off_by_one"
    CONCURRENCY = "concurrency"
    OTHER = "other"


FAULT_CLASS_CRITERIA: dict[str, str] = {
    FaultClass.BOUNDARY: (
        "The fault is about behaviour at the edge of a valid range: empty input, "
        "a single element, a minimum or maximum, a zero-length or full container."
    ),
    FaultClass.NULL_NONE: (
        "The fault is about a missing or absent value: None, null, an unset "
        "attribute, a default that was never populated."
    ),
    FaultClass.TYPE_MISMATCH: (
        "The fault is about a value of the wrong type or an unsupported type "
        "reaching the code: str vs bytes, int vs float, a wrong dtype, a failed cast."
    ),
    FaultClass.OFF_BY_ONE: (
        "The fault is an arithmetic or index error of exactly one: a wrong "
        "inclusive/exclusive bound, a slice or loop range shifted by one."
    ),
    FaultClass.CONCURRENCY: (
        "The fault depends on ordering, parallelism or shared mutable state: "
        "threads, async tasks, locks, caches, race conditions."
    ),
    FaultClass.OTHER: (
        "The fault does not clearly belong to any of the other categories."
    ),
}


class GateDecision(StrEnum):
    """Keep / discard / escalate. Jev's answer space for every gate."""

    KEEP = "keep"
    DISCARD = "discard"
    NEEDS_REVIEW = "needs_review"


class ExecStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"          # test crashed / import error / syntax error
    TIMEOUT = "timeout"
    COLLECTION_ERROR = "collection_error"
    SKIPPED = "skipped"
    NOT_RUN = "not_run"

    @property
    def is_pass(self) -> bool:
        return self is ExecStatus.PASSED

    @property
    def is_fail(self) -> bool:
        """A 'fail' for fault-revealing purposes: assertion failure or error.

        Both count, because a test that raises on the buggy tree and passes on
        the fixed tree is just as fault-revealing as one that asserts.
        """
        return self in (
            ExecStatus.FAILED,
            ExecStatus.ERROR,
            ExecStatus.TIMEOUT,
            ExecStatus.COLLECTION_ERROR,
        )


class DecisionSource(StrEnum):
    """Provenance of a typed decision -- critical for honest reporting.

    Three distinct things, never collapsed into one label:

    * ``JEV``         -- a System One model returned a calibrated typed answer.
    * ``LLM_ADAPTER`` -- a chat model answered the same typed question under
      constraint. A real judgment, but its probabilities are not calibrated the
      way Jev's are, and it costs an order of magnitude more per decision.
    * ``HEURISTIC``   -- local rules (keyword overlap, pass-rate thresholds). The
      weakest option, present so the pipeline runs with no credentials at all.
    """

    JEV = "jev"
    LLM_ADAPTER = "llm_adapter"
    HEURISTIC = "heuristic"

    @property
    def is_model(self) -> bool:
        return self in (DecisionSource.JEV, DecisionSource.LLM_ADAPTER)


# ===========================================================================
# Dataset layer
# ===========================================================================


class BenchInstance(Base):
    """One benchmark task: a repo at a commit, plus the fix and its ground truth."""

    instance_id: str
    repo: str                                  # e.g. "django/django"
    base_commit: str                           # pre-change (buggy) commit
    patch: str                                 # the gold source fix (diff)
    test_patch: str = ""                       # the gold developer regression test (diff)
    problem_statement: str = ""
    hints_text: str = ""
    fail_to_pass: list[str] = Field(default_factory=list)
    pass_to_pass: list[str] = Field(default_factory=list)
    environment_setup_commit: str | None = None
    version: str | None = None
    source: str = "swebench_lite"              # or "mined:<repo>" / "fixture"
    local_path: str | None = None              # pre-cloned checkout, if any
    install_command: str | None = None         # overrides the per-repo default
    test_command: str | None = None            # overrides `python -m pytest`
    created_at: datetime = Field(default_factory=_now)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def repo_slug(self) -> str:
        return self.repo.replace("/", "__")

    @property
    def clone_url(self) -> str:
        return f"https://github.com/{self.repo}.git"


# ===========================================================================
# Diff / change understanding
# ===========================================================================


class ChangedSymbol(Base):
    """A function/class/module touched by the diff, as located in the AST."""

    path: str
    qualname: str
    kind: str = "function"                     # function | method | class | module
    start_line: int = 0
    end_line: int = 0
    added_lines: int = 0
    removed_lines: int = 0

    @property
    def churn(self) -> int:
        return self.added_lines + self.removed_lines


class FileDiff(Base):
    path: str
    old_path: str | None = None
    is_new: bool = False
    is_deleted: bool = False
    is_test_file: bool = False
    added_lines: int = 0
    removed_lines: int = 0
    hunk_ranges: list[tuple[int, int]] = Field(default_factory=list)
    patch_text: str = ""


class ParsedDiff(Base):
    """Pure-syntactic view of a diff. No model involved."""

    files: list[FileDiff] = Field(default_factory=list)
    changed_symbols: list[ChangedSymbol] = Field(default_factory=list)

    @property
    def source_files(self) -> list[FileDiff]:
        return [f for f in self.files if not f.is_test_file and not f.is_deleted]

    @property
    def test_files(self) -> list[FileDiff]:
        return [f for f in self.files if f.is_test_file]

    @property
    def total_churn(self) -> int:
        return sum(f.added_lines + f.removed_lines for f in self.files)


class ChangeSummary(Base):
    """Output of the *generative* change-understanding step."""

    summary: str = ""
    buggy_behaviour: str = ""
    fixed_behaviour: str = ""
    trigger_conditions: list[str] = Field(default_factory=list)
    target_symbols: list[str] = Field(default_factory=list)
    suggested_imports: list[str] = Field(default_factory=list)
    model: str = ""
    raw: str = ""


# ===========================================================================
# RAG layer
# ===========================================================================


class ChunkKind(StrEnum):
    FUNCTION = "function"
    METHOD = "method"
    CLASS = "class"
    MODULE = "module"
    COMMIT = "commit"          # history channel


class CodeChunk(Base):
    """An AST-aligned slice of the repository (tree-sitter), or a commit record."""

    chunk_id: str = ""
    repo: str
    commit: str = ""
    path: str
    qualname: str = ""
    kind: ChunkKind = ChunkKind.FUNCTION
    start_line: int = 0
    end_line: int = 0
    text: str = ""
    language: str = "python"
    channel: str = "code"      # code | history

    def model_post_init(self, __context: Any) -> None:
        if not self.chunk_id:
            object.__setattr__(
                self,
                "chunk_id",
                _short_hash(self.repo, self.commit, self.path, self.qualname,
                            str(self.start_line), self.text, length=16),
            )

    @property
    def header(self) -> str:
        loc = f"{self.path}:{self.start_line}-{self.end_line}"
        return f"{loc} ({self.kind}{' ' + self.qualname if self.qualname else ''})"


class RelevanceDecision(Base):
    """Jev's typed verdict on one retrieved chunk."""

    keep: bool
    probability: float = 0.0            # Noul: P(relevant)
    confidence: float | None = None
    source: DecisionSource = DecisionSource.HEURISTIC
    note: str = ""


class RetrievedChunk(Base):
    chunk: CodeChunk
    vector_score: float = 0.0           # similarity from the vector store
    rank: int = 0
    relevance: RelevanceDecision | None = None

    @property
    def kept(self) -> bool:
        return self.relevance is None or self.relevance.keep


class RetrievalBundle(Base):
    """Everything retrieved for one instance under one condition."""

    condition: Condition
    code_chunks: list[RetrievedChunk] = Field(default_factory=list)
    history_chunks: list[RetrievedChunk] = Field(default_factory=list)
    query: str = ""
    filtered_out: int = 0
    jev_calls: int = 0
    decision_source: DecisionSource = DecisionSource.HEURISTIC

    @property
    def kept_code(self) -> list[RetrievedChunk]:
        return [c for c in self.code_chunks if c.kept]

    @property
    def kept_history(self) -> list[RetrievedChunk]:
        return [c for c in self.history_chunks if c.kept]

    @property
    def n_retrieved(self) -> int:
        return len(self.code_chunks) + len(self.history_chunks)

    @property
    def n_kept(self) -> int:
        return len(self.kept_code) + len(self.kept_history)


# ===========================================================================
# Generation
# ===========================================================================


class GeneratedTest(Base):
    test_id: str = ""
    instance_id: str
    condition: Condition
    attempt: int = 0
    test_name: str = ""                  # e.g. test_slugify_empty_string
    target_path: str = ""                # where the test file will be written
    code: str = ""
    rationale: str = ""
    imports: list[str] = Field(default_factory=list)
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    syntax_ok: bool = True
    syntax_error: str = ""
    created_at: datetime = Field(default_factory=_now)

    def model_post_init(self, __context: Any) -> None:
        if not self.test_id:
            object.__setattr__(
                self,
                "test_id",
                _short_hash(self.instance_id, str(self.condition), str(self.attempt),
                            self.test_name, self.code, length=16),
            )


# ===========================================================================
# Execution / mutation / flakiness
# ===========================================================================


class ExecutionResult(Base):
    status: ExecStatus = ExecStatus.NOT_RUN
    exit_code: int | None = None
    duration_seconds: float = 0.0
    n_passed: int = 0
    n_failed: int = 0
    n_errors: int = 0
    n_skipped: int = 0
    stdout_tail: str = ""
    stderr_tail: str = ""
    failure_signature: str = ""          # first assertion / exception line
    backend: str = "subprocess"


class FaultRevealingVerdict(Base):
    """The central empirical claim of this project, for a single test."""

    pre: ExecutionResult = Field(default_factory=ExecutionResult)
    post: ExecutionResult = Field(default_factory=ExecutionResult)
    regression_suite_ok: bool | None = None   # PASS_TO_PASS still green post-change

    @computed_field  # type: ignore[prop-decorator]
    @property
    def fails_pre(self) -> bool:
        return self.pre.status.is_fail

    @computed_field  # type: ignore[prop-decorator]
    @property
    def passes_post(self) -> bool:
        return self.post.status.is_pass

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_fault_revealing(self) -> bool:
        return self.fails_pre and self.passes_post

    @property
    def reason(self) -> str:
        if self.is_fault_revealing:
            return "fails on buggy tree, passes on fixed tree"
        if not self.fails_pre and self.passes_post:
            return "passes on both trees -- does not exercise the fault"
        if self.fails_pre and not self.passes_post:
            return "fails on both trees -- broken or environment-dependent test"
        return f"pre={self.pre.status}, post={self.post.status}"


class MutationResult(Base):
    total: int = 0
    killed: int = 0
    survived: int = 0
    timeout: int = 0
    suspicious: int = 0
    skipped: int = 0
    backend: str = "mutmut"
    ran: bool = False
    note: str = ""

    @computed_field  # type: ignore[prop-decorator]
    @property
    def score(self) -> float:
        denom = self.killed + self.survived + self.timeout
        return round(self.killed / denom, 4) if denom else 0.0


class CoverageResult(Base):
    ran: bool = False
    line_rate: float = 0.0
    covered_changed_lines: int = 0
    total_changed_lines: int = 0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def changed_line_rate(self) -> float:
        if not self.total_changed_lines:
            return 0.0
        return round(self.covered_changed_lines / self.total_changed_lines, 4)


class FlakinessSignals(Base):
    """Raw, unjudged evidence. The verdict is Jev's, not a hardcoded threshold."""

    runs: int = 0
    statuses: list[ExecStatus] = Field(default_factory=list)
    durations: list[float] = Field(default_factory=list)
    distinct_failure_signatures: list[str] = Field(default_factory=list)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def pass_rate(self) -> float:
        if not self.statuses:
            return 0.0
        return round(sum(1 for s in self.statuses if s.is_pass) / len(self.statuses), 4)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def mean_duration(self) -> float:
        return round(sum(self.durations) / len(self.durations), 4) if self.durations else 0.0

    @computed_field  # type: ignore[prop-decorator]
    @property
    def duration_spread(self) -> float:
        """max/min ratio -- a cheap, scale-free timing-variance signal."""
        if len(self.durations) < 2:
            return 1.0
        lo = max(min(self.durations), 1e-4)
        return round(max(self.durations) / lo, 3)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def is_deterministic(self) -> bool:
        return len(set(self.statuses)) <= 1


class GateVerdict(Base):
    """A Jev keep/discard/needs_review decision with its calibration data."""

    decision: GateDecision = GateDecision.NEEDS_REVIEW
    probabilities: dict[str, float] = Field(default_factory=dict)
    confidence: float | None = None
    source: DecisionSource = DecisionSource.HEURISTIC
    note: str = ""

    @property
    def kept(self) -> bool:
        return self.decision is GateDecision.KEEP


class FaultClassTag(Base):
    label: FaultClass = FaultClass.OTHER
    probabilities: dict[str, float] = Field(default_factory=dict)
    confidence: float | None = None
    source: DecisionSource = DecisionSource.HEURISTIC
    low_confidence: bool = False


# ===========================================================================
# Scoring
# ===========================================================================


class ScoreBreakdown(Base):
    """Composite Fault-Revealing Score. Weights live in code, deliberately."""

    fault_revealing: float = 0.0     # 0/1 -- the hard requirement
    mutation: float = 0.0
    coverage: float = 0.0
    stability: float = 0.0
    weights: dict[str, float] = Field(
        default_factory=lambda: {
            "fault_revealing": 0.55,
            "mutation": 0.25,
            "coverage": 0.10,
            "stability": 0.10,
        }
    )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def total(self) -> float:
        w = self.weights
        return round(
            w["fault_revealing"] * self.fault_revealing
            + w["mutation"] * self.mutation
            + w["coverage"] * self.coverage
            + w["stability"] * self.stability,
            4,
        )


class TestReport(Base):
    """Everything known about one generated test after the full pipeline."""

    test: GeneratedTest
    verdict: FaultRevealingVerdict = Field(default_factory=FaultRevealingVerdict)
    mutation: MutationResult = Field(default_factory=MutationResult)
    coverage: CoverageResult = Field(default_factory=CoverageResult)
    flakiness: FlakinessSignals = Field(default_factory=FlakinessSignals)
    flakiness_gate: GateVerdict = Field(default_factory=GateVerdict)
    fault_class: FaultClassTag = Field(default_factory=FaultClassTag)
    score: ScoreBreakdown = Field(default_factory=ScoreBreakdown)
    needs_human_review: bool = False
    review_reasons: list[str] = Field(default_factory=list)

    @property
    def accepted(self) -> bool:
        """Included in the final suite: fault-revealing *and* not gated out."""
        return self.verdict.is_fault_revealing and self.flakiness_gate.kept


class InstanceResult(Base):
    """One (instance, condition) cell of the ablation table."""

    run_id: str
    instance_id: str
    condition: Condition
    repo: str = ""
    parsed_diff: ParsedDiff | None = None
    change_summary: ChangeSummary | None = None
    retrieval: RetrievalBundle | None = None
    tests: list[TestReport] = Field(default_factory=list)
    #: The developer's own regression test, run through the same harness. This is
    #: both the human baseline and the harness self-check: if the benchmark's own
    #: ground truth does not reproduce here, this instance's numbers mean nothing.
    gold_verdict: FaultRevealingVerdict | None = None
    notes: list[str] = Field(default_factory=list)
    error: str = ""
    started_at: datetime = Field(default_factory=_now)
    finished_at: datetime | None = None
    wall_seconds: float = 0.0
    jev_calls: int = 0
    llm_calls: int = 0

    @property
    def any_fault_revealing(self) -> bool:
        return any(t.verdict.is_fault_revealing for t in self.tests)

    @property
    def gold_reproduced(self) -> bool | None:
        """Did the developer's own test come out fault-revealing here?

        None means it was not measured (the run did not request `--gold`), which is
        different from False and must not be collapsed into it.
        """
        if self.gold_verdict is None:
            return None
        if self.gold_verdict.pre.status is ExecStatus.NOT_RUN:
            return None
        return self.gold_verdict.is_fault_revealing

    @property
    def trustworthy(self) -> bool:
        """Whether this instance's numbers rest on a verified harness."""
        return self.gold_reproduced is not False

    @property
    def any_accepted(self) -> bool:
        return any(t.accepted for t in self.tests)

    @property
    def best(self) -> TestReport | None:
        if not self.tests:
            return None
        return max(self.tests, key=lambda t: (t.accepted, t.score.total))

    @property
    def best_score(self) -> float:
        b = self.best
        return b.score.total if b else 0.0


class ConditionMetrics(Base):
    """Aggregate for one arm of the ablation."""

    condition: Condition
    n_instances: int = 0
    n_tests: int = 0
    n_syntax_ok: int = 0
    n_fault_revealing_tests: int = 0
    n_instances_fault_revealing: int = 0
    n_instances_accepted: int = 0
    n_needs_review: int = 0
    n_discarded_flaky: int = 0
    mean_mutation_score: float = 0.0
    mean_changed_line_coverage: float = 0.0
    mean_score: float = 0.0
    mean_wall_seconds: float = 0.0
    fault_class_counts: dict[str, int] = Field(default_factory=dict)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def fault_revealing_rate(self) -> float:
        """Headline metric: share of instances with >=1 fault-revealing test."""
        if not self.n_instances:
            return 0.0
        return round(self.n_instances_fault_revealing / self.n_instances, 4)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def test_level_fault_revealing_rate(self) -> float:
        if not self.n_tests:
            return 0.0
        return round(self.n_fault_revealing_tests / self.n_tests, 4)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def compile_rate(self) -> float:
        if not self.n_tests:
            return 0.0
        return round(self.n_syntax_ok / self.n_tests, 4)


class BenchmarkReport(Base):
    run_id: str
    conditions: list[ConditionMetrics] = Field(default_factory=list)
    n_instances: int = 0
    dataset: str = "swebench_lite"
    jev_enabled: bool = False
    groq_enabled: bool = False
    #: Which host generated (groq / bedrock / scripted). `groq_enabled` alone
    #: cannot distinguish "Bedrock" from "recorded completions".
    generation_backend: str = ""
    decision_backend: str = ""
    started_at: datetime = Field(default_factory=_now)
    finished_at: datetime | None = None
    notes: list[str] = Field(default_factory=list)

    def by_condition(self, condition: Condition) -> ConditionMetrics | None:
        for c in self.conditions:
            if c.condition is condition:
                return c
        return None
