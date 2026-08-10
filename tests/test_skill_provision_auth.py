import json
import os
import subprocess
import sys
from pathlib import Path

from agent_bench.scaffold import scaffold
from agent_bench.workspace import (
    BEDROCK_CREDENTIALS_FILE,
    BEDROCK_TOKEN_ENVIRONMENT_VARIABLE,
)


SCRIPT = (
    Path(__file__).parents[1]
    / "skills"
    / "bench-this"
    / "scripts"
    / "provision_auth.py"
)


def run_provision(
    repository: Path,
    home: Path,
    token: str | None,
    profile: str = "bedrock",
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    # Path.home() reads HOME on POSIX and USERPROFILE on Windows, so redirecting
    # only one of them leaves the profile in the real home on the other platform.
    environment["HOME"] = str(home)
    environment["USERPROFILE"] = str(home)
    if token is not None:
        environment["AGENT_BENCH_BEDROCK_API_KEY"] = token
    else:
        environment.pop("AGENT_BENCH_BEDROCK_API_KEY", None)
    return subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            str(repository),
            "--harness",
            "opencode",
            "--provider",
            "amazon-bedrock",
            "--profile",
            profile,
        ],
        capture_output=True,
        text=True,
        env=environment,
    )


def test_provisions_bedrock_profile_without_interactive_input(tmp_path: Path) -> None:
    repository = tmp_path / "project"
    repository.mkdir()
    scaffold(repository)
    home = tmp_path / "home"

    result = run_provision(repository, home, "fixture-token")

    assert result.returncode == 0, result.stderr
    credentials = json.loads(
        (
            home
            / ".agent-bench/auth"
            / "bedrock/opencode"
            / BEDROCK_CREDENTIALS_FILE
        ).read_text(encoding="utf-8")
    )
    assert credentials == {
        BEDROCK_TOKEN_ENVIRONMENT_VARIABLE: "fixture-token"
    }
    assert "fixture-token" not in result.stdout
    assert "fixture-token" not in result.stderr


def test_rejects_missing_bedrock_token_without_waiting(tmp_path: Path) -> None:
    repository = tmp_path / "project"
    repository.mkdir()
    scaffold(repository)

    result = run_provision(repository, tmp_path / "home", None)

    assert result.returncode != 0
    assert "AGENT_BENCH_BEDROCK_API_KEY must be supplied" in result.stderr


def test_rejects_unsafe_profile_before_writing_token(tmp_path: Path) -> None:
    repository = tmp_path / "project"
    repository.mkdir()
    scaffold(repository)

    result = run_provision(
        repository,
        tmp_path / "home",
        "fixture-token",
        "../../escape",
    )

    assert result.returncode != 0
    assert "profile must use lowercase letters" in result.stderr
    assert not (tmp_path / "escape").exists()
