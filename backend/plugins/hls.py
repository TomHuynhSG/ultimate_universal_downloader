"""Bounded HLS playlist reads and rendition discovery for site extractors."""

import re

from backend.core.streams import open_stream


MAX_PLAYLIST_BYTES = 512 * 1024


def hls_headers(referer, player_headers=None):
    """Only forward non-secret playback headers to playlists and fragments."""
    headers = {"Referer": referer}
    for name in ("Origin", "User-Agent"):
        value = (player_headers or {}).get(name)
        if value and "\r" not in value and "\n" not in value:
            headers[name] = value
    return headers


async def read_playlist(session, url, referer, timeout, *, player_headers=None):
    async with open_stream(
        session, "GET", url, headers=hls_headers(referer, player_headers), timeout=timeout,
        allow_redirects=False,
    ) as response:
        if response.status_code != 200:
            return ""
        data = bytearray()
        async for chunk in response.aiter_content():
            if len(data) + len(chunk) > MAX_PLAYLIST_BYTES:
                return ""
            data.extend(chunk)
    return data.decode("utf-8-sig", errors="replace")


def playlist_variants(text):
    """Yield (height or None, URI) for each stream in an HLS master."""
    if not text.lstrip("\ufeff \r\n").startswith("#EXTM3U"):
        return
    stream = None
    for line in map(str.strip, text.splitlines()):
        if line.startswith("#EXT-X-STREAM-INF:"):
            stream = line
        elif stream and line and not line.startswith("#"):
            match = re.search(r"\bRESOLUTION=\d+x(\d{1,4})(?:,|\s|$)", stream, re.I)
            yield int(match[1]) if match else None, line
            stream = None
