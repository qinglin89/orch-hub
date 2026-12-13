"""Keep the outer command's real return code across Hub restarts.

The detached waiter uses the project's already-required interpreter. Pass the
program inline so even a standalone Hub can exit or upgrade while it runs.
Only the waiter observes the command. It never edits the Hub's run.json.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat

from .models import RunRecord


WAITER = r"""
import hashlib, json, os, signal, subprocess, sys, tempfile
from pathlib import Path

folder, argv = Path(sys.argv[1]), sys.argv[2:]
code = subprocess.call(argv)
try:
    evidence = dict(version=1, run_id=folder.name, pid=os.getpid(),
                    cwd=os.getcwd(), argv_sha256=hashlib.sha256(json.dumps(argv).encode()).hexdigest(),
                    exit_code=code)
    with tempfile.NamedTemporaryFile(dir=folder, prefix=".exit-", mode="w", delete=False) as f:
        json.dump(evidence, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, folder / "exit.json")
except OSError as error:
    print("could not persist exit receipt:", error, file=sys.stderr)
if code < 0:
    sig = -code
    if sig not in (signal.SIGKILL, signal.SIGSTOP):
        signal.signal(sig, signal.SIG_DFL)
    os.kill(os.getpid(), sig)
    sys.exit(128 + sig)
sys.exit(code)
"""


def read_exit(folder: Path, record: RunRecord) -> int | None:
    """Read only a small regular file belonging to this exact detached run."""
    try:
        fd = os.open(folder / "exit.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_size > 4096 or st.st_uid != os.getuid():
                return None
            raw = stream.read(4097)
            if len(raw) > 4096:
                return None
            data = json.loads(raw)
        code = data["exit_code"]
        if (type(code) is not int or not -127 <= code <= 255
                or type(data["version"]) is not int or data["version"] != 1
                or folder.name != record.run_id or data["run_id"] != record.run_id
                or type(data["pid"]) is not int or data["pid"] != record.pid
                or not record.repo_path or data["cwd"] != str(record.repo_path.resolve())
                or data["argv_sha256"] != hashlib.sha256(json.dumps(record.argv).encode()).hexdigest()):
            return None
        return code
    except (OSError, ValueError, TypeError, KeyError, RecursionError, RuntimeError):
        return None
