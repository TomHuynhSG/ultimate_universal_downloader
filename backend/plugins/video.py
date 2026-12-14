"""Source selection and filenames for single-video page extractors."""

import re
from urllib.parse import urljoin, urlsplit

from curl_cffi.requests.exceptions import RequestException

from backend.core.paths import MAX_MOVIE_FILENAME_LENGTH, sanitize_component
from backend.plugins.hls import playlist_variants, read_playlist


def video_filename(title, video_id, *, site, fallback="Video"):
    suffix = f" {video_id} - {site}.mp4"
    limit = MAX_MOVIE_FILENAME_LENGTH - len(suffix)
    name = sanitize_component(title, fallback="", max_length=limit)
    if not name:
        name = sanitize_component(fallback, fallback="Video", max_length=limit)
    return name + suffix


def quality_key(candidate):
    height, item = candidate
    return height == 720, height == 1080, height or 0, item["type"] == "video"


def select_video(candidates, page_url, filename):
    """Prefer direct MP4 and keep distinct backups at the chosen resolution."""
    ranked = sorted(candidates, key=quality_key, reverse=True)
    height = ranked[0][0]
    mirrors = {}
    for h, item in ranked:
        if h == height and item["url"] not in mirrors:
            source = "MP4" if item["type"] == "video" else "HLS"
            mirrors[item["url"]] = {**item, "referer": page_url, "source": source}
    item, *alternatives = mirrors.values()
    if height and alternatives:
        item["alternatives"] = alternatives
    return {**item, "filename": filename, "long_filename": True}


def media_url(base, value, domains):
    if not isinstance(value, str) or not value or re.search(r"[\\\s\x00-\x1f]", value):
        return None
    try:
        url = urljoin(base, value)
        parts = urlsplit(url)
        host = parts.hostname or ""
        if (
            parts.scheme == "https" and parts.username is None and parts.port in {None, 443}
            and re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)*", host)
            and any(host == domain or host.endswith("." + domain) for domain in domains)
        ):
            return url
    except ValueError:
        pass
    return None


async def include_hls_master(candidates, session, master, page_url, timeout, domains):
    """Check an unlabelled master only if it could improve the resolution."""
    if not master or any(height == 720 for height, _ in candidates):
        return
    try:
        playlist = await read_playlist(session, master, page_url, timeout)
    except (RequestException, TimeoutError):
        if not candidates:
            raise
        return
    if not playlist.startswith("#EXTM3U"):
        return
    # yt-dlp reads the master again, so check all the URLs it can choose from.
    for line in map(str.strip, playlist.splitlines()):
        if line and not line.startswith("#") and not media_url(master, line, domains):
            return
        for uri in re.findall(r'\bURI="([^"]+)"', line):
            if not media_url(master, uri, domains):
                return
    if "#EXTINF:" in playlist:
        candidates.append((None, {"url": master, "type": "hls"}))
        return
    for height, _ in playlist_variants(playlist):
        candidates.append((height, {"url": master, "type": "hls", "height": height}))
