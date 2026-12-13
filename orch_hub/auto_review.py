"""Shared local Mandrel review progress. GET never creates a directory or lock."""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import secrets
import stat
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .auto_window import instant


class ReviewError(Exception):
    """The existing cursor cannot safely be read or advanced."""


def _key(root: Path) -> str:
    if root.is_symlink():
        raise ReviewError
    return hashlib.sha256(str(root.resolve(strict=True)).encode("utf-8")).hexdigest()


@contextmanager
def _reviews(create: bool) -> Iterator[int]:
    # Pin both components. Never follow a reviews/ symlink or create files in
    # the project. The directory and lock names are shared with mandrel-coord.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(Path.home(), flags)
    try:
        for name in (".mandrel-coord", "reviews"):
            if create:
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read(fd: int, key: str) -> datetime | None:
    try:
        cursor = os.open(key + ".json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        return None
    with os.fdopen(cursor, "rb") as f:
        if not stat.S_ISREG(os.fstat(cursor).st_mode):
            raise ReviewError
        raw = f.read(4097)
    if len(raw) > 4096:
        raise ReviewError
    data = json.loads(raw)
    if not isinstance(data, dict) or data.get("version") != 1:
        raise ReviewError
    through = instant(data.get("reviewed_through"))
    if not through or through > datetime.now(timezone.utc):
        raise ReviewError
    return through


def reviewed_through(root: Path) -> datetime | None:
    try:
        key = _key(root)
        try:
            with _reviews(False) as fd:
                return _read(fd, key)
        except FileNotFoundError:
            return None
    except (OSError, ValueError, RuntimeError) as exc:
        raise ReviewError from exc


def ticket(secret: bytes, root: Path, snapshot: datetime) -> str:
    """Bind the upper bound to this server and the registered real project."""
    try:
        return _sign(secret, _key(root), snapshot)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ReviewError from exc


def _sign(secret: bytes, key: str, snapshot: datetime) -> str:
    stamp = snapshot.isoformat()
    message = (key + ":" + stamp).encode()
    return stamp + "|" + hmac.digest(secret, message, "sha256").hex()


def mark_reviewed(secret: bytes, root: Path, receipt: str) -> datetime:
    """Advance to a served snapshot, never to the later time of the click."""
    try:
        stamp = instant(receipt.partition("|")[0])
        key = _key(root)
        if (not stamp or stamp > datetime.now(timezone.utc)
                or not hmac.compare_digest(_sign(secret, key, stamp).encode(), receipt.encode())):
            raise ReviewError
        with _reviews(True) as fd:
            flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            lock = os.open(key + ".lock", flags, 0o600, dir_fd=fd)
            try:
                if not stat.S_ISREG(os.fstat(lock).st_mode):
                    raise ReviewError
                fcntl.flock(lock, fcntl.LOCK_EX)
                old = _read(fd, key)
                if old and old >= stamp:
                    return old
                data = {"version": 1, "reviewed_through": stamp.isoformat().replace("+00:00", "Z")}
                tmp = "." + key + "." + secrets.token_hex(12)
                out = os.open(tmp, flags | os.O_EXCL, 0o600, dir_fd=fd)
                try:
                    with os.fdopen(out, "w", encoding="utf-8") as f:
                        json.dump(data, f)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp, key + ".json", src_dir_fd=fd, dst_dir_fd=fd)
                except BaseException:
                    os.unlink(tmp, dir_fd=fd)
                    raise
                return stamp
            finally:
                os.close(lock)
    except (OSError, ValueError, RuntimeError) as exc:
        raise ReviewError from exc
