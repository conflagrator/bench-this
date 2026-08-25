import contextlib
import json
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path

import pytest

from agent_bench import runner as runner_module
from agent_bench.errors import CommandTimeout
from agent_bench.models import CommandResult, Defaults, ImageConfig, ProjectConfig, TaskConfig
from agent_bench.runner import BenchmarkRunner, _host_file_chmod_detected
from agent_bench.workspace import remove_tree


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


class FakeDocker:
    def __init__(
        self,
        outcomes=(1, 1, 0, 0),
        setup_timeout=False,
        evaluator_error=False,
        evaluator_output="",
    ):
        self.outcomes = iter(outcomes)
        self.setup_timeout = setup_timeout
        self.evaluator_error = evaluator_error
        self.evaluator_output = evaluator_output
        self.calls = []

    def image_id(self, image):
        return "sha256:" + "a" * 64

    def run(self, image, command, mounts, environment, timeout_seconds, network=None,
            workdir="/workspace", stdout_path=None, stderr_path=None, stream_output=False,
            secret_environment=None):
        self.calls.append((network, timeout_seconds, list(mounts), stream_output))
        if network == "bridge":
            if self.setup_timeout:
                self.setup_timeout = False
                raise CommandTimeout("setup timed out")
            return CommandResult(0, "", "", 0.1)
        outcome = 2 if self.evaluator_error else next(self.outcomes)
        targets = {mount.target for mount in mounts}
        group = "public-basic" if "/public-tests" in targets else "hidden-edge"
        passed = "true" if outcome == 0 else "false"
        output = self.evaluator_output + (
            'AGENT_BENCH_RESULT: {"version":1,"groups":'
            f'{{"{group}":{passed}}}}}\n'
        )
        return CommandResult(outcome, output, "", 0.1)


def fixture(tmp_path, docker):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "fixture@example.com")
    git(repo, "config", "user.name", "Fixture")
    (repo / "source.txt").write_text("base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    base = git(repo, "rev-parse", "HEAD")
    (repo / "source.txt").write_text("reference\n")
    git(repo, "commit", "-qam", "reference")
    reference = git(repo, "rev-parse", "HEAD")
    benchmark = repo / "benchmarks"
    task_root = benchmark / "tasks/demo"
    hidden = task_root / "hidden-tests"
    hidden.mkdir(parents=True)
    (hidden / "run.sh").write_text("#!/bin/sh\n")
    public_tests = task_root / "public-tests"
    public_tests.mkdir()
    (public_tests / "run.sh").write_text("#!/bin/sh\n")
    (task_root / "prompt.md").write_text("Change behavior.\n")
    (task_root / "public").mkdir()
    (benchmark / "setup.sh").write_text("#!/bin/sh\n")
    project = ProjectConfig(
        repo, benchmark, ImageConfig("fixture", benchmark / "Dockerfile"), "setup",
        Defaults(10, 5, 1, 19),
    )
    task = TaskConfig(
        task_root,
        "demo",
        base,
        reference,
        task_root / "prompt.md",
        task_root / "public",
        hidden,
        "/bin/sh /evaluator/run.sh",
        10,
        public_tests,
        "/bin/sh /public-tests/run.sh /workspace",
        ["public-basic"],
        ["hidden-edge"],
    )
    return BenchmarkRunner(project, docker=docker), task


def test_validation_receipt_schema_and_phase_contract(tmp_path):
    docker = FakeDocker()
    runner, task = fixture(tmp_path, docker)
    progress = []
    receipt = runner.validate_task(task, progress=progress.append)
    assert receipt.status == "validated"
    assert receipt.base.setup == receipt.reference.setup == "passed"
    assert (receipt.base.evaluator_exit, receipt.reference.evaluator_exit) == (1, 0)
    assert [call[0] for call in docker.calls] == [
        "bridge",
        "none",
        "none",
        "bridge",
        "none",
        "none",
    ]
    assert [call[1] for call in docker.calls] == [19, 5, 5, 19, 5, 5]
    latest = json.loads((runner.project.benchmark_dir / "results/validation/demo/latest.json").read_text())
    assert latest["version"] == 1 and latest["image"]["id"].startswith("sha256:")
    assert not any("hidden-tests" in value for value in latest["base"]["logs"].values())
    # `workspace_cleanup` is recorded too: discarding an installed tree runs for
    # minutes between phases, and previously nothing accounted for that time.
    expected_phases = {
        "workspace",
        "setup",
        "public_evaluator",
        "hidden_evaluator",
        "workspace_cleanup",
    }
    assert set(latest["base"]["phase_durations"]) == expected_phases
    assert set(latest["reference"]["phase_durations"]) == expected_phases
    assert all(value >= 0 for value in latest["base"]["phase_durations"].values())
    assert progress == [
        "[start] demo",
        "[base setup] demo",
        "[base public evaluator] demo",
        "[base hidden evaluator] demo",
        "[reference setup] demo",
        "[reference public evaluator] demo",
        "[reference hidden evaluator] demo",
    ]


def test_validation_requires_public_and_hidden_base_reference_pairs(tmp_path):
    class PublicValidationDocker(FakeDocker):
        def __init__(self):
            super().__init__((1, 1, 0, 0))

        def run(
            self,
            image,
            command,
            mounts,
            environment,
            timeout_seconds,
            network=None,
            workdir="/workspace",
            stdout_path=None,
            stderr_path=None,
            stream_output=False,
            secret_environment=None,
        ):
            mounts = list(mounts)
            self.calls.append((network, timeout_seconds, mounts, stream_output))
            if network == "bridge":
                return CommandResult(0, "", "", 0.1)
            targets = {mount.target for mount in mounts}
            outcome = next(self.outcomes)
            group = "public-basic" if "/public-tests" in targets else "hidden-edge"
            passed = "true" if outcome == 0 else "false"
            output = (
                'AGENT_BENCH_RESULT: {"version":1,"groups":'
                f'{{"{group}":{passed}}}}}\n'
            )
            return CommandResult(outcome, output, "", 0.1)

    docker = PublicValidationDocker()
    runner, task = fixture(tmp_path, docker)
    task = replace(
        task,
        requirement_groups=["hidden-edge"],
        public_test_groups=["public-basic"],
    )
    progress = []

    receipt = runner.validate_task(task, progress=progress.append)

    assert receipt.status == "validated"
    assert (receipt.base.public_evaluator_exit, receipt.reference.public_evaluator_exit) == (1, 0)
    assert (receipt.base.evaluator_exit, receipt.reference.evaluator_exit) == (1, 0)
    assert [call[0] for call in docker.calls] == [
        "bridge",
        "none",
        "none",
        "bridge",
        "none",
        "none",
    ]
    assert progress == [
        "[start] demo",
        "[base setup] demo",
        "[base public evaluator] demo",
        "[base hidden evaluator] demo",
        "[reference setup] demo",
        "[reference public evaluator] demo",
        "[reference hidden evaluator] demo",
    ]


def test_wrong_evaluator_pair_is_invalid_and_attempts_are_unique(tmp_path):
    runner, task = fixture(tmp_path, FakeDocker((0, 0, 0, 0)))
    first = runner.validate_task(task)
    runner.docker = FakeDocker((0, 0, 0, 0))
    second = runner.validate_task(task)
    assert first.status == second.status == "invalid"
    assert first.attempt_id != second.attempt_id


def test_setup_timeout_writes_infrastructure_receipt(tmp_path):
    runner, task = fixture(tmp_path, FakeDocker(setup_timeout=True))
    receipt = runner.validate_task(task)
    assert receipt.status == "infrastructure_error"
    assert receipt.error_category == "timeout"
    assert receipt.base.setup == "timed_out"
    assert set(receipt.base.phase_durations) == {"workspace", "setup", "workspace_cleanup"}
    assert receipt.reference.evaluator_exit is None


def test_evaluator_infrastructure_exit_never_validates(tmp_path):
    runner, task = fixture(tmp_path, FakeDocker(evaluator_error=True))
    receipt = runner.validate_task(task)
    assert receipt.status == "infrastructure_error"
    assert receipt.reference.evaluator_exit is None


@pytest.mark.parametrize(
    "output",
    [
        "error: Cannot find module 'src/new-api'\n0 pass\n1 error\n",
        "error: Could not resolve './fixture'\n",
        "SyntaxError: unexpected token\n",
        "bash: missing-tool: command not found\n",
        "# Unhandled error between tests\n",
        "Ran 0 tests across 0 files.\n",
    ],
)
def test_validation_rejects_high_confidence_infrastructure_output(tmp_path, output):
    runner, task = fixture(tmp_path, FakeDocker(evaluator_output=output))

    receipt = runner.validate_task(task)

    assert receipt.status == "infrastructure_error"
    assert receipt.error_category == "infrastructure"
    assert receipt.base.evaluator_exit is None
    assert receipt.reference.setup == "pending"


def test_validation_does_not_reclassify_normal_assertion_output(tmp_path):
    output = "1 test failed: expected child process to be terminated\n"
    runner, task = fixture(tmp_path, FakeDocker(evaluator_output=output))

    receipt = runner.validate_task(task)

    assert receipt.status == "validated"


def test_cleanup_failure_after_a_passing_phase_is_reported_with_its_cause(
    tmp_path, monkeypatch
):
    """The exact shape of the defect: a green base phase, then a lost workspace.

    Discarding the exception left a receipt saying only `infrastructure_error`
    with a fully passing base phase, no message, and a reference phase that never
    started -- which is indistinguishable from a dozen other failures.
    """

    @contextlib.contextmanager
    def cleanup_fails(prefix, durations=None, key="workspace_cleanup"):
        temp = tempfile.mkdtemp(prefix=prefix)
        try:
            yield temp
        finally:
            remove_tree(Path(temp))
            if prefix == "agent-bench-base-":
                raise OSError(22, "The system cannot access the file")

    monkeypatch.setattr(runner_module, "installed_workspace", cleanup_fails)
    runner, task = fixture(tmp_path, FakeDocker())
    progress = []

    receipt = runner.validate_task(task, progress=progress.append)

    assert receipt.status == "infrastructure_error"
    assert receipt.error_category == "infrastructure"
    assert receipt.error_type == "OSError"
    assert "cannot access the file" in receipt.error
    # Attribution has to survive the phase boundary: the base phase itself passed.
    assert receipt.error_phase == "base workspace cleanup"
    assert receipt.base.setup == "passed"
    assert receipt.reference.setup == "pending"
    assert any(
        message.startswith("[error] demo during base workspace cleanup:")
        for message in progress
    )
    attempt = runner.project.benchmark_dir / receipt.receipt_path
    traceback_text = (attempt.parent / "error.txt").read_text(encoding="utf-8")
    assert "OSError" in traceback_text
    latest = json.loads(
        (runner.project.benchmark_dir / "results/validation/demo/latest.json").read_text()
    )
    assert latest["error_type"] == "OSError" and latest["error_phase"] == (
        "base workspace cleanup"
    )


def test_setup_failure_records_its_message(tmp_path):
    """Every infrastructure failure keeps the exception, not only its bucket."""

    class FailingSetupDocker(FakeDocker):
        def run(self, image, command, mounts, environment, timeout_seconds, network=None,
                **kwargs):
            if network == "bridge":
                self.calls.append((network, timeout_seconds, list(mounts), False))
                return CommandResult(1, "", "setup.sh: line 3: yarn: not found", 0.1)
            return super().run(
                image, command, mounts, environment, timeout_seconds, network=network,
                **kwargs
            )

    runner, task = fixture(tmp_path, FailingSetupDocker())

    receipt = runner.validate_task(task)

    assert receipt.status == "infrastructure_error"
    assert receipt.error_phase == "base setup"
    assert "yarn: not found" in receipt.error
    assert receipt.base.setup == "failed"


def test_setup_failure_names_the_bind_mount_chmod_mechanism(tmp_path):
    """A package manager can spend twenty minutes before reaching the link step."""

    class ChmodRefusedDocker(FakeDocker):
        def run(self, image, command, mounts, environment, timeout_seconds, network=None,
                **kwargs):
            if network == "bridge":
                self.calls.append((network, timeout_seconds, list(mounts), False))
                return CommandResult(
                    1,
                    "error Error: EPERM: operation not permitted, chmod "
                    "'/workspace/definitions/node_modules/.bin/aggregate-generator'\n",
                    "",
                    0.1,
                )
            return super().run(
                image, command, mounts, environment, timeout_seconds, network=network,
                **kwargs
            )

    runner, task = fixture(tmp_path, ChmodRefusedDocker())

    receipt = runner.validate_task(task)

    assert receipt.status == "infrastructure_error"
    assert "presents bind-mounted host files as uid 0" in receipt.error
    assert "references/setup.md" in receipt.error


class DoctorDocker(FakeDocker):
    """Answer the handful of calls `doctor` makes before it inspects profiles."""

    def __init__(self, chmod_returncode):
        super().__init__()
        self.chmod_returncode = chmod_returncode
        self.probes = []

    def server_version(self):
        return "99.0"

    def image_exists(self, image):
        return True

    def run(self, image, command, mounts, environment, timeout_seconds, **kwargs):
        self.probes.append((command, [mount.target for mount in mounts]))
        return CommandResult(self.chmod_returncode, "", "", 0.1)


@pytest.mark.parametrize(
    "chmod_returncode,expected",
    [(0, True), (1, False)],
)
def test_doctor_probes_whether_the_container_may_chmod_host_files(
    tmp_path, chmod_returncode, expected
):
    """Detection turns a twenty-minute install mystery into a named check."""

    docker = DoctorDocker(chmod_returncode)
    runner, _ = fixture(tmp_path, docker)

    checks = {label: (passed, detail) for label, passed, detail in runner.doctor()}

    passed, detail = checks["mount-permissions"]
    assert passed is expected
    command, targets = docker.probes[0]
    assert "chmod 755 /workspace/host-written" in command[-1]
    assert targets == ["/workspace"]
    if not expected:
        assert "presents bind-mounted host files as uid 0" in detail
        assert "references/setup.md" in detail


@pytest.mark.parametrize(
    "output,detected",
    [
        (
            "error Error: EPERM: operation not permitted, chmod '/workspace/a/.bin/b'",
            True,
        ),
        ("chmod: changing permissions of 'src/index.ts': Operation not permitted", True),
        # Line-anchored like the other signatures, so ordinary test output that
        # merely mentions these words cannot be mistaken for the real failure.
        ("ok 4 - rejects chmod when the operation is not permitted elsewhere", False),
        ("1 test failed: expected an operation not permitted error\nchmod works\n", False),
    ],
)
def test_host_file_chmod_signature_matches_only_real_refusals(output, detected):
    assert _host_file_chmod_detected(output, "") is detected
