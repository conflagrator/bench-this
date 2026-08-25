"""Platform capability probes so POSIX-only fixtures skip instead of failing.

These guard the *test fixtures*, not the runner. Each constant below marks a
capability the fixture itself needs on the host running pytest; the product code
under test stays platform-neutral and is still exercised everywhere.
"""

import os
import stat
import sys
import tempfile
from pathlib import Path

import pytest


def write_fake_docker(directory: Path, body: str) -> str:
    """Create an executable stand-in for `docker` that runs `body` on any platform.

    The other fakes in this suite are `#!/bin/sh` scripts, which Windows cannot
    execute, so the tests using them skip exactly where several of these defects
    were found. Routing through the running interpreter keeps one fake working
    everywhere, which matters most for the tests that assert on byte-level output.
    """

    script = directory / "fake_docker_impl.py"
    script.write_text(body, encoding="utf-8")
    if os.name == "nt":
        launcher = directory / "fake-docker.cmd"
        launcher.write_text(
            f'@echo off\r\n"{sys.executable}" "{script}" %*\r\n', encoding="utf-8"
        )
    else:
        launcher = directory / "fake-docker"
        launcher.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8"
        )
        launcher.chmod(launcher.stat().st_mode | stat.S_IXUSR)
    return str(launcher)


def _symlinks_available() -> bool:
    """Probe rather than assume: Windows needs a privilege most hosts withhold."""

    with tempfile.TemporaryDirectory() as scratch:
        target = Path(scratch) / "target"
        target.write_text("probe", encoding="utf-8")
        try:
            (Path(scratch) / "link").symlink_to(target)
        except (OSError, NotImplementedError):
            return False
    return True


#: Windows records only a read-only flag, so POSIX permission bits never survive
#: a chmod there and asserting on them describes the filesystem, not the code.
POSIX_FILE_MODES = os.name != "nt"

REQUIRES_SYMLINKS = pytest.mark.skipif(
    not _symlinks_available(),
    reason="creating a symlink requires a privilege this host does not grant",
)

REQUIRES_POSIX_SHELL = pytest.mark.skipif(
    os.name == "nt",
    reason="fixture is a #!/bin/sh script, which Windows cannot execute directly",
)
