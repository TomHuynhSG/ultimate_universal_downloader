"""Select a public Pornhub video using the current player's media definitions."""

import json
import re
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup, SoupStrainer
from curl_cffi.requests.exceptions import RequestException

from backend.core.config import get_settings
from backend.core.paths import sanitize_component
from backend.plugins.base import BaseExtractor, InvalidVideoURL, SourceUnavailable
from backend.plugins.video import include_hls_master, media_url, select_video, video_filename


PAGE_HOSTS = {"pornhub.com", "www.pornhub.com"}
MEDIA_DOMAINS = ("pornhub.com", "phncdn.com")


def _video_page(url):
    parts = urlsplit(url)
    keys = parse_qs(parts.query, keep_blank_values=True).get("viewkey", [])
    if (
        parts.scheme not in {"http", "https"}
        or parts.hostname not in PAGE_HOSTS
        or parts.username is not None
        or parts.port not in {None, 80, 443}
        or parts.path != "/view_video.php"
        or len(keys) != 1
        or not re.fullmatch(r"[a-zA-Z0-9]{1,32}", keys[0])
    ):
        raise InvalidVideoURL("Use a Pornhub view_video.php link with a single viewkey.")
    return f"https://www.pornhub.com/view_video.php?viewkey={keys[0]}", keys[0]


def _player_data(soup):
    # Read only the main player object. Related videos can have their own metadata.
    for script in soup.find_all("script", src=False):
        text = script.string or ""
        match = re.search(r"\bflashvars(?:_\d+)?\s*=\s*(?=\{)", text)
        if not match:
            continue
        try:
            data, _ = json.JSONDecoder().raw_decode(text, match.end())
        except json.JSONDecodeError:
            continue
        if isinstance(data, dict):
            return data
    return {}


def _sources(definitions, page_url):
    for entry in definitions:
        if not isinstance(entry, dict):
            continue
        url = media_url(page_url, entry.get("videoUrl"), MEDIA_DOMAINS)
        if not url:
            continue
        parts = urlsplit(url)
        path = parts.path.lower()
        if entry.get("format") == "mp4" and parts.hostname in PAGE_HOSTS and path == "/video/get_media":
            yield "metadata", None, url
            continue
        if entry.get("format") == "mp4" and path.endswith(".mp4"):
            kind = "video"
        elif entry.get("format") == "hls" and path.endswith(".m3u8"):
            kind = "hls"
        else:
            continue
        quality = entry.get("quality")
        if quality is None:
            quality = entry.get("height")
        label = re.fullmatch(r"([1-9]\d{1,3})p?", str(quality), re.I)
        yield kind, int(label[1]) if label else None, url


async def _mp4_list(session, url, page_url, timeout):
    try:
        response = await session.get(
            url, headers={"Referer": page_url}, timeout=timeout, allow_redirects=False
        )
        if response.status_code == 200:
            entries = response.json()
            if isinstance(entries, list):
                return entries
    except (RequestException, TimeoutError, ValueError):
        # The public HLS streams on the page are independent of the MP4 list.
        pass
    return []


class PornHubExtractor(BaseExtractor):
    URLS = ["pornhub.com/view_video.php"]
    HOMEPAGE_HOST = "www.pornhub.com"
    flat_directory = True
    retry_metadata = True

    async def extract(self, session):
        page_url, viewkey = _video_page(self.url)
        self.title = f"Pornhub - {viewkey}"
        timeout = get_settings()["request_timeout_seconds"]
        response = await session.get(page_url, timeout=timeout, allow_redirects=False)
        if response.status_code in {403, 404, 410, 451}:
            raise SourceUnavailable("This Pornhub video is unavailable.")
        if response.status_code != 200:
            raise RuntimeError(f"Pornhub video page returned HTTP {response.status_code}")

        soup = BeautifulSoup(response.text, "html.parser", parse_only=SoupStrainer(["script", "meta", "h1"]))
        player = _player_data(soup)
        if any(str(player.get(key)).lower() in {"true", "1"} for key in (
            "video_unavailable", "video_unavailable_country"
        )):
            raise SourceUnavailable("This Pornhub video is unavailable.")
        heading = soup.select_one("h1.title .inlineFree, h1#videoTitle .inlineFree")
        title = heading.get_text(" ", strip=True) if heading else ""
        if not title and (meta := soup.select_one('meta[property="og:title"][content]')):
            title = meta["content"].strip()
        title = title or player.get("video_title") or "Video"
        self.title = sanitize_component(f"Pornhub - {viewkey} {title}", fallback=viewkey)
        poster = soup.select_one('meta[property="og:image"][content]')
        image = poster["content"] if poster else player.get("image_url")
        self.thumbnail = media_url(page_url, image, MEDIA_DOMAINS)

        definitions = player.get("mediaDefinitions")
        sources = list(_sources(definitions, page_url)) if isinstance(definitions, list) else []
        # The remote MP4 entry describes a list, even when it has a height.
        endpoint = next((url for kind, _, url in sources if kind == "metadata"), None)
        if endpoint:
            entries = await _mp4_list(session, endpoint, page_url, timeout)
            sources.extend(_sources(entries, page_url))

        candidates = [
            (height, {"url": url, "type": kind, "height": height})
            for kind, height, url in sources
            if kind == "video" or (kind == "hls" and height)
        ]
        master = next((url for kind, h, url in sources if kind == "hls" and not h), None)
        await include_hls_master(candidates, session, master, page_url, timeout, MEDIA_DOMAINS)
        if not candidates:
            raise SourceUnavailable("Pornhub did not list a playable public video.", retryable=True)

        filename = video_filename(title, viewkey, site="pornhub")
        return [select_video(candidates, page_url, filename)]
