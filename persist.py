"""
Save inventory.db back to the GitHub repo (only when GIT_PERSIST=1, i.e. inside the workflow).
Rebuilds the commit on top of the latest main and retries, so a push from you at the same moment cannot break it.
"""
import hashlib
import logging
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from db import DB_PATH

_IDENT = ["-c", "user.name=github-actions[bot]", "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com"]


def _git(*args, timeout=90):
    return subprocess.run(["git", *_IDENT, *args], capture_output=True, text=True, timeout=timeout)


def fingerprint():
    p = Path(DB_PATH)
    return hashlib.sha1(p.read_bytes()).hexdigest() if p.exists() else None


def persist_db() -> bool:
    if os.getenv("GIT_PERSIST") != "1":
        return False
    db = Path(DB_PATH)
    if not db.exists():
        return False
    keep = Path(tempfile.gettempdir()) / "inventory.db.keep"
    shutil.copy2(db, keep)
    try:
        for attempt in range(1, 6):
            _git("fetch", "origin", "main")
            _git("reset", "--hard", "origin/main")
            shutil.copy2(keep, db)
            _git("add", str(db))
            if _git("diff", "--cached", "--quiet").returncode == 0:
                return True                                   # nothing changed
            _git("commit", "-m", "Update inventory state database")
            r = _git("push", "origin", "HEAD:main")
            if r.returncode == 0:
                logging.info("inventory.db saved to the repo")
                return True
            logging.warning(f"push rejected (attempt {attempt}): {r.stderr.strip()[:200]}")
            time.sleep(attempt * 4)
    except Exception as e:
        logging.warning(f"persist_db failed: {e}")
    return False
