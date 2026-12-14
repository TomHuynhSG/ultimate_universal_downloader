"""Crash recovery for a contiguous, versioned video prefix."""

import hashlib
import json
import os
import stat
import tempfile
import time
from urllib.parse import urlsplit


CHECKPOINT_BYTES = 16 * 1024 * 1024
CHECKPOINT_SECONDS = 8


def _regular_file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1


class VideoCheckpoint:
    """Keep URLs and validators out of the sidecar. Never read a path from it."""

    def __init__(self, partial, task_url, media_url, source):
        self.partial = partial
        digest = hashlib.sha256(partial.name.encode()).hexdigest()[:24]
        self.path = partial.with_name(f".uud-{digest}.resume")
        self.task_url = task_url
        self.media_url = media_url
        self.source = source
        self.pending = False
        self.version = None
        self.total = None
        self.offset = self.saved = 0
        self.last_save = time.monotonic()
        self.hasher = hashlib.sha256()

    def prepare(self):
        self.pending = _regular_file(self.path) and _regular_file(self.partial)
        if not self.pending:
            self.discard()

    def discard(self):
        self.partial.unlink(missing_ok=True)
        self.clear()

    def clear(self):
        self.path.unlink(missing_ok=True)
        self.pending = False
        self.version = None
        self.offset = self.saved = 0
        self.hasher = hashlib.sha256()

    def begin(self, plan, interrupted, probe=None):
        """Match a fresh server probe and verify the local prefix before appending."""
        url = self.media_url
        # A strong ETag can identify the same file after a signed query expires.
        # Dates alone are weaker, so require the exact URL for those transfers.
        if plan.validator.startswith('"'):
            url = urlsplit(url)._replace(query="", fragment="").geturl()
        identity = [self.task_url, url, self.source, plan.total, plan.validator]
        self.version = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
        self.total = plan.total
        if not self.pending:
            return 0
        self.hasher = hashlib.sha256()
        try:
            with self.path.open("rb") as state:
                record = json.loads(state.read(2048))
            size = record["size"]
            if (
                record["version"] == self.version and type(size) is int
                and 0 < size < plan.total and self.partial.stat().st_size >= size
            ):
                with self.partial.open("r+b") as handle:
                    # A stale Last-Modified date or a reused ETag alone is not
                    # enough to trust two different encodes of the same size.
                    overlap = min(size, len(probe))
                    if handle.read(overlap) != probe[:overlap]:
                        raise ValueError("Video prefix no longer matches the source")
                    handle.seek(0)
                    remaining = size
                    while remaining:
                        if interrupted():
                            self.hasher = hashlib.sha256()
                            return None
                        block = handle.read(min(remaining, 1024 * 1024))
                        if not block:
                            break
                        self.hasher.update(block)
                        remaining -= len(block)
                    if not remaining and self.hasher.hexdigest() == record["sha256"]:
                        # A crash can leave extra bytes past the last atomic checkpoint.
                        handle.truncate(size)
                        self.pending = False
                        self.offset = self.saved = size
                        return size
        except (ValueError, TypeError, KeyError):
            pass
        self.pending = False
        self.partial.unlink(missing_ok=True)
        self.path.unlink(missing_ok=True)
        self.hasher = hashlib.sha256()
        return 0

    def record(self, data):
        self.hasher.update(data)
        self.offset += len(data)
        return (
            self.offset - self.saved >= CHECKPOINT_BYTES
            or time.monotonic() - self.last_save >= CHECKPOINT_SECONDS
        )

    def save(self):
        if not self.version or self.offset == self.saved or self.offset >= self.total:
            return
        record = {"size": self.offset, "version": self.version, "sha256": self.hasher.hexdigest()}
        fd, name = tempfile.mkstemp(prefix=".uud-", suffix=".tmp", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(record, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(name, self.path)
            self.saved = self.offset
            self.last_save = time.monotonic()
        finally:
            if os.path.exists(name):
                os.unlink(name)
