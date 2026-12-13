from contextlib import asynccontextmanager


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
