"""Create sanitized historical workspaces and disposable harness homes."""

import json
import os
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Dict, Optional

from .config import AMAZON_BEDROCK_PROVIDER, CLAUDE_CODE_HARNESS, COPILOT_HARNESS
from .errors import ConfigurationError, InfrastructureError
from .models import HarnessConfig, ProjectConfig, TaskConfig


PUBLIC_TESTS_WORKSPACE_DIRECTORY = ".agent-bench-public-tests"
BEDROCK_CREDENTIALS_FILE = Path("credentials.json")
BEDROCK_TOKEN_ENVIRONMENT_VARIABLE = "AWS_BEARER_TOKEN_BEDROCK"
# Claude Code resolves its state from HOME, so the profile mirrors the real
# layout and the runner copies it straight into the disposable home.
CLAUDE_CODE_CREDENTIALS_FILE = Path(".claude") / ".credentials.json"


def _reject_symlinks(root: Path, label: str) -> None:
    """Prevent benchmark-owned files from smuggling host paths into a container."""

    if not root.exists():
        return
    if root.is_symlink():
        raise ConfigurationError(f"{label} is a symlink: {root}")
    for path in root.rglob("*"):
        if path.is_symlink():
            raise ConfigurationError(f"{label} contains a symlink: {path}")


def copy_contents(source: Path, destination: Path, label: str) -> None:
    """Overlay a trusted directory while rejecting symlink-based path escapes."""

    if not source.exists():
        return
    if not source.is_dir():
        raise ConfigurationError(f"{label} must be a directory: {source}")
    _reject_symlinks(source, label)
    destination.mkdir(parents=True, exist_ok=True)
    for child in source.iterdir():
        # Git placeholders preserve intentionally empty configuration directories but
        # must not become solver-visible workspace or harness files.
        if child.name == ".gitkeep":
            continue
        target = destination / child.name
        if child.is_dir():
            shutil.copytree(
                child,
                target,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(".gitkeep"),
            )
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(child, target)


def export_commit(repository: Path, commit: str, destination: Path) -> None:
    """Export a commit without Git metadata and remove historical benchmark files."""

    destination.mkdir(parents=True, exist_ok=True)
    # Windows opens NamedTemporaryFile exclusively, so `git archive` cannot write to
    # a still-open handle. A scratch directory hands git a closed path on every OS.
    with tempfile.TemporaryDirectory(prefix="agent-bench-archive-") as scratch:
        archive_path = Path(scratch) / "export.tar"
        result = subprocess.run(
            ["git", "archive", "--format=tar", f"--output={archive_path}", commit],
            cwd=str(repository),
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise InfrastructureError(
                f"git archive failed for {commit}: {result.stderr.strip()}"
            )
        with tarfile.open(archive_path) as tar:
            # Validate every member before extraction so a partial unsafe tree is
            # never left behind if a malformed archive path is encountered.
            root = destination.resolve()
            for member in tar.getmembers():
                target = (destination / member.name).resolve()
                if os.path.commonpath((str(root), str(target))) != str(root):
                    raise InfrastructureError(f"unsafe archive member: {member.name}")
            tar.extractall(destination)
    shutil.rmtree(destination / "benchmarks", ignore_errors=True)
    assert_sanitized_workspace(destination)


def assert_sanitized_workspace(workspace: Path) -> None:
    """Fail closed if source history or benchmark-private files survived export."""

    forbidden = []
    for path in workspace.rglob("*"):
        if path.name == ".git" or path.relative_to(workspace).parts[0] == "benchmarks":
            forbidden.append(path)
    if forbidden:
        names = ", ".join(str(path.relative_to(workspace)) for path in forbidden[:5])
        raise InfrastructureError(f"snapshot contains private benchmark metadata: {names}")


def prepare_workspace(project: ProjectConfig, task: TaskConfig, config: HarnessConfig, destination: Path) -> None:
    """Build the exact solver-visible tree from history plus public overlays."""

    export_commit(project.root, task.base_commit, destination)
    copy_contents(config.workspace_config, destination, "workspace_config")
    copy_contents(task.public_directory, destination, "public_directory")
    assert_sanitized_workspace(destination)


def stage_public_tests(task: TaskConfig, destination: Path) -> None:
    """Expose an exact public-test copy after setup and immediately before solving."""

    public_tests = destination / PUBLIC_TESTS_WORKSPACE_DIRECTORY
    if public_tests.exists():
        raise ConfigurationError(
            f"reserved public test path already exists: {PUBLIC_TESTS_WORKSPACE_DIRECTORY}"
        )
    copy_contents(task.public_tests_directory, public_tests, "public_tests_directory")


def prepare_evaluator_workspace(candidate: Path, destination: Path) -> None:
    """Create a disposable candidate copy for isolated evaluator setup."""

    # Preserve links rather than following a solver-created link outside the workspace.
    shutil.copytree(candidate, destination, symlinks=True)
    shutil.rmtree(destination / PUBLIC_TESTS_WORKSPACE_DIRECTORY, ignore_errors=True)


def public_test_snapshot(task: TaskConfig, workspace: Path) -> Dict[str, bytes]:
    """Capture supplied test files immediately before the solver can edit them."""

    visible = workspace / PUBLIC_TESTS_WORKSPACE_DIRECTORY
    return {
        path.relative_to(visible).as_posix(): path.read_bytes()
        for path in sorted(visible.rglob("*"))
        if path.is_file()
    }


def public_test_mutations(
    snapshot: Dict[str, bytes], workspace: Path
) -> tuple[list[str], list[str]]:
    """Report supplied public test files changed or deleted by the solver."""

    visible = workspace / PUBLIC_TESTS_WORKSPACE_DIRECTORY
    modified = []
    deleted = []
    for relative, content in snapshot.items():
        target = visible / relative
        if not target.is_file():
            deleted.append(relative)
        elif content != target.read_bytes():
            modified.append(relative)
    return modified, deleted


def auth_profile_root(profile: str, harness: str, auth_root: Optional[Path] = None) -> Path:
    """Resolve one narrowly scoped external credential profile."""

    base = auth_root or Path.home() / ".agent-bench" / "auth"
    return base.expanduser().resolve() / profile / harness


def store_bedrock_api_key(
    profile_name: str,
    token: str,
    auth_root: Optional[Path] = None,
) -> Path:
    """Atomically replace one runner-owned Bedrock bearer-token profile."""

    if not token or token.isspace() or "\n" in token or "\r" in token:
        raise ConfigurationError("Amazon Bedrock API key must be one non-empty line")
    profile = auth_profile_root(profile_name, "opencode", auth_root)
    if profile.exists():
        _reject_symlinks(profile, "auth_profile")
        files = sorted(
            path.relative_to(profile) for path in profile.rglob("*") if path.is_file()
        )
        if files not in ([], [BEDROCK_CREDENTIALS_FILE]):
            raise ConfigurationError(
                f"refusing to replace broadened authentication profile: {profile}"
            )
    profile.mkdir(parents=True, exist_ok=True)
    profile.chmod(0o700)
    destination = profile / BEDROCK_CREDENTIALS_FILE
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=profile,
            prefix=".credentials-",
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(
                {BEDROCK_TOKEN_ENVIRONMENT_VARIABLE: token},
                handle,
                separators=(",", ":"),
            )
            handle.write("\n")
        temporary.chmod(0o600)
        temporary.replace(destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return profile


def validate_auth_profile(config: HarnessConfig, auth_root: Optional[Path] = None) -> Path:
    """Reject missing, linked, or broadened credential profiles before a run."""

    profile = auth_profile_root(config.auth_profile, config.harness, auth_root)
    if not profile.is_dir():
        raise InfrastructureError(
            f"authentication profile not found: {profile}; run `agent-bench auth login` first"
        )
    _reject_symlinks(profile, "auth_profile")
    if config.harness == "opencode" and config.provider == AMAZON_BEDROCK_PROVIDER:
        files = sorted(
            path.relative_to(profile) for path in profile.rglob("*") if path.is_file()
        )
        if files != [BEDROCK_CREDENTIALS_FILE]:
            raise ConfigurationError(
                f"Amazon Bedrock auth profile contains unexpected files: {profile}; "
                "run auth login again"
            )
        try:
            credentials = json.loads(
                (profile / BEDROCK_CREDENTIALS_FILE).read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigurationError(
                f"invalid Amazon Bedrock credential file: "
                f"{profile / BEDROCK_CREDENTIALS_FILE}"
            ) from exc
        token = (
            credentials.get(BEDROCK_TOKEN_ENVIRONMENT_VARIABLE)
            if isinstance(credentials, dict)
            and set(credentials) == {BEDROCK_TOKEN_ENVIRONMENT_VARIABLE}
            else None
        )
        if (
            not isinstance(token, str)
            or not token
            or token.isspace()
            or "\n" in token
            or "\r" in token
        ):
            raise ConfigurationError(
                "Amazon Bedrock auth profile must contain one valid bearer token"
            )
        return profile
    if config.harness == "opencode":
        relative_auth = Path(".local/share/opencode/auth.json")
        files = sorted(path.relative_to(profile) for path in profile.rglob("*") if path.is_file())
        if files != [relative_auth]:
            raise ConfigurationError(
                f"OpenCode auth profile contains unexpected files: {profile}; run auth login again"
            )
        try:
            credentials = json.loads(
                (profile / relative_auth).read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigurationError(f"invalid OpenCode credential file: {profile / relative_auth}") from exc
        if not isinstance(credentials, dict) or set(credentials) != {config.provider}:
            raise ConfigurationError(
                f"OpenCode auth profile must contain only provider {config.provider!r}"
            )
    return profile


def auth_environment(
    config: HarnessConfig,
    auth_root: Optional[Path] = None,
) -> Dict[str, str]:
    """Return provider secrets that must be injected instead of staged as files."""

    if config.harness != "opencode" or config.provider != AMAZON_BEDROCK_PROVIDER:
        return {}
    profile = validate_auth_profile(config, auth_root)
    credentials = json.loads(
        (profile / BEDROCK_CREDENTIALS_FILE).read_text(encoding="utf-8")
    )
    return {
        BEDROCK_TOKEN_ENVIRONMENT_VARIABLE: credentials[
            BEDROCK_TOKEN_ENVIRONMENT_VARIABLE
        ]
    }


def stage_home(
    config: HarnessConfig,
    destination: Path,
    auth_root: Optional[Path] = None,
    require_auth: bool = True,
) -> None:
    """Copy only selected credentials and harness config into a disposable home."""

    destination.mkdir(parents=True, exist_ok=True)
    profile = auth_profile_root(config.auth_profile, config.harness, auth_root)
    if require_auth:
        validate_auth_profile(config, auth_root)
    # Bedrock consumes a bearer-token environment variable. Keeping its runner
    # credential file out of HOME prevents OpenCode from treating it as config.
    if (
        profile.exists()
        and not (
            config.harness == "opencode"
            and config.provider == AMAZON_BEDROCK_PROVIDER
        )
    ):
        copy_contents(profile, destination, "auth_profile")

    # Harness configuration overlays copied auth state so an auth profile cannot
    # silently replace the experiment's selected settings.
    if config.harness == COPILOT_HARNESS:
        config_target = destination / ".copilot"
    elif config.harness == CLAUDE_CODE_HARNESS:
        config_target = destination / ".claude"
    else:
        config_target = destination / ".config" / "opencode"
    copy_contents(config.harness_config, config_target, "harness_config")
