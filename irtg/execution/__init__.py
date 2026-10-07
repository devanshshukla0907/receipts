"""Sandboxed execution: the layer that turns a generated test into evidence.

* `sandbox`       -- pre/post worktrees and the fault-revealing verdict
* `pytest_runner` -- one pytest invocation, one `ExecutionResult`
* `mutation`      -- mutants of the changed code, scored by the generated test
* `coverage`      -- coverage of the diff's changed lines specifically
"""

from irtg.execution.coverage import measure_changed_line_coverage
from irtg.execution.mutation import generate_mutants, score_test, score_with_mutmut
from irtg.execution.node_ids import NodeIdStyle, build_run_plan, classify_node_id
from irtg.execution.pytest_runner import run_pytest, run_pytest_docker
from irtg.execution.sandbox import InstanceSandbox, SandboxError, TreePair

__all__ = [
    "InstanceSandbox",
    "NodeIdStyle",
    "SandboxError",
    "TreePair",
    "build_run_plan",
    "classify_node_id",
    "generate_mutants",
    "measure_changed_line_coverage",
    "run_pytest",
    "run_pytest_docker",
    "score_test",
    "score_with_mutmut",
]
