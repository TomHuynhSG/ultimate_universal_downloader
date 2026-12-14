"""Extract the public MP4 and HLS sources from a SpankBang video page."""

import json
import re
from urllib.parse import unquote_plus, urlsplit

from bs4 import BeautifulSoup
from playwright.async_api import TimeoutError as PlaywrightTimeout, async_playwright
from yt_dlp.utils import js_to_json

from backend.core.config import get_settings
from backend.core.paths import sanitize_component
from backend.plugins.base import BaseExtractor, InvalidVideoURL, SourceUnavailable
from backend.plugins.video import include_hls_master, media_url, select_video, video_filename


MEDIA_DOMAINS = ("spankbang.com", "sb-cd.com")
REMOVED = "#video_removed, .video_removed"


def _video_page(url):
    parts = urlsplit(url)
    match = re.fullmatch(r"/([a-zA-Z0-9]{1,32})/video/((?:[\w+-]|%[0-9a-fA-F]{2})+)/?", parts.path)
    title = unquote_plus(match[2]) if match else ""
    if (
        parts.scheme not in {"http", "https"}
        or parts.hostname not in {"spankbang.com", "www.spankbang.com"}
        or parts.username is not None
        or parts.port not in {None, 80, 443}
        or title.strip() in {"", ".", ".."}
        or re.search(r"[/\\\x00-\x1f]", title)
    ):
        raise InvalidVideoURL("Use a SpankBang /<id>/video/<title> link.")
    video_id, slug = match.groups()
    return f"https://spankbang.com/{video_id}/video/{slug}", video_id, title


def _stream_data(soup):
    # The player uses a JavaScript object with single-quoted keys and arrays.
    for script in soup.find_all("script", src=False):
        match = re.search(r"\bstream_data\s*=\s*(\{.*?\})\s*(?:;|$)", script.string or "", re.S)
        if match:
            try:
                data = json.loads(js_to_json(match[1]))
            except ValueError:
                continue
            if isinstance(data, dict):
                return data
    return {}


def _urls(value, page_url, extension):
    for raw in value if isinstance(value, list) else [value]:
        url = media_url(page_url, raw, MEDIA_DOMAINS)
        if url and urlsplit(url).path.lower().endswith(extension):
            yield url


def _listed_sources(data, soup, page_url):
    for label, value in data.items():
        match = re.fullmatch(r"(m3u8_)?([1-9]\d{1,3}p|4k)", label, re.I)
        if not match:
            continue
        height = 2160 if match[2].lower() == "4k" else int(match[2][:-1])
        kind = "hls" if match[1] else "video"
        for url in _urls(value, page_url, ".m3u8" if match[1] else ".mp4"):
            yield height, {"url": url, "type": kind, "height": height}

    # Other <video> tags are short previews for recommended videos.
    main = soup.select_one("video#main_video_player source[src]")
    for value in (data.get("main"), main["src"] if main else None):
        for url in _urls(value, page_url, ".mp4"):
            match = re.search(r"-(\d{2,4})p\.mp4$", urlsplit(url).path, re.I)
            height = int(match[1]) if match else None
            yield height, {"url": url, "type": "video", "height": height}


async def _browser_page(page_url, timeout):
    """Let the user complete a site prompt in a temporary visible window."""
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=False, args=["--mute-audio"])
        try:
            page = await browser.new_page(accept_downloads=False)
            page.on("popup", lambda popup: popup.close())
            page.set_default_timeout(timeout * 1000)
            await page.goto(page_url, wait_until="domcontentloaded")
            await page.locator(f"#main_video_player, {REMOVED}").first.wait_for(state="attached")
            if _video_page(page.url)[1] != _video_page(page_url)[1]:
                raise SourceUnavailable("SpankBang opened a different video.")
            return await page.content()
        except PlaywrightTimeout as exc:
            raise SourceUnavailable("SpankBang did not load the public player in time.", retryable=True) from exc
        finally:
            await browser.close()


class SpankBangExtractor(BaseExtractor):
    URLS = ["spankbang.com"]
    flat_directory = True
    retry_metadata = True

    async def extract(self, session):
        page_url, video_id, slug = _video_page(self.url)
        self.title = f"SpankBang - {video_id}"
        settings = get_settings()
        timeout = settings["request_timeout_seconds"]
        response = await session.get(page_url, timeout=timeout, allow_redirects=False)
        if response.status_code in {404, 410}:
            raise SourceUnavailable("This SpankBang video is unavailable.")
        html = response.text
        if re.search(r"<title>\s*Just a moment", html, re.I):
            if not settings.get("use_playwright", True):
                raise SourceUnavailable("Enable Playwright fallback to complete SpankBang's browser check.")
            html = await _browser_page(page_url, timeout)
        elif response.status_code != 200:
            raise RuntimeError(f"SpankBang video page returned HTTP {response.status_code}")

        soup = BeautifulSoup(html, "html.parser")
        if soup.select_one(REMOVED):
            raise SourceUnavailable("This SpankBang video has been removed.")
        heading = soup.select_one('h1[data-testid="video-title"]') or soup.find("h1")
        title = (heading.get("title") or heading.get_text(" ", strip=True)) if heading else ""
        if not title and (meta := soup.select_one('meta[property="og:title"][content]')):
            title = meta["content"].removesuffix(": Porn - SpankBang").strip()
        self.title = sanitize_component(f"SpankBang - {video_id} {title or slug}", fallback=video_id)
        poster = soup.select_one('meta[property="og:image"][content]')
        if poster:
            self.thumbnail = media_url(page_url, poster["content"], MEDIA_DOMAINS)

        data = _stream_data(soup)
        candidates = list(_listed_sources(data, soup, page_url))
        master = next(_urls(data.get("m3u8"), page_url, ".m3u8"), None)
        await include_hls_master(candidates, session, master, page_url, timeout, MEDIA_DOMAINS)
        if not candidates:
            raise SourceUnavailable("SpankBang did not list a playable public video.", retryable=True)

        filename = video_filename(title, video_id, site="spankbang", fallback=slug)
        return [select_video(candidates, page_url, filename)]
