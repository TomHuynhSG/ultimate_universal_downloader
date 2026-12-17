import json
import re
from bs4 import BeautifulSoup

from backend.plugins.base import BaseExtractor
from backend.plugins.preview import page_preview, parse_page


class NHentaiExtractor(BaseExtractor):
    URLS = ["nhentai.net/g/"]

    @staticmethod
    def _gallery(soup):
        # The page embeds the gallery API response in a SvelteKit script.
        for script in soup.select('script[type="application/json"][data-url*="/api/v2/galleries/"]'):
            if body := json.loads(script.string).get("body"):
                return json.loads(body)
        return {}

    @staticmethod
    def _metadata(gallery):
        titles = gallery.get("title", {})
        name = titles.get("english") or titles.get("pretty") or titles.get("japanese") or "Unknown nhentai Gallery"
        artists = [tag["name"] for tag in gallery.get("tags", []) if tag.get("type") == "artist"]
        suffix = f" by {', '.join(artists)}" if artists else ""
        title = re.sub(r'[\\/*?:"<>|]', "", f"{name}{suffix} ({gallery.get('id')})").strip()
        thumb = gallery.get("thumbnail", {}).get("path")
        return title, f"https://t.nhentai.net/{thumb}" if thumb else None

    async def preview(self):
        def parse(soup):
            gallery = self._gallery(soup)
            return self._metadata(gallery) if gallery else parse_page(soup)

        return await page_preview(self.url, parse)

    async def extract(self, session):
        resp = await session.get(self.url)
        gallery = self._gallery(BeautifulSoup(resp.text, "html.parser"))
        self.title, self.thumbnail = self._metadata(gallery)
        media_items = [
            f"https://i.nhentai.net/{page['path']}"
            for page in gallery.get("pages", []) if page.get("path")
        ]
        if not media_items:
            raise Exception("Failed to find gallery data in the page HTML. Are you sure this is a valid nhentai gallery URL?")
        return media_items
