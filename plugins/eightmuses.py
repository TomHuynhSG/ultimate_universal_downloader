import asyncio
import html
import json
import re
import urllib.parse

from bs4 import BeautifulSoup

from backend.core.config import get_settings
from backend.core.paths import sanitize_component
from backend.plugins.base import BaseExtractor, SourceUnavailable
from backend.plugins.preview import page_preview, parse_page
from backend.plugins.utils import bounded_map, deduplicate


class EightMusesExtractor(BaseExtractor):
    URLS = ["8muses.com", "8muses.io"]

    def __init__(self, url, progress_callback=None):
        super().__init__(url, progress_callback)
        # Nested albums each have their own worker pool. Share one HTTP limit.
        self._page_slots = asyncio.Semaphore(min(6, get_settings().get("max_extract_concurrency", 6)))

    @staticmethod
    def _gallery_info(soup, page_url):
        for script in soup.select('script[type="application/ld+json"]'):
            try:
                data = json.loads(script.get_text())
            except json.JSONDecodeError:
                continue
            entries = data.get("@graph", [data]) if isinstance(data, dict) else []
            gallery = next((
                entry for entry in entries if isinstance(entry, dict)
                and entry.get("numberOfPages") and entry.get("url", page_url).rstrip("/") == page_url
            ), None)
            if gallery:
                return gallery
        return None

    async def preview(self):
        parsed = urllib.parse.urlsplit(self.url)
        match = re.fullmatch(r"/g/([0-9]+)/?", parsed.path)
        if parsed.hostname not in {"8muses.io", "www.8muses.io"} or not match:
            return await super().preview()
        gallery_id = match[1]
        page_url = f"https://8muses.io/g/{gallery_id}"

        def parse(soup):
            gallery = self._gallery_info(soup, page_url)
            if not gallery:
                return parse_page(soup)
            title = gallery.get("name") or gallery.get("headline") or "8Muses"
            return f"{title} ({gallery_id})", f"https://8muses.io/api/legacy-media/{gallery_id}/1?variant=thumbnail"

        return await page_preview(page_url, parse)

    async def _gallery(self, session, gallery_id):
        # 8muses.io has a numbered reader and publishes the count in JSON-LD.
        page_url = f"https://8muses.io/g/{gallery_id}"
        timeout = get_settings()["request_timeout_seconds"]
        response = await session.get(page_url, timeout=timeout, allow_redirects=False)
        if response.status_code != 200:
            raise SourceUnavailable(f"8Muses gallery returned HTTP {response.status_code}.")
        soup = BeautifulSoup(response.text, "html.parser")
        gallery = self._gallery_info(soup, page_url)
        if not gallery or not re.fullmatch(r"[1-9]\d{0,4}", str(gallery["numberOfPages"])):
            raise SourceUnavailable("8Muses did not list the gallery pages.")

        title = gallery.get("name") or gallery.get("headline") or "8Muses"
        self.title = sanitize_component(f"{title} ({gallery_id})", fallback=gallery_id)
        base = f"https://8muses.io/api/legacy-media/{gallery_id}"
        # The reader URLs have no suffix. Inspect the first public redirect
        # to distinguish newer WebP galleries from earlier JPEG galleries.
        first = await session.head(
            f"{base}/1", headers={"Referer": page_url}, timeout=timeout, allow_redirects=False
        )
        location = urllib.parse.urlsplit(first.headers.get("location", ""))
        extension = location.path.rsplit(".", 1)[-1].lower()
        if first.status_code == 200:
            extension = first.headers.get("content-type", "").split(";")[0].removeprefix("image/")
        elif (
            first.status_code not in {301, 302, 307, 308}
            or location.scheme != "https" or location.hostname != "cdn.8muses.io"
        ):
            raise SourceUnavailable("8Muses did not return a public image.")
        if extension not in {"jpg", "jpeg", "webp", "png", "gif", "avif"}:
            raise SourceUnavailable("Unrecognized 8Muses image format.")
        self.thumbnail = f"{base}/1?variant=thumbnail"
        return [
            {"url": f"{base}/{n}", "referer": page_url, "filename": f"{n:04d}.{extension}"}
            for n in range(1, int(gallery["numberOfPages"]) + 1)
        ]

    @staticmethod
    def rot47(value):
        return "".join(
            chr(33 + ((ord(character) - 33 + 47) % 94))
            if 33 <= ord(character) <= 126
            else character
            for character in value
        )

    async def get_page_data(self, session, url):
        async with self._page_slots:
            response = await session.get(url, timeout=get_settings()["request_timeout_seconds"])
        if response.status_code != 200:
            raise RuntimeError(f"8Muses returned HTTP {response.status_code}: {url}")
        soup = BeautifulSoup(response.text, "html.parser")
        for script in soup.find_all("script"):
            text = script.get_text().strip()
            if text.startswith("!L"):
                decoded = self.rot47(html.unescape(text))
                start = decoded.find("{")
                if start >= 0:
                    try:
                        return json.loads(decoded[start:])
                    except json.JSONDecodeError:
                        continue
        raise RuntimeError(f"8Muses page data was not found: {url}")

    @staticmethod
    def page_url(url, page):
        parsed = urllib.parse.urlparse(url)
        query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        query.pop("page", None)
        path = parsed.path.rstrip("/")
        if page > 1:
            path += f"/{page}"
        return urllib.parse.urlunparse(parsed._replace(
            path=path, query=urllib.parse.urlencode(query), fragment=""
        ))

    async def extract_recursive(self, session, current_url, current_folder, visited):
        canonical = urllib.parse.urlunparse(urllib.parse.urlparse(current_url)._replace(query="", fragment=""))
        if canonical in visited:
            return []
        visited.add(canonical)

        data = await self.get_page_data(session, current_url)
        if self.title is None:
            album = data.get("album") or {}
            self.title = sanitize_component(
                album.get("name") or album.get("displayName"), fallback="8Muses Comics"
            )
        domain = urllib.parse.urlparse(current_url).netloc

        def process(page_data):
            result = []
            for picture in page_data.get("pictures", []):
                uri = picture.get("publicUri")
                if uri:
                    result.append(
                        {
                            "url": f"https://{domain}/image/fl/{uri}.jpg",
                            "folder": current_folder,
                            "filename": f"{picture.get('name', picture.get('id'))}.jpg",
                        }
                    )
            return result

        pages = max(1, int(data.get("pages", 1)))
        current_page = int(data.get("page") or 1)
        if current_page > 1 and urllib.parse.urlsplit(current_url).path.endswith(f"/{current_page}"):
            parsed = urllib.parse.urlsplit(current_url)
            current_url = parsed._replace(path=parsed.path.rsplit("/", 1)[0]).geturl()
        remaining_page_numbers = [n for n in range(1, pages + 1) if n != current_page]

        async def fetch_page(number):
            result = await self.get_page_data(session, self.page_url(current_url, number))
            if int(result.get("page") or 1) != number:
                raise RuntimeError(f"8Muses did not return the requested album page {number}")
            return result

        page_results = await bounded_map(
            remaining_page_numbers,
            fetch_page,
            limit=6,
            runtime_limited=True,
            return_exceptions=True,
        )
        page_data = [data] + [result for result in page_results if isinstance(result, dict)]
        page_data.sort(key=lambda result: int(result.get("page") or 1))
        self.extraction_errors.extend(
            str(result) for result in page_results if isinstance(result, Exception)
        )
        media = [item for result in page_data for item in process(result)]
        albums = deduplicate(
            [
                album for result in page_data for album in result.get("albums", [])
                if album.get("permalink") and not album.get("isPrivate")
            ],
            key=lambda album: album.get("id") or album.get("permalink"),
        )

        async def fetch_album(album):
            permalink = album["permalink"]
            name = sanitize_component(
                album.get("name") or album.get("displayName") or permalink.rsplit("/", 1)[-1],
                fallback="Unknown",
            )
            folder = f"{current_folder} - {name}" if current_folder else name
            url = urllib.parse.urljoin(current_url, f"/porn/album/{permalink}")
            return await self.extract_recursive(session, url, folder, visited)

        album_results = await bounded_map(
            albums,
            fetch_album,
            limit=4,
            runtime_limited=True,
            return_exceptions=True,
        )
        self.extraction_errors.extend(
            str(result) for result in album_results if isinstance(result, Exception)
        )
        media.extend(
            item for result in album_results if isinstance(result, list) for item in result
        )
        return media

    async def extract(self, session):
        self.title = None
        self.extraction_errors = []
        parsed = urllib.parse.urlsplit(self.url)
        if parsed.hostname in {"8muses.io", "www.8muses.io"}:
            match = re.fullmatch(r"/g/([0-9]+)/?", parsed.path)
            if match:
                return await self._gallery(session, match[1])
        media = await self.extract_recursive(session, self.url.rstrip("/"), "", set())
        if not media:
            raise RuntimeError("No 8Muses media was found")
        return media
