"""Select one public aShemaleTube video from the page's player configuration."""

import json
import re
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from backend.core.config import get_settings
from backend.core.paths import sanitize_component
from backend.plugins.base import BaseExtractor, SourceUnavailable
from backend.plugins.video import include_hls_master, media_url, quality_key, video_filename


MEDIA_DOMAINS = ("ashemaletube.com", "ahcdn.com")


def _video_page(url):
    parts = urlsplit(url)
    match = re.fullmatch(r"/videos/([0-9]+)/([a-zA-Z0-9_-]+)/?", parts.path)
    if (
        parts.scheme not in {"http", "https"}
        or parts.hostname not in {"www.ashemaletube.com", "ashemaletube.com"}
        or parts.username is not None
        or parts.port not in {None, 80, 443}
        or not match
    ):
        raise ValueError("Use an aShemaleTube /videos/<id>/<slug>/ link.")
    video_id, slug = match.groups()
    return f"https://www.ashemaletube.com/videos/{video_id}/{slug}/", video_id, slug


def _player_sources(soup):
    # Only the sources field is JSON. The rest of playerConfig contains JavaScript.
    for script in soup.find_all("script", src=False):
        text = script.string or ""
        config = re.search(r"""\bplayerConfig\s*=\s*\{\s*["']?sources["']?\s*:\s*""", text)
        if not config:
            continue
        try:
            sources, _ = json.JSONDecoder().raw_decode(text, config.end())
        except json.JSONDecodeError:
            continue
        if isinstance(sources, dict):
            return sources
    return {}


def _listed_sources(sources, page_url):
    for key, kind in (("mp4", "video"), ("hls", "hls")):
        entries = sources.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            url = media_url(page_url, entry.get("src"), MEDIA_DOMAINS)
            if url:
                label = re.fullmatch(r"(\d{1,4})p?", str(entry.get("quality")), re.I)
                # A preselected HLS media playlist has no height for yt-dlp to filter.
                yield int(label[1]) if label else None, {"url": url, "type": kind}


class AShemaleTubeExtractor(BaseExtractor):
    URLS = ["ashemaletube.com/videos/"]
    flat_directory = True

    async def extract(self, session):
        page_url, video_id, slug = _video_page(self.url)
        self.title = f"aShemaleTube - {video_id}"
        timeout = get_settings()["request_timeout_seconds"]
        response = await session.get(page_url, timeout=timeout, allow_redirects=False)
        if response.status_code in {404, 410}:
            raise SourceUnavailable("This video page is unavailable on aShemaleTube.")
        if response.status_code != 200:
            raise RuntimeError(f"aShemaleTube video page returned HTTP {response.status_code}")

        soup = BeautifulSoup(response.text, "html.parser")
        title = soup.select_one('meta[property="og:title"][content]')
        name = title["content"].strip() if title else ""
        if not name and (heading := soup.find("h1")):
            name = heading.get_text(" ", strip=True)
        self.title = sanitize_component(f"aShemaleTube - {video_id} {name or slug}", fallback=video_id)
        poster = soup.select_one('meta[property="og:image"][content]')
        if poster:
            self.thumbnail = media_url(page_url, poster["content"], MEDIA_DOMAINS)

        sources = _player_sources(soup)
        candidates = list(_listed_sources(sources, page_url))
        # The site's HLS master ends in _TPL_.mp4 despite serving a playlist.
        master = media_url(page_url, sources.get("hlsAuto"), MEDIA_DOMAINS)
        await include_hls_master(candidates, session, master, page_url, timeout, MEDIA_DOMAINS)

        if not candidates:
            raise SourceUnavailable("aShemaleTube did not list a playable public video.")
        _, item = max(candidates, key=quality_key)
        item["referer"] = page_url
        item["filename"] = video_filename(name, video_id, site="ashemaletube", fallback=slug)
        item["long_filename"] = True
        return [item]
