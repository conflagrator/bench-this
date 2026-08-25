import subprocess
from pathlib import Path

import pytest

from conftest import REQUIRES_SYMLINKS

from agent_bench import workspace as workspace_module
from agent_bench.errors import ConfigurationError, InfrastructureError
from agent_bench.models import (
    CommandResult,
    Defaults,
    HarnessConfig,
    ImageConfig,
    ProjectConfig,
    TaskConfig,
)
from agent_bench.workspace import (
    PUBLIC_TESTS_WORKSPACE_DIRECTORY,
    copy_contents,
    export_commit,
    installed_workspace,
    prepare_evaluator_workspace,
    prepare_workspace,
    public_test_mutations,
    public_test_snapshot,
    remove_tree,
    stage_public_tests,
    stage_home,
)


def test_installed_workspace_creates_and_removes_its_directory():
    with installed_workspace("agent-bench-fixture-") as temp:
        created = Path(temp)
        assert created.is_dir()
        (created / "nested").mkdir()
        (created / "nested" / "file.txt").write_text("content\n", encoding="utf-8")

    assert not created.exists()


def test_workspace_removal_uses_the_windows_helper_and_never_raises(tmp_path, monkeypatch):
    """A failed cleanup must not fail a run whose measured phases already passed.

    Exercised on every platform by forcing the Windows branch: `shutil.rmtree`
    cannot delete the reparse points Docker Desktop creates for container-made
    links, so removal shells out first, and even an unavailable helper has to
    fall through rather than propagate.
    """

    monkeypatch.setattr(workspace_module.os, "name", "nt")
    invocations = []

    def unavailable(args, **kwargs):
        invocations.append(args)
        raise FileNotFoundError("cmd is not available")

    monkeypatch.setattr(workspace_module.subprocess, "run", unavailable)
    target = tmp_path / "tree" / "nested"
    target.mkdir(parents=True)
    (target / "file.txt").write_text("content\n", encoding="utf-8")

    remove_tree(tmp_path / "tree")

    assert invocations == [["cmd", "/c", "rmdir", "/s", "/q", str(tmp_path / "tree")]]
    assert not (tmp_path / "tree").exists()


def test_installed_workspace_reports_the_body_error_not_a_cleanup_error(monkeypatch):
    """The failure a caller cares about must survive an unremovable directory."""

    monkeypatch.setattr(
        workspace_module.shutil,
        "rmtree",
        lambda *args, **kwargs: (_ for _ in ()).throw(OSError(22, "cannot access")),
    )

    with pytest.raises(ValueError, match="body failed"):
        with installed_workspace("agent-bench-fixture-"):
            raise ValueError("body failed")


class RecordingDocker:
    """Emulate the container-side copy the evaluator workspace now goes through."""

    def __init__(self, returncode=0, stderr=""):
        self.calls = []
        self.returncode = returncode
        self.stderr = stderr

    def run(self, image, command, mounts, environment, timeout_seconds, **kwargs):
        mounts = list(mounts)
        self.calls.append((image, command, mounts, timeout_seconds, kwargs))
        if self.returncode == 0:
            targets = {mount.target: mount.source for mount in mounts}
            for child in targets["/source"].iterdir():
                destination = targets["/destination"] / child.name
                if child.is_dir():
                    workspace_module.shutil.copytree(child, destination, symlinks=True)
                else:
                    workspace_module.shutil.copy2(child, destination)
        return CommandResult(self.returncode, "", self.stderr, 0.1)


def test_evaluator_workspace_is_copied_inside_the_container(tmp_path):
    """A host copy cannot reproduce links a container-side package manager made."""

    candidate = tmp_path / "candidate"
    (candidate / "src").mkdir(parents=True)
    (candidate / "src" / "app.txt").write_text("code\n", encoding="utf-8")
    public_tests = candidate / PUBLIC_TESTS_WORKSPACE_DIRECTORY
    public_tests.mkdir()
    (public_tests / "run.sh").write_text("public tests\n", encoding="utf-8")
    destination = tmp_path / "evaluator"
    docker = RecordingDocker()

    prepare_evaluator_workspace(candidate, destination, docker, "fixture-image", 900)

    image, command, mounts, timeout, _ = docker.calls[0]
    targets = {mount.target: mount for mount in mounts}
    assert image == "fixture-image"
    assert targets["/source"].readonly and not targets["/destination"].readonly
    # Only top-level entries are archived, never "." itself: the destination is
    # host-provided and the container may not be able to set its mode.
    assert "-mindepth 1 -maxdepth 1" in command[-1]
    assert "tar -cf -" in command[-1] and "tar -C /destination -xf -" in command[-1]
    # The copy is bulk I/O over the tree the install wrote, so it inherits
    # the project's own setup budget rather than a separate magic number.
    assert timeout == 900
    assert (destination / "src" / "app.txt").read_text(encoding="utf-8") == "code\n"
    assert not (destination / PUBLIC_TESTS_WORKSPACE_DIRECTORY).exists()


def test_evaluator_workspace_copy_failure_is_reported(tmp_path):
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    docker = RecordingDocker(returncode=1, stderr="cp: cannot stat")

    with pytest.raises(InfrastructureError, match="cp: cannot stat"):
        prepare_evaluator_workspace(candidate, tmp_path / "evaluator", docker, "fixture", 900)


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def test_snapshot_excludes_git_and_benchmarks(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "fixture@example.com")
    git(repo, "config", "user.name", "Fixture")
    (repo / "app.txt").write_text("base\n")
    (repo / "benchmarks").mkdir()
    (repo / "benchmarks/secret.txt").write_text("hidden\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    commit = git(repo, "rev-parse", "HEAD")

    output = tmp_path / "output"
    export_commit(repo, commit, output)
    assert (output / "app.txt").exists()
    assert not (output / ".git").exists()
    assert not (output / "benchmarks").exists()


def test_copy_contents_ignores_gitkeep_placeholders(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / ".gitkeep").write_text("")
    (source / "settings.json").write_text("{}")
    (source / "nested").mkdir()
    (source / "nested/.gitkeep").write_text("")

    destination = tmp_path / "destination"
    copy_contents(source, destination, "fixture")

    assert not (destination / ".gitkeep").exists()
    assert (destination / "settings.json").read_text() == "{}"
    assert not (destination / "nested/.gitkeep").exists()


@REQUIRES_SYMLINKS
def test_copy_contents_rejects_symlinked_source_directory(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    source = tmp_path / "source"
    source.symlink_to(target, target_is_directory=True)

    with pytest.raises(ConfigurationError, match="is a symlink"):
        copy_contents(source, tmp_path / "destination", "fixture")


def test_public_tests_are_visible_and_final_mutations_are_reported(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "fixture@example.com")
    git(repo, "config", "user.name", "Fixture")
    (repo / "app.txt").write_text("base\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "base")
    commit = git(repo, "rev-parse", "HEAD")

    task_root = tmp_path / "task"
    public_tests = task_root / "public-tests"
    public_tests.mkdir(parents=True)
    (public_tests / "run.sh").write_text("original\n")
    (public_tests / "case.txt").write_text("case\n")
    public = task_root / "public"
    public.mkdir()
    hidden = task_root / "hidden"
    hidden.mkdir()
    prompt = task_root / "prompt.md"
    prompt.write_text("Solve it.\n")
    task = TaskConfig(
        root=task_root,
        id="demo",
        base_commit=commit,
        reference_commit=commit,
        prompt_path=prompt,
        public_directory=public,
        hidden_tests_directory=hidden,
        test_command="hidden",
        solver_timeout_seconds=None,
        public_tests_directory=public_tests,
        public_test_command="public",
        public_test_groups=["basic"],
        requirement_groups=["hidden-basic"],
    )
    config_root = tmp_path / "config"
    harness = config_root / "harness"
    overlay = config_root / "workspace"
    harness.mkdir(parents=True)
    overlay.mkdir()
    config = HarnessConfig(
        config_root, "demo", "copilot", "model", harness, overlay, "work", []
    )
    project = ProjectConfig(
        repo,
        tmp_path / "benchmarks",
        ImageConfig("fixture", tmp_path / "Dockerfile"),
        "setup",
        Defaults(),
    )

    workspace = tmp_path / "workspace"
    prepare_workspace(project, task, config, workspace)
    stage_public_tests(task, workspace)
    visible = workspace / PUBLIC_TESTS_WORKSPACE_DIRECTORY
    assert (visible / "run.sh").read_text() == "original\n"
    snapshot = public_test_snapshot(task, workspace)
    (visible / "run.sh").write_text("changed\n")
    (visible / "case.txt").unlink()

    assert public_test_mutations(snapshot, workspace) == (["run.sh"], ["case.txt"])


def test_stage_home_uses_only_selected_profile_and_config(tmp_path):
    root = tmp_path / "config"
    (root / "harness").mkdir(parents=True)
    (root / "harness/settings.json").write_text("{}")
    auth = tmp_path / "auth"
    selected = auth / "work" / "copilot" / ".copilot"
    selected.mkdir(parents=True)
    (selected / "token.json").write_text("secret")
    other = auth / "personal" / "copilot" / ".copilot"
    other.mkdir(parents=True)
    (other / "personal-token.json").write_text("do-not-copy")
    config = HarnessConfig(
        root=root,
        id="copilot",
        harness="copilot",
        model="fixed",
        harness_config=root / "harness",
        workspace_config=root / "workspace",
        auth_profile="work",
        arguments=[],
    )

    home = tmp_path / "home"
    stage_home(config, home, auth)
    assert (home / ".copilot/token.json").read_text() == "secret"
    assert (home / ".copilot/settings.json").exists()
    assert not (home / ".copilot/personal-token.json").exists()


def test_stage_home_places_claude_code_config_under_dot_claude(tmp_path):
    root = tmp_path / "config"
    (root / "harness").mkdir(parents=True)
    (root / "harness/settings.json").write_text('{"model":"ignored"}')
    auth = tmp_path / "auth"
    # Claude Code resolves its state from HOME, so the profile mirrors that layout.
    selected = auth / "work" / "claude-code" / ".claude"
    selected.mkdir(parents=True)
    (selected / ".credentials.json").write_text("secret")
    config = HarnessConfig(
        root=root,
        id="claude-code",
        harness="claude-code",
        model="claude-sonnet-4-6",
        harness_config=root / "harness",
        workspace_config=root / "workspace",
        auth_profile="work",
        arguments=[],
    )

    home = tmp_path / "home"
    stage_home(config, home, auth)
    assert (home / ".claude/.credentials.json").read_text() == "secret"
    assert (home / ".claude/settings.json").exists()
    assert not (home / ".config/opencode").exists()


@REQUIRES_SYMLINKS
def test_stage_home_rejects_symlinked_auth(tmp_path):
    root = tmp_path / "config"
    (root / "harness").mkdir(parents=True)
    auth_dir = tmp_path / "auth/work/copilot"
    auth_dir.mkdir(parents=True)
    (auth_dir / "leak").symlink_to(Path.home())
    config = HarnessConfig(
        root=root,
        id="copilot",
        harness="copilot",
        model="fixed",
        harness_config=root / "harness",
        workspace_config=root / "workspace",
        auth_profile="work",
        arguments=[],
    )
    with pytest.raises(ConfigurationError, match="symlink"):
        stage_home(config, tmp_path / "home", tmp_path / "auth")
