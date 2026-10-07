"""Benchmark test-id translation.

Only one of the three formats SWE-bench uses is a pytest node id. Getting this
wrong turns the gold baseline and the PASS_TO_PASS check into silent
`COLLECTION_ERROR`s on django (114 Lite instances) and sympy (77).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from irtg.execution.node_ids import (
    NodeIdStyle,
    build_run_plan,
    classify_node_id,
)


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    """A checkout shaped like django's and sympy's test layouts."""
    (tmp_path / "tests" / "test_utils").mkdir(parents=True)
    (tmp_path / "tests" / "test_utils" / "tests.py").write_text(
        "class OverrideSettingsTests:\n    def test_x(self):\n        pass\n",
        encoding="utf-8",
    )
    (tmp_path / "tests" / "test_blueprints.py").write_text(
        "def test_dotted_name_not_allowed():\n    pass\n", encoding="utf-8"
    )
    (tmp_path / "sympy" / "printing" / "tests").mkdir(parents=True)
    (tmp_path / "sympy" / "printing" / "tests" / "test_ccode.py").write_text(
        "def test_ccode_sinc():\n    pass\n", encoding="utf-8"
    )
    return tmp_path


class TestClassification:
    @pytest.mark.parametrize(
        ("raw", "style"),
        [
            ("tests/test_x.py::test_y", NodeIdStyle.PYTEST),
            ("tests/test_x.py::TestC::test_y", NodeIdStyle.PYTEST),
            ("test_y (module.path.TestC)", NodeIdStyle.UNITTEST),
            ("test_override_file_upload_permissions (test_utils.tests.Over)",
             NodeIdStyle.UNITTEST),
            ("test_ccode_sinc", NodeIdStyle.BARE),
            ("", NodeIdStyle.UNKNOWN),
            ("some free text here", NodeIdStyle.UNKNOWN),
        ],
    )
    def test_styles(self, raw: str, style: NodeIdStyle):
        assert classify_node_id(raw) is style


class TestPytestStyle:
    def test_existing_targets_are_kept(self, tree: Path):
        plan = build_run_plan(
            tree, ["tests/test_blueprints.py::test_dotted_name_not_allowed"]
        )
        assert plan.targets == ["tests/test_blueprints.py::test_dotted_name_not_allowed"]
        assert not plan.unresolved
        assert plan.runnable

    def test_missing_files_are_reported_not_dropped(self, tree: Path):
        plan = build_run_plan(tree, ["tests/does_not_exist.py::test_x"])
        assert plan.targets == []
        assert plan.unresolved == ["tests/does_not_exist.py::test_x"]
        assert not plan.runnable


class TestUnittestStyle:
    def test_resolves_django_style_ids(self, tree: Path):
        plan = build_run_plan(
            tree, ["test_x (test_utils.tests.OverrideSettingsTests)"]
        )
        assert plan.targets == [
            "tests/test_utils/tests.py::OverrideSettingsTests::test_x"
        ]
        assert not plan.unresolved

    def test_unresolvable_module_is_reported(self, tree: Path):
        plan = build_run_plan(tree, ["test_x (nowhere.at.All)"])
        assert plan.unresolved == ["test_x (nowhere.at.All)"]


class TestBareNames:
    def test_selected_with_dash_k_over_the_patched_files(self, tree: Path):
        test_patch = (
            "diff --git a/sympy/printing/tests/test_ccode.py "
            "b/sympy/printing/tests/test_ccode.py\n"
            "--- a/sympy/printing/tests/test_ccode.py\n"
            "+++ b/sympy/printing/tests/test_ccode.py\n"
            "@@ -1,2 +1,3 @@\n def test_ccode_sinc():\n     pass\n+# added\n"
        )
        plan = build_run_plan(
            tree, ["test_ccode_sinc", "test_ccode_Relational"], test_patch=test_patch
        )
        assert plan.targets == ["sympy/printing/tests/test_ccode.py"]
        assert plan.extra_args[0] == "-k"
        assert "test_ccode_sinc or test_ccode_Relational" == plan.extra_args[1]

    def test_without_any_file_they_are_unresolved(self, tree: Path):
        plan = build_run_plan(tree, ["test_ccode_sinc"])
        assert not plan.runnable
        assert plan.unresolved == ["test_ccode_sinc"]

    def test_fallback_paths_are_used(self, tree: Path):
        plan = build_run_plan(
            tree,
            ["test_ccode_sinc"],
            fallback_paths=["sympy/printing/tests/test_ccode.py"],
        )
        assert plan.runnable
        assert "-k" in plan.extra_args


class TestMixedAndEmpty:
    def test_mixed_styles_are_all_handled(self, tree: Path):
        plan = build_run_plan(
            tree,
            [
                "tests/test_blueprints.py::test_dotted_name_not_allowed",
                "test_x (test_utils.tests.OverrideSettingsTests)",
            ],
        )
        assert len(plan.targets) == 2
        assert plan.styles == {NodeIdStyle.PYTEST, NodeIdStyle.UNITTEST}

    def test_duplicates_are_collapsed(self, tree: Path):
        plan = build_run_plan(
            tree, ["tests/test_blueprints.py::test_dotted_name_not_allowed"] * 3
        )
        assert len(plan.targets) == 1

    def test_empty_input(self, tree: Path):
        assert not build_run_plan(tree, []).runnable


class TestDockerInfrastructureErrors:
    """A docker failure must never be read as a test outcome.

    `docker run` exits 1 when the daemon is down, which would otherwise classify
    as FAILED and make every instance in a sweep look like "fails on both trees"
    while nothing ran at all.
    """

    @pytest.mark.parametrize(
        "output",
        [
            "Cannot connect to the Docker daemon at unix:///var/run/docker.sock.",
            "failed to connect to the docker API at npipe:////./pipe/dockerDesktopLinuxEngine",
            "Unable to find image 'swebench/sweb.eval.x86_64.foo:latest' locally",
            "Error response from daemon: pull access denied",
            "docker: invalid reference format",
        ],
    )
    def test_infrastructure_output_is_detected(self, output: str):
        from irtg.execution.pytest_runner import _docker_infra_error

        assert _docker_infra_error(output)

    def test_ordinary_test_output_is_not_flagged(self):
        from irtg.execution.pytest_runner import _docker_infra_error

        assert not _docker_infra_error("1 failed, 2 passed in 0.4s\nE  assert 1 == 2")


class TestInstallArgvConstruction:
    """Install commands run as argv, never through a shell.

    cmd.exe mangles a command whose first token is a quoted absolute path, which
    silently turned every isolated install into "the system cannot find the path
    specified".
    """

    def test_interpreter_is_substituted(self):
        from irtg.execution.sandbox import _install_argv

        argv = _install_argv("python -m pip install -e .", r"C:\venv\Scripts\python.exe")
        assert argv[0] == r"C:\venv\Scripts\python.exe"
        assert argv[1:] == ["-m", "pip", "install", "-e", "."]

    def test_extras_survive_intact(self):
        from irtg.execution.sandbox import _install_argv

        argv = _install_argv(
            "python -m pip install -e .[test] --no-build-isolation", "/usr/bin/python3"
        )
        assert ".[test]" in argv
        assert "--no-build-isolation" in argv

    def test_bare_pip_is_routed_through_the_interpreter(self):
        from irtg.execution.sandbox import _install_argv

        argv = _install_argv("pip install -e .", "/usr/bin/python3")
        assert argv[:3] == ["/usr/bin/python3", "-m", "pip"]

    def test_empty_command(self):
        from irtg.execution.sandbox import _install_argv

        assert _install_argv("", "/usr/bin/python3") == []
