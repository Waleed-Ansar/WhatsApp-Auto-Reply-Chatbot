"""Which code is running: shown by the /health endpoint.

- commit: the CodeHub commit the image was built from, read from .ch/HEAD and
  .ch/refs (copied into the image, see .dockerignore). The APP_VERSION
  environment variable overrides it if set.
- code_fingerprint: a hash of the app's code files. It changes with any code
  edit, so it also catches images built with uncommitted changes. Run
  `python -m app.core.version` in the project folder to print the fingerprint
  of your local copy and compare.
"""

from __future__ import annotations

import hashlib
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[2]
_SGT = timezone(timedelta(hours=8))
STARTED_AT = time.time()


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _codehub_commit() -> tuple[Optional[str], Optional[str]]:
    """Return (branch, commit id) of the CodeHub checkout, if present."""
    head = _read(ROOT / ".ch" / "HEAD")
    if not head:
        return None, None
    if head.startswith("ref:"):
        ref = head[4:].strip()
        branch = ref.rsplit("/", 1)[-1]
        return branch, _read(ROOT / ".ch" / ref)
    return None, head


def code_fingerprint() -> str:
    """Hash of main.py, requirements.txt and every .py file under app/."""
    files = sorted(
        [p for p in (ROOT / "app").rglob("*.py") if "__pycache__" not in p.parts]
        + [ROOT / "main.py", ROOT / "requirements.txt"]
    )
    digest = hashlib.sha256()
    for path in files:
        if not path.is_file():
            continue
        digest.update(path.relative_to(ROOT).as_posix().encode())
        # Normalize line endings so a Windows checkout and the Linux image match.
        digest.update(path.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()[:12]


BRANCH, COMMIT = _codehub_commit()
FINGERPRINT = code_fingerprint()
APP_VERSION = os.getenv("APP_VERSION", "").strip() or (COMMIT[:8] if COMMIT else "unknown")


def version_info() -> dict:
    uptime = int(time.time() - STARTED_AT)
    return {
        "version": APP_VERSION,
        "commit": COMMIT or "unknown",
        "branch": BRANCH or "unknown",
        "code_fingerprint": FINGERPRINT,
        "started_at": datetime.fromtimestamp(STARTED_AT, _SGT).strftime("%Y-%m-%d %H:%M:%S SGT"),
        "uptime": f"{uptime // 3600}h {uptime % 3600 // 60}m",
    }


if __name__ == "__main__":
    branch, commit = _codehub_commit()
    print(f"Local commit:      {commit[:8] if commit else 'unknown'} ({branch or '?'})")
    print(f"Local fingerprint: {FINGERPRINT}")
