import json
import re
import urllib.parse
from backend.core.config import get_settings
from backend.plugins.base import BaseExtractor, SourceUnavailable
from backend.plugins.preview import fetch_document
from backend.plugins.utils import bounded_map
from playwright.async_api import async_playwright

class AllMangaExtractor(BaseExtractor):
    URLS = ['allmanga.to']

    IMAGE_ORIGIN = "https://aln.youtube-anime.com"

    @classmethod
    def _image_url(cls, value):
        if isinstance(value, dict):
            value = value.get("url")
        if not isinstance(value, str) or not value.strip():
            return None
        url = urllib.parse.urljoin(cls.IMAGE_ORIGIN + "/", value.strip())
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        if (
            parts.scheme == "https" and parts.username is None and parts.port in (None, 443)
            and (host.endswith(".youtube-anime.com") or host in {
                "s4.anilist.co", "s.anilist.co", "upload.allmanga.to", "cdn.allanime.day",
                "cm.blazefast.co", "zjcdn.msh.org", "s2.msd.org",
            })
        ):
            return url
        return None

    async def preview(self):
        match = re.search(r"/(?:manga|read)/([a-zA-Z0-9]+)", self.url)
        if not match:
            return None, None
        _, body = await fetch_document(
            "https://api.allanime.day/api",
            payload={"query": '{ manga(_id:"%s") { name thumbnail } }' % match[1]},
            headers={"Origin": "https://allmanga.to", "Referer": "https://allmanga.to/"},
        )
        manga = json.loads(body)["data"]["manga"]
        return manga.get("name"), self._image_url(manga.get("thumbnail"))

    async def extract_single(self, session, manga_id, chapter_string, translation="sub"):
        if translation not in {"sub", "raw"} or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", str(chapter_string)):
            raise ValueError("Invalid AllManga chapter")
        query = '''
        {
          chaptersForRead(mangaId:"%s", translationType:%s, chapterString:"%s") {
            edges {
              pictureUrls
              pictureUrlsProcessed
              pictureUrlHead
            }
          }
        }
        ''' % (manga_id, translation, chapter_string)

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Origin": "https://allmanga.to",
            "Referer": "https://allmanga.to/",
            "Content-Type": "application/json"
        }

        api_url = "https://api.allanime.day/api"
        r = await session.post(api_url, json={"query": query}, headers=headers)
        data = r.json()

        if data.get('errors'):
            err = data['errors'][0].get('message', '')
            if err == "NEED_CAPTCHA":
                raise Exception("NEED_CAPTCHA: Cloudflare block active. Captcha cookies are required.")
            elif "countryOfOrigin" in err:
                raise Exception("TOBEPARSED: API returned encrypted tobeparsed payload. Captcha cookies are required.")
            else:
                raise Exception(f"GraphQL Error: {err}")

        chapters = (data.get("data") or {}).get("chaptersForRead")
        edges = chapters.get("edges") if isinstance(chapters, dict) else chapters
        if not edges:
            raise SourceUnavailable(f"AllManga did not list chapter {chapter_string}.")
        chapter = edges[0]
        # Processed can be a count, not a list of pages.
        pictures = chapter.get("pictureUrls") or chapter.get("pictureUrlsProcessed")
        if not isinstance(pictures, list) or not pictures:
            raise RuntimeError(f"AllManga returned no images for chapter {chapter_string}")
        items = []
        for picture in pictures:
            url = self._image_url(picture)
            if not url:
                raise RuntimeError(f"Invalid AllManga image in chapter {chapter_string}")
            items.append({"url": url, "referer": "https://allmanga.to/", "folder": f"Chapter {chapter_string}"})
        return items

    async def extract(self, session):
        # Determine if it's a chapter or full manga
        # Format: https://allmanga.to/manga/sWvMacT74hFPND7ac or https://allmanga.to/manga/sWvMacT74hFPND7ac/chapter-1-sub

        match = re.search(r'/(?:manga|read)/([a-zA-Z0-9]+)', self.url)
        if not match:
            raise Exception("Invalid allmanga URL. Expected /manga/ID format.")

        manga_id = match.group(1)

        chapter_match = re.search(r'/chapter-([0-9.]+)-(sub|raw)', self.url)
        specific_chapter = chapter_match.group(1) if chapter_match else None

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            "Origin": "https://allmanga.to",
            "Referer": "https://allmanga.to/",
            "Content-Type": "application/json"
        }

        api_url = "https://api.allanime.day/api"

        # 1. Fetch Manga Metadata
        manga_query = '''
        {
          manga(_id:"%s") {
            name
            thumbnail
            availableChaptersDetail
          }
        }
        ''' % manga_id

        r = await session.post(api_url, json={"query": manga_query}, headers=headers)
        data = r.json()

        manga_data = data.get('data', {}).get('manga', {})
        if not manga_data:
            raise Exception("Failed to fetch Manga metadata. Invalid ID?")

        self.title = manga_data.get('name', 'AllManga')

        self.thumbnail = self._image_url(manga_data.get("thumbnail"))
        details = manga_data.get("availableChaptersDetail") or {}
        translation = chapter_match[2] if chapter_match else ("sub" if details.get("sub") else "raw")
        available_chapters = [specific_chapter] if specific_chapter else list(details.get(translation) or [])
        if not available_chapters:
            raise SourceUnavailable("AllManga did not list any chapters.")

        all_items = []

        # We will attempt the first chapter. If it throws NEED_CAPTCHA, we boot up Playwright
        try:
            if available_chapters:
                first_chap = available_chapters[-1] # Usually oldest chapter
                items = await self.extract_single(session, manga_id, first_chap, translation)
                all_items.extend(items)
                available_chapters.remove(first_chap)
        except Exception as e:
            if "NEED_CAPTCHA" in str(e) or "TOBEPARSED" in str(e):
                if not get_settings().get("use_playwright", True):
                    raise SourceUnavailable("AllManga requires a browser check.") from e
                print("Cloudflare Captcha detected! Booting visible Playwright browser for manual bypass...")

                async with async_playwright() as p:
                    # Headless=False so the user can click the Cloudflare checkbox
                    browser = await p.chromium.launch(headless=False)
                    context = await browser.new_context(
                        user_agent=headers["User-Agent"]
                    )
                    page = await context.new_page()

                    print("Navigating to allmanga.to... PLEASE SOLVE THE CAPTCHA IN THE POPUP BROWSER.")
                    await page.goto(f"https://allmanga.to/manga/{manga_id}", wait_until="domcontentloaded", timeout=60000)

                    # Wait for the user to solve captcha and Nuxt to load
                    try:
                        await page.wait_for_selector('div.spinner', state='hidden', timeout=45000)
                        await page.wait_for_timeout(3000)
                    except:
                        pass

                    # Extract cookies
                    cookies = await context.cookies()
                    await browser.close()

                    if not cookies:
                        raise Exception("Failed to extract cookies after Captcha bypass.")

                    print(f"Successfully extracted {len(cookies)} cookies! Resuming extraction...")

                    # Inject cookies into session
                    for cookie in cookies:
                        session.cookies.set(cookie['name'], cookie['value'], domain=cookie['domain'])

                # Retry first chapter
                first_chap = available_chapters[-1]
                items = await self.extract_single(session, manga_id, first_chap, translation)
                all_items.extend(items)
                available_chapters.remove(first_chap)
            else:
                raise e

        # Fetch the rest concurrently if we have more
        if available_chapters:
            import asyncio
            sem = asyncio.Semaphore(5)

            async def fetch_chapter(chap):
                async with sem:
                    return await self.extract_single(session, manga_id, chap, translation)

            results = await bounded_map(available_chapters, fetch_chapter, limit=5, runtime_limited=True)

            for res in results:
                all_items.extend(res)

        return all_items
