import re
from pathlib import PurePosixPath
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from backend.plugins.base import BaseExtractor
from backend.plugins.preview import page_preview, parse_page
from backend.plugins.utils import bounded_map


class EHentaiExtractor(BaseExtractor):
    URLS = ['e-hentai.org']

    def _gallery_info(self, soup):
        # 1. Get Title
        title_el = soup.find("h1", id="gn")
        if title_el:
            self.title = title_el.text.strip()
        else:
            self.title = "E-Hentai Gallery"
            
        # Append gallery ID to the title
        m_id = re.search(r'/g/(\d+)/', self.url)
        if m_id:
            gallery_id = m_id.group(1)
            self.title = f"{self.title} ({gallery_id})"
            
        self.title = re.sub(r'[\\/*?:"<>|]', "", self.title).strip()
            
        # 2. Get Thumbnail
        thumb = soup.select_one("#gd1 div")
        self.thumbnail = None
        if thumb and "background:transparent url(" in thumb.get("style", ""):
            m = re.search(r'url\((.*?)\)', thumb.get("style"))
            if m:
                self.thumbnail = m.group(1).strip("'\"")
        return self.title, self.thumbnail

    async def preview(self):
        def parse(soup):
            if soup.select_one("h1#gn"):
                return self._gallery_info(soup)
            return parse_page(soup)

        return await page_preview(self.url, parse, cookies={"nw": "1"})

    async def extract(self, session):
        session.cookies.set("nw", "1", domain=".e-hentai.org")
        resp = await session.get(self.url)
        soup = BeautifulSoup(resp.text, 'html.parser')
        self._gallery_info(soup)

        # 3. Get all pagination URLs
        page_links = soup.select("table.ptt td a")
        pages = set([self.url])
        for a in page_links:
            href = a.get("href")
            if href and "/g/" in href:
                pages.add(href)
                
        def get_p(u):
            m = re.search(r'\?p=(\d+)', u)
            return int(m.group(1)) if m else 0
            
        sorted_pages = sorted(list(pages), key=get_p)
        
        # 4. Extract all image page URLs and original filenames
        image_page_items = []
        for p_url in sorted_pages:
            if p_url != self.url:
                p_resp = await session.get(p_url)
                p_soup = BeautifulSoup(p_resp.text, 'html.parser')
            else:
                p_soup = soup
                
            links = p_soup.select("#gdt a")
            for a in links:
                img_page_url = a["href"]
                div = a.find("div")
                filename = None
                if div and div.has_attr("title"):
                    m = re.search(r'Page \d+: (.*)', div["title"])
                    if m:
                        filename = m.group(1).strip()
                image_page_items.append({
                    "page_url": img_page_url,
                    "filename": filename
                })
                
        # 5. Concurrently resolve real image URLs from image pages
        async def fetch_real_img(item):
            img_resp = await session.get(item["page_url"])
            img_soup = BeautifulSoup(img_resp.text, "html.parser")
            real_img = img_soup.select_one("#img[src]")
            if img_resp.status_code != 200 or not real_img:
                raise RuntimeError(f"E-Hentai image page unavailable: {item['page_url']}")
            url = real_img["src"]
            result = {"url": url, "referer": item["page_url"]}
            if filename := item["filename"]:
                # The reader can serve a WebP rendition of the original JPG/PNG.
                suffix = PurePosixPath(urlsplit(url).path).suffix.lower()
                if suffix in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".avif"}:
                    filename = str(PurePosixPath(filename).with_suffix(suffix))
                result["filename"] = filename
            return result

        results = await bounded_map(
            image_page_items, fetch_real_img, limit=3, runtime_limited=True, return_exceptions=True
        )
        self.extraction_errors = [str(result) for result in results if isinstance(result, Exception)]
        return [result for result in results if isinstance(result, dict)]
