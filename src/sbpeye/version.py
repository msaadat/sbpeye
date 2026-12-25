"""Which build of the application this process is running.

Read once, at import. After a `git pull` without a restart the checkout names a commit the
process is not running, so reading it per request would report the wrong one.

On the deployment the commit comes from `SOURCE_COMMIT`, which Coolify sets on the running
container; the image itself has no `.git`. A local checkout is read directly. Anywhere else
the commit is reported as unknown rather than guessed.
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .env import CODE_ROOT

_SHA = re.compile(r"[0-9a-f]{40,64}")


def read_commit(git_dir: Path) -> str | None:
    """The commit `HEAD` points at: detached, a loose ref, or a packed one."""
    try:
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref: "):
            return head if _SHA.fullmatch(head) else None
        ref = head.removeprefix("ref: ")
        loose = git_dir / ref
        if loose.is_file():
            sha = loose.read_text(encoding="utf-8").strip()
            return sha if _SHA.fullmatch(sha) else None
        # `git gc` and a fresh clone keep refs here, as "<sha> <ref>" lines.
        for line in (git_dir / "packed-refs").read_text(encoding="utf-8").splitlines():
            sha, _, name = line.partition(" ")
            if name == ref and _SHA.fullmatch(sha):
                return sha
    except (OSError, UnicodeDecodeError):
        pass
    return None


def running_commit(git_dir: Path) -> str | None:
    # Coolify sends the word "unknown" when it has no commit, hence the check.
    deployed = os.getenv("SOURCE_COMMIT", "").strip().lower()
    return deployed if _SHA.fullmatch(deployed) else read_commit(git_dir)


def _package_version() -> str | None:
    try:
        return version("sbpeye")
    except PackageNotFoundError:
        return None


VERSION = _package_version()
COMMIT = running_commit(CODE_ROOT / ".git")
STARTED_AT = datetime.now(timezone.utc)
