import inspect
import re

from backend.plugins.preview import page_preview


class InvalidVideoURL(ValueError):
    """A video link that cannot be fixed by fetching it again."""


class SourceUnavailable(RuntimeError):
    """Expected extraction failure with a short message suitable for a task card."""

    def __init__(self, message, *, detail="", retryable=False):
        super().__init__(message)
        self.detail = detail
        self.retryable = retryable


class BaseExtractor:
    URLS = []
    HOMEPAGE_HOST = None
    retry_metadata = False

    @classmethod
    def homepage(cls):
        """Link to the site root even when routing requires a gallery or video path."""
        host = cls.HOMEPAGE_HOST
        if not host and cls.URLS:
            host = cls.URLS[0].split("/", 1)[0].lstrip(".")
        if host and re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)+[a-zA-Z]{2,}", host):
            return f"https://{host}/"
        return None

    def __init__(self, url, progress_callback=None):
        self.url = url
        self.urls = []
        self.title = "Unknown Album"
        self.preview_title = None
        self.thumbnail = None
        self.retry_index = 0
        self.progress_callback = progress_callback

    async def report_progress(self, **payload):
        if not self.progress_callback:
            return
        result = self.progress_callback(payload)
        if inspect.isawaitable(result):
            await result

    def needs_title_refresh(self, title):
        """Whether an older version saved an abbreviated task title."""
        return False

    async def preview(self):
        """Return a display title and cover without resolving download sources."""
        return await page_preview(self.url)

    async def extract(self, session):
        raise NotImplementedError()
