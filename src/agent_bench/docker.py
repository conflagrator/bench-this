"""Minimal Docker CLI wrapper with explicit mounts, environment, and cleanup."""

import os
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional

from .errors import CommandTimeout, InfrastructureError
from .models import CommandResult


# Containers emit UTF-8. Text mode without an explicit encoding decodes with
# locale.getpreferredencoding(False) instead, which on a non-UTF-8 Windows host is
# cp1252 -- a codec that leaves 0x81, 0x8D, 0x8F, 0x90 and 0x9D undefined. A single
# typographic character in tool output was therefore enough to kill the log
# consumer thread outright:
#   UnicodeDecodeError: 'charmap' codec can't decode byte 0x9d ... <undefined>
# Piping U+201D (e2 80 9d) through the streaming call below reproduces it under
# cp1252 and decodes cleanly as UTF-8, so the container output was valid and the
# host-side decoder was wrong. `replace` keeps a stray non-UTF-8 byte from ever
# failing a run over output that is only ever read as diagnostics.
TEXT_PIPE = {"text": True, "encoding": "utf-8", "errors": "replace"}


# Windows has no numeric user identity, so os.getuid does not exist there, and
# Docker Desktop does not map bind-mount ownership back to the host user: it
# presents every host-provided file as uid 0 gid 0 mode 0777. POSIX chmod needs
# the effective UID to own the file or to hold CAP_FOWNER, so a container running
# as a conventional non-root UID can write and delete host files but cannot chmod
# them. That aborts ordinary installs -- yarn's linkBin does symlink() then
# chmod(dest, '755'), and chmod follows the link onto a repository file:
#   error Error: EPERM: operation not permitted, chmod '.../.bin/aggregate-generator'
# Adding --cap-add=FOWNER does not help. Capabilities only reach a root process,
# so the container's effective set was measured as empty either way:
#   --user 1000:1000 --cap-drop=ALL                 CapEff 0000000000000000
#   --user 1000:1000 --cap-drop=ALL --cap-add=FOWNER CapEff 0000000000000000
# Running as the UID that already owns the mount restores chmod without granting
# anything. Measured side by side, the hardened posture is unchanged --
# CapEff 0000000000000000, NoNewPrivs 1, mknod and mount still refused -- while
# the same yarn workspace install goes from the EPERM above to "Done in 0.47s".
# The visible cost is that files the container creates inside the mount become
# root-owned 0600/0700, and ownership-preserving copies warn without CAP_CHOWN.
WINDOWS_CONTAINER_UID = 0
WINDOWS_CONTAINER_GID = 0


def container_user() -> str:
    """Return the numeric `--user` value appropriate for the host platform."""

    if hasattr(os, "getuid"):
        return f"{os.getuid()}:{os.getgid()}"
    return f"{WINDOWS_CONTAINER_UID}:{WINDOWS_CONTAINER_GID}"


def diagnose_output(stdout: str, stderr: str) -> Optional[str]:
    """Recognize common provider failures without echoing credential-bearing logs."""

    combined = f"{stdout}\n{stderr}".lower()
    if "usage limit" in combined or "quota" in combined:
        return "quota or usage limit detected"
    if "rate limit" in combined or "too many requests" in combined:
        return "rate limit detected"
    if "unauthorized" in combined or "authentication" in combined or "invalid api key" in combined:
        return "authentication failure detected"
    if "model not found" in combined or "unknown model" in combined:
        return "configured model is unavailable"
    return None


@dataclass(frozen=True)
class Mount:
    """One bind mount whose host path is resolved immediately before use."""

    source: Path
    target: str
    readonly: bool = False


class DockerEngine:
    """Run short-lived hardened containers without mounting the Docker socket."""

    def __init__(self, executable: str = "docker"):
        self.executable = executable

    def build(self, image: str, dockerfile: Path, context: Path) -> None:
        """Build the single project image and preserve Docker's diagnostic output."""

        result = subprocess.run(
            [self.executable, "build", "-t", image, "-f", str(dockerfile), str(context)],
            capture_output=True,
            **TEXT_PIPE,
        )
        if result.returncode:
            raise InfrastructureError(f"Docker build failed: {result.stderr.strip()}")

    def server_version(self) -> str:
        """Return the Docker server version or raise an actionable availability error."""

        try:
            result = subprocess.run(
                [self.executable, "info", "--format", "{{.ServerVersion}}"],
                capture_output=True,
                **TEXT_PIPE,
            )
        except FileNotFoundError as exc:
            raise InfrastructureError(f"Docker executable not found: {self.executable}") from exc
        if result.returncode:
            detail = result.stderr.strip() or result.stdout.strip() or "Docker is not responding"
            raise InfrastructureError(f"Docker is unavailable: {detail}")
        return result.stdout.strip()

    def image_exists(self, image: str) -> bool:
        """Check whether the configured benchmark image exists locally."""

        result = subprocess.run(
            [self.executable, "image", "inspect", image],
            capture_output=True,
            **TEXT_PIPE,
        )
        return result.returncode == 0

    def image_id(self, image: str) -> str:
        """Resolve a mutable image name to Docker's immutable content identity."""

        result = subprocess.run(
            [self.executable, "image", "inspect", "--format", "{{.Id}}", image],
            capture_output=True,
            **TEXT_PIPE,
        )
        if result.returncode or not result.stdout.strip().startswith("sha256:"):
            detail = result.stderr.strip() or result.stdout.strip() or "image not found"
            raise InfrastructureError(f"cannot resolve image identity for {image!r}: {detail}")
        return result.stdout.strip()

    def run(
        self,
        image: str,
        command: List[str],
        mounts: Iterable[Mount],
        environment: Dict[str, str],
        timeout_seconds: Optional[int],
        network: Optional[str] = None,
        workdir: str = "/workspace",
        stdout_path: Optional[Path] = None,
        stderr_path: Optional[Path] = None,
        stream_output: bool = False,
        secret_environment: Optional[Dict[str, str]] = None,
    ) -> CommandResult:
        """Run a container while teeing output to durable logs and optional live output."""

        name = f"agent-bench-{uuid.uuid4().hex[:12]}"
        # The solver still needs normal process and filesystem access inside its
        # mounts, but it does not need Linux capabilities or privilege escalation.
        args = [
            self.executable,
            "run",
            "--rm",
            "--name",
            name,
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=512",
            "--user",
            container_user(),
            "--workdir",
            workdir,
        ]
        if network:
            args.extend(["--network", network])
        for mount in mounts:
            source = mount.source.resolve()
            if not source.exists():
                raise InfrastructureError(f"mount source does not exist: {source}")
            suffix = ",readonly" if mount.readonly else ""
            args.extend(
                ["--mount", f"type=bind,source={source},target={mount.target}{suffix}"]
            )
        # Docker receives an explicit allowlist; host API keys are never inherited.
        for key, value in sorted(environment.items()):
            args.extend(["--env", f"{key}={value}"])
        secret_environment = secret_environment or {}
        overlap = set(environment) & set(secret_environment)
        if overlap:
            raise InfrastructureError(
                "secret environment duplicates ordinary environment: "
                + ", ".join(sorted(overlap))
            )
        # Passing only the variable name keeps secret values out of Docker's
        # process arguments while forwarding them from the controlled CLI process.
        for key in sorted(secret_environment):
            args.extend(["--env", key])
        args.append(image)
        args.extend(command)
        for path in (stdout_path, stderr_path):
            if path is not None:
                path.parent.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()
        stdout_chunks: List[str] = []
        stderr_chunks: List[str] = []
        stdout_handle = stdout_path.open("w", encoding="utf-8") if stdout_path else None
        stderr_handle = stderr_path.open("w", encoding="utf-8") if stderr_path else None

        def consume(pipe, chunks, log_handle, live_handle) -> None:
            """Drain one process pipe so stdout and stderr cannot block each other."""

            for line in iter(pipe.readline, ""):
                chunks.append(line)
                if log_handle is not None:
                    log_handle.write(line)
                    log_handle.flush()
                if stream_output:
                    live_handle.write(line)
                    live_handle.flush()
            pipe.close()

        try:
            process_environment = None
            if secret_environment:
                process_environment = os.environ.copy()
                process_environment.update(secret_environment)
            process = subprocess.Popen(
                args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                **TEXT_PIPE,
                bufsize=1,
                env=process_environment,
            )
        except (FileNotFoundError, OSError) as exc:
            if stdout_handle:
                stdout_handle.close()
            if stderr_handle:
                stderr_handle.close()
            raise InfrastructureError(f"failed to start Docker: {exc}") from exc

        stdout_thread = threading.Thread(
            target=consume,
            args=(process.stdout, stdout_chunks, stdout_handle, sys.stdout),
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=consume,
            args=(process.stderr, stderr_chunks, stderr_handle, sys.stderr),
            daemon=True,
        )
        stdout_thread.start()
        stderr_thread.start()
        timed_out = False
        try:
            process.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            # `--rm` only acts after normal termination, so timed-out containers
            # require an explicit removal before the evaluator may start.
            try:
                removal = subprocess.run(
                    [self.executable, "rm", "-f", name],
                    capture_output=True,
                    timeout=10,
                    **TEXT_PIPE,
                )
            except subprocess.TimeoutExpired:
                process.kill()
            else:
                if removal.returncode:
                    process.kill()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
        finally:
            stdout_thread.join()
            stderr_thread.join()
            if stdout_handle:
                stdout_handle.close()
            if stderr_handle:
                stderr_handle.close()

        stdout = "".join(stdout_chunks)
        stderr = "".join(stderr_chunks)
        if timed_out:
            diagnosis = diagnose_output(stdout, stderr) or "no specific provider error detected"
            locations = ", ".join(str(path) for path in (stdout_path, stderr_path) if path)
            suffix = f"; logs: {locations}" if locations else ""
            raise CommandTimeout(
                f"container exceeded {timeout_seconds} seconds; {diagnosis}{suffix}"
            )
        return CommandResult(
            returncode=process.returncode,
            stdout=stdout,
            stderr=stderr,
            duration_seconds=time.monotonic() - started,
        )

    def run_interactive(
        self,
        image: str,
        command: List[str],
        mounts: Iterable[Mount],
        environment: Dict[str, str],
    ) -> None:
        """Run source-free device login while persisting only the selected home."""

        args = [self.executable, "run", "--rm", "-it", "--network", "bridge"]
        for mount in mounts:
            source = mount.source.resolve()
            args.extend(["--mount", f"type=bind,source={source},target={mount.target}"])
        for key, value in sorted(environment.items()):
            args.extend(["--env", f"{key}={value}"])
        args.extend([image, *command])
        if subprocess.call(args) != 0:
            raise InfrastructureError("interactive authentication command failed")
