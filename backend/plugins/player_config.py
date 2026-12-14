"""Shared extraction for sites using the same playerConfig video player."""

import json
import re
from urllib.parse import quote, unquote, urlsplit

from bs4 import BeautifulSoup

from backend.core.config import get_settings
from backend.core.paths import sanitize_component
from backend.plugins.base import BaseExtractor, InvalidVideoURL, SourceUnavailable
from backend.plugins.video import include_hls_master, media_url, quality_key, video_filename


def _video_page(url, domain, site):
    parts = urlsplit(url)
    match = re.fullmatch(r"/videos/([0-9]+)/([^/]+)/?", parts.path)
    # Decode only the title segment. Encoded path separators must stay invalid.
    slug = unquote(match[2]) if match else ""
    if (
        parts.scheme not in {"http", "https"}
        or parts.hostname not in {f"www.{domain}", domain}
        or parts.username is not None
        or parts.port not in {None, 80, 443}
        or not re.fullmatch(r"[\w-]+", slug)
    ):
        raise InvalidVideoURL(f"Use a /videos/<id>/<slug>/ link from {site}.")
    video_id = match[1]
    return f"https://www.{domain}/videos/{video_id}/{quote(slug, safe='')}/", video_id, slug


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


def _listed_sources(sources, page_url, domains):
    for key, kind in (("mp4", "video"), ("hls", "hls")):
        entries = sources.get(key)
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            url = media_url(page_url, entry.get("src"), domains)
            if url:
                label = re.fullmatch(r"(\d{1,4})p?", str(entry.get("quality")), re.I)
                # A preselected HLS media playlist has no height for yt-dlp to filter.
                yield int(label[1]) if label else None, {"url": url, "type": kind}


class PlayerConfigExtractor(BaseExtractor):
    DOMAIN: str
    SITE_NAME: str
    EXTRA_DOMAINS = ()
    flat_directory = True
    retry_metadata = True

    async def extract(self, session):
        site = self.SITE_NAME
        domains = (self.DOMAIN, "ahcdn.com", *self.EXTRA_DOMAINS)
        page_url, video_id, slug = _video_page(self.url, self.DOMAIN, site)
        self.title = f"{site} - {video_id}"
        timeout = get_settings()["request_timeout_seconds"]
        response = await session.get(page_url, timeout=timeout, allow_redirects=False)
        if response.status_code in {404, 410}:
            raise SourceUnavailable(f"This video page is unavailable on {site}.")
        if response.status_code != 200:
            raise RuntimeError(f"{site} video page returned HTTP {response.status_code}")

        soup = BeautifulSoup(response.text, "html.parser")
        title = soup.select_one('meta[property="og:title"][content]')
        name = title["content"].strip() if title else ""
        if not name and (heading := soup.find("h1")):
            name = heading.get_text(" ", strip=True)
        self.title = sanitize_component(f"{site} - {video_id} {name or slug}", fallback=video_id)
        poster = soup.select_one('meta[property="og:image"][content]')
        if poster:
            self.thumbnail = media_url(page_url, poster["content"], domains)

        sources = _player_sources(soup)
        candidates = list(_listed_sources(sources, page_url, domains))
        # The site's HLS master ends in _TPL_.mp4 despite serving a playlist.
        master = media_url(page_url, sources.get("hlsAuto"), domains)
        await include_hls_master(candidates, session, master, page_url, timeout, domains)

        if not candidates:
            raise SourceUnavailable(f"{site} did not list a playable public video.", retryable=True)
        _, item = max(candidates, key=quality_key)
        item["referer"] = page_url
        item["filename"] = video_filename(name, video_id, site=self.DOMAIN.split(".")[0], fallback=slug)
        item["long_filename"] = True
        return [item]
