import asyncio
import ipaddress
import socket
import time
from contextlib import asynccontextmanager
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit


RETRYABLE_STATUSES = {408, 425, 429, 500, 502, 503, 504}


async def validate_public_url(url):
    """Check a preview or thumbnail target before each request, including redirects."""
    parsed = urlsplit(url)
    hostname = parsed.hostname
    if (
        parsed.scheme not in {"http", "https"} or not hostname
        or parsed.username is not None or "\\" in parsed.netloc
        or hostname == "localhost" or hostname.endswith(".localhost")
    ):
        raise ValueError("Only public HTTP(S) URLs are allowed")
    addresses = await asyncio.to_thread(
        socket.getaddrinfo, hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
    )
    if not addresses or any(not ipaddress.ip_address(addr[4][0]).is_global for addr in addresses):
        raise ValueError("Private targets are not allowed")
    return parsed.geturl()


def image_length(data):
    """Return how much of data is a leading PNG or WebP image, or 0 for anything else."""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        end = data.find(b"IEND\xae\x42\x60\x82")
        return end + 8 if end >= 0 else len(data)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        size = int.from_bytes(data[4:8], "little")
        return min(8 + size + size % 2, len(data))
    return 0


def retry_delay(headers, default):
    value = headers.get("retry-after", "").strip()
    try:
        if value.isdigit():
            return float(value)
        if value:
            return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (ValueError, TypeError, OverflowError, OSError):
        pass
    return default


@asynccontextmanager
async def open_stream(session, *args, **kwargs):
    """Release curl's background transfer even when only a prefix is needed."""
    async with session.stream(*args, **kwargs) as response:
        try:
            yield response
        finally:
            # Leaving session.stream normally waits for the whole transfer,
            # including when a server ignores the requested byte range.
            quit_now = getattr(response, "quit_now", None)
            if quit_now is not None:
                quit_now.set()
            stream_task = getattr(response, "astream_task", None)
            if stream_task is not None and not stream_task.done():
                response.astream_task = None
                stream_task.cancel()
