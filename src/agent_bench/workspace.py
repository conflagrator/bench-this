"""Create sanitized historical workspaces and disposable harness homes."""

import contextlib
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Dict, Iterator, Optional

from .config import AMAZON_BEDROCK_PROVIDER, CLAUDE_CODE_HARNESS, COPILOT_HARNESS
from .docker import DockerEngine, Mount
from .errors import ConfigurationError, InfrastructureError
from .models import HarnessConfig, ProjectConfig, TaskConfig


PUBLIC_TESTS_WORKSPACE_DIRECTORY = ".agent-bench-public-tests"

# Streaming the tree through `tar` rather than copying entry by entry, measured
# against a real 237709-file, 1.9 GB installed workspace on a Docker Desktop bind
# mount: `cp -a` moved 29 files/s where `tar` moved 46, i.e. 138 minutes against
# 87 for the whole tree. The list comes from `find` so only the top-level entries
# are archived, never `.` itself: the destination is a host-provided directory
# whose mode and timestamps the container may not be able to set.
#
# `sh` has no `pipefail`, and a pipeline reports only its last command, so a
# failure in the reading `tar` would otherwise be silently discarded. The
# sentinel makes it visible.
COPY_TREE_COMMAND = (
    "set -eu; cd /source; "
    "{ find . -mindepth 1 -maxdepth 1 -printf '%P\\n' | tar -cf - -T - "
    "|| echo failed > /tmp/source.failed; } | tar -C /destination -xf -; "
    "if [ -f /tmp/source.failed ]; then echo 'reading the candidate tree failed' >&2; exit 1; fi"
)
BEDROCK_CREDENTIALS_FILE = Path("credentials.json")
BEDROCK_TOKEN_ENVIRONMENT_VARIABLE = "AWS_BEARER_TOKEN_BEDROCK"
# Claude Code resolves its state from HOME, so the profile mirrors the real
# layout and the runner copies it straight into the disposable home.
CLAUDE_CODE_CREDENTIALS_FILE = Path(".claude") / ".credentials.json"


def remove_tree(path: Path) -> None:
    """Delete a tree that may hold container-created links, without ever raising.

    A package manager run inside the container links workspace packages as
    directory symlinks, for example `node_modules/@scope/<pkg>` -> `../../<pkg>`.
    Docker Desktop materializes those on NTFS as reparse points carrying the Linux
    symlink tag 0xa000001d, which Windows does not present as a symlink. Measured
    on such an entry: `st_reparse_tag` is 0xa000001d, `os.path.islink()` is False,
    `stat.S_ISDIR` on the lstat mode is True, and the mode is 0o40777. `shutil` and
    `os.scandir` branch on exactly that view, so `shutil.rmtree` treats the link as
    a real directory, recurses into it, and fails with

        OSError: [WinError 1920] ... node_modules\\@scope\\pkg

    `rmdir /s /q` deletes reparse points without following them and cleared the
    same tree where `rmtree` raised, so it runs first on Windows. Removal is
    best-effort by design: losing a temporary directory must never fail a run
    whose measured phases already completed.
    """

    if os.name == "nt":
        try:
            subprocess.run(
                ["cmd", "/c", "rmdir", "/s", "/q", str(path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except OSError:
            # An unavailable helper still leaves the fallback below, and a
            # best-effort removal must not raise on the way to it.
            pass
    try:
        shutil.rmtree(path, ignore_errors=True)
    except OSError:
        # `ignore_errors` already absorbs the walk, so reaching this means
        # something stranger. Cleanup runs in a `finally`, where raising would
        # replace the caller's real failure with this one -- which is how a
        # passing phase came to be reported as an infrastructure error.
        pass


@contextlib.contextmanager
def installed_workspace(
    prefix: str,
    durations: Optional[Dict[str, float]] = None,
    key: str = "workspace_cleanup",
) -> Iterator[str]:
    """Yield a temporary directory able to survive holding an installed tree.

    `tempfile.TemporaryDirectory` cleans up with `shutil.rmtree`, so its
    `__exit__` raises on the tree described in `remove_tree`. That exception
    escaped after a phase had already succeeded, which recorded a fully passing
    base phase as an `infrastructure_error` with the reference phase never
    starting.

    Discarding an installed dependency tree is not free -- measured against a
    real 888-package workspace on a busy Windows host it ran for minutes, between
    phases, where no phase duration accounted for it and the run simply looked
    stalled. Pass `durations` to record it alongside the measured phases.
    """

    temp = tempfile.mkdtemp(prefix=prefix)
    try:
        yield temp
    finally:
        started = time.monotonic()
        remove_tree(Path(temp))
        if durations is not None:
            durations[key] = time.monotonic() - started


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


def prepare_evaluator_workspace(
    candidate: Path,
    destination: Path,
    docker: DockerEngine,
    image: str,
    timeout_seconds: int,
) -> None:
    """Create a disposable candidate copy for isolated evaluator setup.

    The copy runs inside the container, because the candidate tree has had setup
    run in it and therefore holds whatever links the project's package manager
    created. `shutil.copytree(symlinks=True)` cannot reproduce those on Windows:
    against a container-created `node_modules/@scope/pkg`, `DirEntry.is_symlink()`
    reports False so copytree declines to copy it as a link, every way of opening
    the entry then fails with `[WinError 1920]`, and `os.readlink` reports "not a
    symbolic link", so the host cannot even recover the link target. See
    `remove_tree` for why Windows presents the entry that way.

    Copying with the same tool that created the tree also keeps the evaluator
    workspace identical on every host, which a host-side copy did not: ownership
    and link resolution would otherwise differ by platform inside a measurement
    the benchmark is supposed to hold constant.

    `timeout_seconds` needs to exceed the project's setup budget rather than
    match it. Measured on one real project, a cold install wrote the tree in
    3590 s while copying it back took an estimated 5200 s: traversing 237709
    files over a bind mount costs more than creating them did, because the
    install streams downloads while the copy pays a per-file round trip in both
    directions. Sizing this to the setup timeout would have failed the copy on a
    project whose setup fits comfortably inside its own budget.
    """

    destination.mkdir(parents=True, exist_ok=True)
    result = docker.run(
        image,
        ["/bin/sh", "-lc", COPY_TREE_COMMAND],
        [Mount(candidate, "/source", True), Mount(destination, "/destination")],
        {},
        timeout_seconds,
        workdir="/",
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or "no output"
        raise InfrastructureError(f"copying the candidate workspace failed: {detail}")
    remove_tree(destination / PUBLIC_TESTS_WORKSPACE_DIRECTORY)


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
