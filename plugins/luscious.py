import base64
import json
import re
from urllib.parse import parse_qsl, urlencode, urlsplit

from bs4 import BeautifulSoup

from backend.core.config import get_settings
from backend.core.media import MediaProcessor
from backend.plugins.base import BaseExtractor
from backend.plugins.utils import bounded_map, deduplicate
from backend.plugins.video import media_url


class LusciousExtractor(BaseExtractor):
    URLS = ["luscious.net", "www.luscious.net", "members.luscious.net"]
    # Use MP4 as an efficient transport for GIF animations when FFmpeg is
    # available, but always finalize those items with a .gif filename.
    OTHER_MEDIA_EXTENSIONS = ("mp4", "jpg", "png", "webp", "avif")

    @staticmethod
    def _thumbnail(value):
        url = media_url("https://www.luscious.net/", value, ("luscious.net",))
        if url and re.search(r"\.\d+x\d+\.(?:jpe?g|webp|avif|png)$", url, re.I):
            return url
        return None

    @classmethod
    def _album_page(cls, soup, page_number):
        # The server-rendered cache separates album pictures from recommendations.
        for script in soup.find_all("script", src=False):
            match = re.search(r"window\.__ANANSI_CACHE__\s*=\s*[\x60'\"]([A-Za-z0-9+/=]+)", script.string or "")
            if not match:
                continue
            try:
                cache = json.loads(base64.b64decode(match[1]))
            except ValueError:
                continue
            if not isinstance(cache, dict):
                continue
            for key, value in cache.items():
                if not key.startswith("POST /api/v1/picture/list_in_album "):
                    continue
                data = value["data"]
                info = data["info"]
                if int(info["page"]) != page_number:
                    raise RuntimeError(f"Luscious returned the wrong album page for page {page_number}")
                urls = []
                for item in data["items"]:
                    sizes = sorted(item.get("thumbnails") or [], key=lambda t: t.get("width", 0), reverse=True)
                    for size in sizes:
                        if url := cls._thumbnail(size.get("url")):
                            urls.append(url)
                            break
                return urls, int(info["total_pages"])

        # Earlier pages only embed the thumbnails and pagination in HTML.
        images = soup.select('a[href*="/pictures/album/"] img') or soup.select('img[src*="ah-img.luscious.net"]')
        urls = [
            url for image in images
            if (url := cls._thumbnail(image.get("src"))) and "avatar" not in url.lower()
        ]
        pages = [int(a.text.strip()) for a in soup.select(".o-pagination-item") if a.text.strip().isdigit()]
        return urls, max(pages, default=1)

    async def extract(self, session):
        settings = get_settings()
        timeout = settings["request_timeout_seconds"]
        parts = urlsplit(self.url)
        query = dict(parse_qsl(parts.query))
        query.pop("page", None)
        album_url = parts._replace(query=urlencode(query), fragment="").geturl()
        response = await session.get(album_url, timeout=timeout)
        if response.status_code != 200:
            raise RuntimeError(f"Luscious returned HTTP {response.status_code}")
        soup = BeautifulSoup(response.text, "html.parser")
        heading = soup.find("h1")
        title = heading.get_text(strip=True) if heading else "Unknown Album"
        if match := re.search(r"_(\d+)(?:/|$)", self.url):
            title = f"{title} ({match.group(1)})"
        self.title = title
        if image := soup.find("meta", {"property": "og:image"}):
            self.thumbnail = image.get("content")

        thumbnails, max_page = self._album_page(soup, 1)
        if not 1 <= max_page <= 10000:
            raise RuntimeError("Invalid Luscious page count")

        async def fetch_page(page_number):
            url = parts._replace(query=urlencode({**query, "page": page_number}), fragment="").geturl()
            page = await session.get(url, timeout=timeout)
            if page.status_code != 200:
                raise RuntimeError(f"Luscious page {page_number} returned HTTP {page.status_code}")
            return self._album_page(BeautifulSoup(page.text, "html.parser"), page_number)[0]

        page_results = await bounded_map(
            range(2, max_page + 1),
            fetch_page,
            limit=6,
            runtime_limited=True,
            return_exceptions=True,
        )
        self.extraction_errors = [
            str(result) for result in page_results if isinstance(result, Exception)
        ]
        thumbnails.extend(
            value for result in page_results if isinstance(result, list) for value in result
        )
        thumbnails = deduplicate(thumbnails)
        if not thumbnails:
            raise RuntimeError("No Luscious media thumbnails were found")

        conversion_available = MediaProcessor.can_convert_to_gif()

        async def probe(index_and_url):
            index, thumbnail = index_and_url
            base = re.sub(r"\.\d+x\d+\.\w+$", "", thumbnail)
            gif_candidate = f"{base}.gif"
            try:
                gif_head = await session.head(gif_candidate, timeout=timeout)
            except Exception:
                gif_head = None

            if gif_head and gif_head.status_code == 200:
                if conversion_available:
                    mp4_candidate = f"{base}.mp4"
                    try:
                        mp4_head = await session.head(mp4_candidate, timeout=timeout)
                    except Exception:
                        mp4_head = None
                    if mp4_head and mp4_head.status_code == 200:
                        return {
                            "url": mp4_candidate,
                            "filename": f"{index + 1:03d}.gif",
                            "referer": self.url,
                            "convert_to": "gif",
                            "fallback_url": gif_candidate,
                        }
                return {
                    "url": gif_candidate,
                    "filename": f"{index + 1:03d}.gif",
                    "referer": self.url,
                }

            for extension in self.OTHER_MEDIA_EXTENSIONS:
                candidate = f"{base}.{extension}"
                try:
                    head = await session.head(candidate, timeout=timeout)
                    if head.status_code == 200:
                        return {
                            "url": candidate,
                            "filename": f"{index + 1:03d}.{extension}",
                            "referer": self.url,
                        }
                except Exception:
                    continue
            return {
                "url": thumbnail,
                "filename": f"{index + 1:03d}_thumb.{thumbnail.rsplit('.', 1)[-1]}",
                "referer": self.url,
            }

        async def progress(completed, total, errors):
            await self.report_progress(
                phase="probing", completed=completed, total=total, errors=errors
            )

        results = await bounded_map(
            list(enumerate(thumbnails)),
            probe,
            limit=20,
            runtime_limited=True,
            return_exceptions=True,
            on_progress=progress,
        )
        self.extraction_errors.extend(
            str(result) for result in results if isinstance(result, Exception)
        )
        media = [result for result in results if isinstance(result, dict)]
        if not media:
            raise RuntimeError("Every Luscious CDN probe failed")
        return media
