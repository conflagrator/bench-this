import os
import stat
import textwrap

import pytest

from conftest import REQUIRES_POSIX_SHELL, write_fake_docker

from agent_bench.docker import DockerEngine, container_user
from agent_bench.errors import CommandTimeout, InfrastructureError


# U+201D encodes as e2 80 9d. Byte 0x9d is undefined in cp1252, so decoding this
# with the host locale on a non-UTF-8 Windows console raised UnicodeDecodeError
# inside the log-consumer thread and killed it.
CURLY_QUOTE = "”"


def test_container_output_decodes_as_utf8_regardless_of_host_locale(tmp_path):
    """Tool output is UTF-8; decoding it with the host locale killed the run."""

    docker = write_fake_docker(
        tmp_path,
        textwrap.dedent(
            """
            import sys

            sys.stdout.buffer.write("done \\u201d ok\\n".encode("utf-8"))
            sys.stdout.buffer.flush()
            # A byte that is invalid under both cp1252 and strict UTF-8: without
            # errors="replace" this raises rather than degrading to U+FFFD.
            sys.stderr.buffer.write(b"\\x9d partial\\n")
            sys.stderr.buffer.flush()
            """
        ),
    )
    stdout_log = tmp_path / "stdout.log"
    stderr_log = tmp_path / "stderr.log"

    result = DockerEngine(docker).run(
        "fixture",
        ["command"],
        [],
        {},
        timeout_seconds=60,
        stdout_path=stdout_log,
        stderr_path=stderr_log,
    )

    assert result.returncode == 0
    # Reaching these at all proves the consumer threads survived the decode.
    assert result.stdout == f"done {CURLY_QUOTE} ok\n"
    assert result.stderr == "� partial\n"
    assert stdout_log.read_text(encoding="utf-8") == f"done {CURLY_QUOTE} ok\n"
    assert stderr_log.read_text(encoding="utf-8") == "� partial\n"


def test_build_failure_reports_non_ascii_output_without_crashing(tmp_path):
    """BuildKit progress is the most likely place for non-ASCII to appear."""

    docker = write_fake_docker(
        tmp_path,
        textwrap.dedent(
            """
            import sys

            sys.stderr.buffer.write("failed \\u201d step\\n".encode("utf-8"))
            sys.exit(1)
            """
        ),
    )

    with pytest.raises(InfrastructureError) as failure:
        DockerEngine(docker).build("image", tmp_path / "Dockerfile", tmp_path)

    assert CURLY_QUOTE in str(failure.value)


def test_windows_runs_as_the_uid_that_owns_bind_mounted_files():
    """Docker Desktop presents host files as uid 0, and only their owner may chmod them."""

    if os.name == "nt":
        assert container_user() == "0:0"
    else:
        assert container_user() == f"{os.getuid()}:{os.getgid()}"


@REQUIRES_POSIX_SHELL
def test_streamed_logs_survive_timeout_and_report_quota(tmp_path):
    """Partial provider output must remain available after forced container removal."""

    docker = tmp_path / "fake-docker"
    docker.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = rm ]; then exit 0; fi\n"
        "echo started\n"
        "echo 'usage limit reached' >&2\n"
        "sleep 2\n",
        encoding="utf-8",
    )
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)
    stdout = tmp_path / "stdout.log"
    stderr = tmp_path / "stderr.log"

    with pytest.raises(CommandTimeout, match="quota or usage limit detected"):
        DockerEngine(str(docker)).run(
            "fixture",
            ["command"],
            [],
            {},
            timeout_seconds=1,
            stdout_path=stdout,
            stderr_path=stderr,
        )

    assert stdout.read_text(encoding="utf-8") == "started\n"
    assert stderr.read_text(encoding="utf-8") == "usage limit reached\n"


@REQUIRES_POSIX_SHELL
def test_secret_environment_value_is_not_placed_in_docker_arguments(tmp_path):
    """Forward provider secrets by name so process arguments cannot expose values."""

    docker = tmp_path / "fake-docker"
    docker.write_text(
        "#!/bin/sh\n"
        "case \"$*\" in *fixture-secret*) exit 9;; esac\n"
        "test \"$AWS_BEARER_TOKEN_BEDROCK\" = fixture-secret\n",
        encoding="utf-8",
    )
    docker.chmod(docker.stat().st_mode | stat.S_IXUSR)

    result = DockerEngine(str(docker)).run(
        "fixture",
        ["command"],
        [],
        {},
        timeout_seconds=5,
        secret_environment={"AWS_BEARER_TOKEN_BEDROCK": "fixture-secret"},
    )

    assert result.returncode == 0
