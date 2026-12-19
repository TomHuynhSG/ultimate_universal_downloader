"""Small page lookups for the queue, independent of media extraction."""

import asyncio
import re
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from bs4 import BeautifulSoup
from curl_cffi.requests import AsyncSession

from backend.core.streams import open_stream, validate_public_url


PREVIEW_BYTES = 512 * 1024
PREVIEW_TIMEOUT = 8


def preview_label(url):
    """Give the card a useful label even before the first network response."""
    parts = urlsplit(url)
    site = (parts.hostname or "").removeprefix("www.")
    slug = parts.path.rstrip("/").rsplit("/", 1)[-1]
    key = parse_qs(parts.query).get("viewkey")
    name = key[0] if key else re.sub(r"[-_]+", " ", unquote(slug))
    name = " ".join(name.split())[:180]
    return f"{site} - {name}" if name else site


async def fetch_document(
    url, *, payload=None, headers=None, cookies=None, limit=PREVIEW_BYTES, content_types=(),
):
    """Read at most `limit` bytes of a public page or a plugin metadata response.

    Plugins whose metadata is not HTML or JSON list the extra `content_types` they expect.
    """
    async with AsyncSession(impersonate="chrome", timeout=PREVIEW_TIMEOUT) as session:
        for name, value in (cookies or {}).items():
            session.cookies.set(name, value, domain=urlsplit(url).hostname)
        for _ in range(4):
            if urlsplit(url).port not in (None, 80, 443):
                raise ValueError("Unexpected preview port")
            url = await validate_public_url(url)
            async with open_stream(
                session, "POST" if payload else "GET", url, allow_redirects=False,
                json=payload, headers=headers,
            ) as response:
                if not payload and response.status_code in {301, 302, 303, 307, 308}:
                    url = urljoin(url, response.headers["location"])
                    continue
                if response.status_code != 200:
                    raise ValueError("Preview unavailable")
                mime = response.headers.get("content-type", "").partition(";")[0].lower()
                if mime and mime not in {
                    "text/html", "application/xhtml+xml", "application/json", *content_types,
                }:
                    raise ValueError("Unexpected preview content type")
                body = bytearray()
                async for chunk in response.aiter_content():
                    body.extend(chunk[:limit - len(body)])
                    if len(body) >= limit:
                        break
                return url, bytes(body)
    raise ValueError("Too many preview redirects")


def parse_page(soup):
    def meta(*names):
        for name in names:
            tag = soup.select_one(f'meta[property="{name}"], meta[name="{name}"]')
            if tag and tag.get("content", "").strip():
                return tag["content"].strip()
        return None

    title = meta("og:title", "twitter:title")
    if not title:
        heading = soup.select_one("h1, .detail-info-right-title-font, .reader-header-title-1") or soup.title
        if heading:
            title = heading.get_text(" ", strip=True)
    if title and title.lower().startswith(("just a moment", "access denied")):
        return None, None

    image = meta("og:image:secure_url", "og:image", "twitter:image", "twitter:image:src")
    if not image:
        cover = soup.select_one(
            'link[rel="image_src"], .cover img, .summary_image img, img.detail-info-cover-img, video[poster]'
        )
        if cover:
            image = cover.get("poster") or cover.get("data-src") or cover.get("src") or cover.get("href")
    return title, image


async def page_preview(url, parse=parse_page, **options):
    page_url, body = await fetch_document(url, **options)

    def read_page():
        return parse(BeautifulSoup(body.decode("utf-8", errors="replace"), "html.parser"))

    title, image = await asyncio.to_thread(read_page)
    return title, urljoin(page_url, image) if image else None


def preview_fields(title, thumbnail):
    fields = {}
    if isinstance(title, str) and title.strip():
        fields["title"] = " ".join(title.split())[:300]
    if isinstance(thumbnail, str) and len(thumbnail) <= 4096:
        try:
            parts = urlsplit(thumbnail)
            if (
                parts.scheme in {"http", "https"} and parts.hostname
                and parts.username is None and parts.port in (None, 80, 443)
                and not re.search(r"[\\\s\x00-\x1f]", thumbnail)
            ):
                # The image proxy checks DNS and every redirect when the card is visible.
                fields["thumbnail"] = thumbnail
        except ValueError:
            pass
    return fields
