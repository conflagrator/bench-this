"""Platform capability probes so POSIX-only fixtures skip instead of failing.

These guard the *test fixtures*, not the runner. Each constant below marks a
capability the fixture itself needs on the host running pytest; the product code
under test stays platform-neutral and is still exercised everywhere.
"""

import os
import tempfile
from pathlib import Path

import pytest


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
