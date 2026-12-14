"""Bounded, ordered byte-range downloads for direct video files."""

import asyncio
import re
from dataclasses import dataclass


MAX_CONNECTIONS = 8
PROBE_BYTES = 256 * 1024
MIN_VIDEO_BYTES = 8 * 1024 * 1024
MIN_BLOCK_BYTES = 1024 * 1024
MAX_BLOCK_BYTES = 4 * MIN_BLOCK_BYTES


class RangeUnsupported(Exception):
    """The source cannot safely supply independent pieces of this file."""


class RangeWindow:
    """Reduce pressure after errors and cautiously reopen connections on recovery."""

    def __init__(self, maximum):
        self.maximum = self.limit = maximum
        self.clean_blocks = 0

    def back_off(self, *, throttled=False):
        self.limit = 1 if throttled else max(1, self.limit // 2)
        self.clean_blocks = 0

    def completed(self):
        if self.limit < self.maximum:
            self.clean_blocks += 1
            if self.clean_blocks >= max(8, 2 * self.limit):
                self.limit += 1
                self.clean_blocks = 0


def stream_length(response, start):
    """Validate a regular GET or an open-ended resume through EOF."""
    headers = response.headers
    length = headers.get("content-length")
    identity = headers.get("content-encoding", "identity").lower() == "identity"
    if response.status_code == 200:
        return int(length) if identity and length and length.isdigit() else None

    # Some servers keep returning the original probe on a plain GET.
    match = re.fullmatch(r"bytes\s+(\d+)-(\d+)/(\d+)", headers.get("content-range", ""), re.I)
    if match and identity:
        first, last, total = map(int, match.groups())
        if (
            first == start and last == total - 1 and total > start
            and (length is None or length == str(total - start))
        ):
            return total - start
    raise RangeUnsupported("invalid resume response")


def _validator(headers):
    etag = headers.get("etag", "")
    if re.fullmatch(r'"[^"]*"', etag):
        return etag
    return headers.get("last-modified")


@dataclass(frozen=True)
class VideoRanges:
    total: int
    validator: str | None

    @classmethod
    def from_stream(cls, response, total):
        """A serial transfer can also provide a restartable checkpoint."""
        validator = _validator(response.headers)
        if (
            response.status_code == 200 and total and total >= MIN_VIDEO_BYTES
            and response.headers.get("accept-ranges", "").lower() == "bytes"
            and validator
        ):
            return cls(total, validator)
        return None

    @classmethod
    def from_probe(cls, response):
        match = re.fullmatch(
            r"bytes 0-(\d+)/(\d+)", response.headers.get("content-range", ""), re.I
        )
        if not match:
            raise RangeUnsupported("missing or invalid initial Content-Range")
        total = int(match[2])
        plan = cls(total, _validator(response.headers))
        plan.validate(response, 0, min(total, PROBE_BYTES))
        if total <= PROBE_BYTES:
            return None  # The entire file fits in this response.
        if not plan.validator:
            raise RangeUnsupported("no stable file validator")
        return plan

    def validate(self, response, start, stop):
        headers = response.headers
        length = headers.get("content-length")
        if (
            response.status_code != 206
            or headers.get("content-range", "").lower() != f"bytes {start}-{stop - 1}/{self.total}"
            or stop <= start
            or (length is not None and length != str(stop - start))
            or headers.get("content-encoding", "identity").lower() != "identity"
            or headers.get("content-type", "").lower().startswith(
                ("text/html", "application/json", "multipart/")
            )
            or _validator(headers) != self.validator
        ):
            raise RangeUnsupported("inconsistent range or file version")

    async def download(self, offset, window, item_limiter, fetch, write):
        """Keep faster connections busy while committing only a contiguous prefix.

        The enclosing item already holds one task slot. Never wait for a second
        one: several movies in the same task might each hold their first slot.
        The window bounds memory even if the first request is the slowest.
        """
        # Round up to full waves of work, avoiding a tiny extra request at EOF.
        remaining = self.total - offset
        connections = window.maximum
        wave = MAX_BLOCK_BYTES * connections
        blocks = max(1, (remaining + wave - 1) // wave) * connections
        block = max(MIN_BLOCK_BYTES, (remaining + blocks - 1) // blocks)
        cursor = offset
        pending = {}
        ready = {}
        borrowed = 0
        try:
            while offset < self.total:
                while (
                    cursor < self.total and len(pending) < window.limit
                    and len(pending) + len(ready) < 2 * connections
                ):
                    if pending and item_limiter:
                        if not await item_limiter.try_acquire():
                            break
                        borrowed += 1
                    stop = min(cursor + block, self.total)
                    pending[asyncio.create_task(fetch(cursor, stop))] = cursor
                    cursor = stop

                done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    start = pending.pop(task)
                    ready[start] = task.result()
                    if borrowed:
                        await item_limiter.release()
                        borrowed -= 1
                while offset in ready:
                    data = ready.pop(offset)
                    await write(data)
                    offset += len(data)
                    window.completed()
        finally:
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for _ in range(borrowed):
                await item_limiter.release()
