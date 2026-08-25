"""Opt-in tests for security properties that require a running Docker daemon."""

import os
from pathlib import Path

import pytest

from agent_bench.docker import DockerEngine, Mount
from agent_bench.workspace import prepare_evaluator_workspace, remove_tree


IMAGE = os.environ.get("AGENT_BENCH_TEST_IMAGE", "project-agent-benchmark-smoke")

REQUIRES_DOCKER = pytest.mark.skipif(
    os.environ.get("AGENT_BENCH_DOCKER_TESTS") != "1",
    reason="set AGENT_BENCH_DOCKER_TESTS=1 to exercise the local Docker daemon",
)

#: A package manager linking workspace packages produces exactly this shape, and
#: it is what Windows materializes as an untraversable reparse point.
LINKED_WORKSPACE = (
    "set -eu; cd /workspace; mkdir -p pkg/src node_modules/@scope; "
    "echo 'export const x = 1;' > pkg/src/index.ts; echo dot > .dotfile; "
    "ln -s ../../pkg node_modules/@scope/pkg"
)


@REQUIRES_DOCKER
def test_installed_workspace_is_removable_after_a_container_links_into_it(tmp_path: Path):
    """`shutil.rmtree` cannot delete container-created links on Windows."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    engine = DockerEngine()

    created = engine.run(
        IMAGE, ["/bin/sh", "-lc", LINKED_WORKSPACE], [Mount(workspace, "/workspace")], {}, 60
    )
    assert created.returncode == 0, created.stderr

    remove_tree(workspace)

    assert not workspace.exists()


@REQUIRES_DOCKER
def test_evaluator_workspace_copy_preserves_container_created_links(tmp_path: Path):
    """The copy has to reproduce links the host cannot even read."""

    candidate = tmp_path / "candidate"
    destination = tmp_path / "evaluator"
    candidate.mkdir()
    engine = DockerEngine()
    created = engine.run(
        IMAGE, ["/bin/sh", "-lc", LINKED_WORKSPACE], [Mount(candidate, "/workspace")], {}, 60
    )
    assert created.returncode == 0, created.stderr

    prepare_evaluator_workspace(candidate, destination, engine, IMAGE, 300)

    # Only a container can read the result back, for the same reason.
    verified = engine.run(
        IMAGE,
        [
            "/bin/sh",
            "-lc",
            "set -eu; test \"$(readlink /workspace/node_modules/@scope/pkg)\" = ../../pkg; "
            "test \"$(cat /workspace/node_modules/@scope/pkg/src/index.ts)\" "
            "= 'export const x = 1;'; test -f /workspace/.dotfile",
        ],
        [Mount(destination, "/workspace", readonly=True)],
        {},
        60,
    )
    assert verified.returncode == 0, verified.stderr
    remove_tree(candidate)
    remove_tree(destination)


@REQUIRES_DOCKER
def test_container_may_chmod_a_host_written_file(tmp_path: Path):
    """Package managers chmod files they did not create; the runner must allow it."""

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "host-written").write_text("probe\n", encoding="utf-8")

    result = DockerEngine().run(
        IMAGE,
        ["/bin/sh", "-lc", "chmod 755 /workspace/host-written"],
        [Mount(workspace, "/workspace")],
        {},
        60,
    )

    assert result.returncode == 0, result.stderr


@REQUIRES_DOCKER
def test_hidden_tests_are_mounted_only_after_solver_exit(tmp_path: Path):
    """Prove the real solver mount cannot see files introduced for evaluation."""

    workspace = tmp_path / "workspace"
    evaluator = tmp_path / "evaluator"
    workspace.mkdir()
    evaluator.mkdir()
    (evaluator / "hidden-marker").write_text("private\n", encoding="utf-8")
    engine = DockerEngine()

    solver = engine.run(
        IMAGE,
        [
            "/bin/sh",
            "-lc",
            "test ! -e /evaluator/hidden-marker && printf solved > /workspace/answer.txt",
        ],
        [Mount(workspace, "/workspace")],
        {"HOME": "/tmp/solver-home"},
        30,
        network="none",
    )
    assert solver.returncode == 0, solver.stderr

    evaluator_run = engine.run(
        IMAGE,
        [
            "/bin/sh",
            "-lc",
            "test -f /evaluator/hidden-marker && test -f /workspace/answer.txt",
        ],
        [
            Mount(workspace, "/workspace"),
            Mount(evaluator, "/evaluator", readonly=True),
        ],
        {"HOME": "/tmp/evaluator-home"},
        30,
        network="none",
    )
    assert evaluator_run.returncode == 0, evaluator_run.stderr

