import base64
import json
import re
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from backend.core.config import get_settings
from backend.core.paths import sanitize_component
from backend.plugins.base import BaseExtractor, SourceUnavailable
from backend.plugins.video import media_url


class HentaiReadExtractor(BaseExtractor):
    URLS = ["hentairead.com/hentai/", "hentairead.moe/hentai/"]
    HOMEPAGE_HOST = "hentairead.moe"

    async def _moe_reader(self, session):
        parts = urlsplit(self.url)
        match = re.fullmatch(r"/hentai/([\w-]+)(?:/([\w-]+)/p/[1-9]\d*)?/?", parts.path)
        if not match or parts.hostname not in {"www.hentairead.moe", "hentairead.moe"}:
            raise ValueError("Use a HentaiRead gallery or reader link.")
        slug, language = match.groups()
        gallery = f"https://hentairead.moe/hentai/{slug}"
        timeout = get_settings()["request_timeout_seconds"]

        async def fetch(url):
            response = await session.get(url, timeout=timeout, allow_redirects=False)
            if response.status_code != 200:
                raise SourceUnavailable(f"HentaiRead returned HTTP {response.status_code}.")
            return BeautifulSoup(response.text, "html.parser")

        if not language:
            soup = await fetch(gallery)
            for link in soup.select("a[href]"):
                reader = urljoin(gallery, link["href"])
                found = re.fullmatch(re.escape(gallery) + r"/([\w-]+)/p/1/?", reader)
                if found:
                    language = found[1]
                    break
            if not language:
                raise SourceUnavailable("HentaiRead did not list a reader for this gallery.")

        reader = f"{gallery}/{language}/p/1"
        soup = await fetch(reader)
        heading = soup.select_one("h1 a") or soup.find("h1")
        title = heading.get_text(" ", strip=True) if heading else slug
        if gallery_id := re.search(r"-(\d+)$", slug):
            title = f"{title} ({gallery_id[1]})"
        self.title = sanitize_component(title, fallback="HentaiRead")
        domains = ("readimg.site", "hentairead.moe")
        poster = soup.select_one('meta[property="og:image"][content]')
        if poster:
            self.thumbnail = media_url(reader, poster["content"], domains)

        # Both reader layouts render the same numbered pages in separate templates.
        pages = {}
        for image in soup.select("img[alt][src]"):
            number = re.fullmatch(r"Page ([1-9]\d*)", image["alt"], re.I)
            url = media_url(reader, image["src"], domains)
            if number and url and urlsplit(url).path.startswith("/galleries/"):
                pages.setdefault(int(number[1]), url)
        if not pages:
            raise SourceUnavailable("HentaiRead did not list any public reader pages.")
        container = soup.select_one('[x-data^="reader("]')
        total = re.search(r"\btotal:\s*(\d+)", container["x-data"]) if container else None
        if max(pages) != len(pages) or (total and int(total[1]) != len(pages)):
            raise RuntimeError("HentaiRead returned an incomplete page list.")
        return [{"url": pages[n], "referer": reader} for n in sorted(pages)]

    async def extract(self, session):
        if (urlsplit(self.url).hostname or "").endswith(".moe"):
            return await self._moe_reader(session)
        read_url = self.url
        
        # If the user passed the main gallery page, we need to append the chapter reading path.
        # Typically HentaiRead's first page is at /english/p/1/
        if not re.search(r'/p/\d+/?', read_url):
            read_url = read_url.rstrip('/') + '/english/p/1/'
            
        resp = await session.get(read_url)
        if resp.status_code == 404 and 'english/p/1' in read_url:
            # Fallback: Maybe it's not "english". Fetch the main page and look for the chapter link.
            main_url = self.url.split('/english/p/')[0].rstrip('/') + '/'
            resp_main = await session.get(main_url)
            soup_main = BeautifulSoup(resp_main.text, 'html.parser')
            
            # Find the first chapter link
            chapter_link = soup_main.select_one('li.wp-manga-chapter a')
            if chapter_link:
                read_url = chapter_link.get('href')
                resp = await session.get(read_url)
            else:
                raise Exception("Could not find the reading page link from the main gallery page.")
        
        if resp.status_code != 200:
            raise Exception(f"Failed to fetch HentaiRead reading page: HTTP {resp.status_code}")
            
        soup = BeautifulSoup(resp.text, 'html.parser')
        
        # 1. Extract Title, Artist, and ID from the page title
        title_str = soup.title.string if soup.title else ""
        # Example: Reading Toaru Jukujo... Page 1 of 34 by "Tsukino Jyogi" - #291814 - ...
        m_title = re.search(r'Reading (.*?) Page \d+ of \d+ by "(.*?)" - #(\d+)', title_str)
        if m_title:
            raw_title = f"{m_title.group(1)} by {m_title.group(2)} ({m_title.group(3)})"
        else:
            # Fallback parsing
            m_title2 = re.search(r'Reading (.*?) Page', title_str)
            raw_title = m_title2.group(1) if m_title2 else "Unknown HentaiRead Gallery"
            
        self.title = re.sub(r'[\\/*?:"<>|]', "", raw_title).strip()
        
        # 2. Extract base64 encoded JSON payload (window.m...)
        images_data = None
        for script in soup.find_all('script'):
            text = script.text
            if text and 'window.m' in text and 'eyJ' in text:
                m_b64 = re.search(r"window\.m[A-Za-z0-9_]+ = '(eyJ[A-Za-z0-9+/=]+)'", text)
                if m_b64:
                    b64 = m_b64.group(1)
                    # Fix padding if necessary
                    b64 += "=" * ((4 - len(b64) % 4) % 4)
                    decoded = base64.b64decode(b64).decode('utf-8')
                    try:
                        images_data = json.loads(decoded)['data']['chapter']['images']
                    except Exception:
                        pass
                    break
                    
        if not images_data:
            raise Exception("Failed to locate the base64 encoded image payload in HentaiRead.")
            
        # 3. Extract the CDN Base URL
        base_url = "https://henread.xyz" # default fallback
        m_extra = re.search(r'var chapterExtraData = (\{.*?\});', resp.text)
        if m_extra:
            try:
                extra = json.loads(m_extra.group(1))
                base_url = extra.get('baseUrl', base_url)
            except Exception:
                pass
                
        # 4. Construct Media URLs
        # Note: The backend engine automatically attaches 'Referer': self.url
        media_items = []
        for img in images_data:
            img_url = f"{base_url.rstrip('/')}/{img['src']}"
            media_items.append(img_url)
            
        return media_items
