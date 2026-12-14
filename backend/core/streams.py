import time
from contextlib import asynccontextmanager
from email.utils import parsedate_to_datetime


RETRYABLE_STATUSES = {408, 425, 429, 500, 502, 503, 504}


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
