import asyncio
import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from backend.plugins.base import SourceUnavailable
from backend.plugins.manager import PluginManager
from plugins.allmanga import AllMangaExtractor
from plugins.ehentai import EHentaiExtractor
from plugins.eightmuses import EightMusesExtractor
from plugins.hentairead import HentaiReadExtractor
from plugins.luscious import LusciousExtractor
from plugins.mangahere import MangaHereExtractor


def response(text="", status=200, **kwargs):
    return SimpleNamespace(text=text, status_code=status, **kwargs)


class GalleryTests(unittest.IsolatedAsyncioTestCase):
    async def test_allmanga_accepts_image_objects_and_raw_chapters(self):
        plugin = AllMangaExtractor("https://allmanga.to/manga/abc/chapter-1.5-raw")
        metadata = {"manga": {"name": "Series", "availableChaptersDetail": {"raw": ["1.5"]}}}
        chapter = {"chaptersForRead": {"edges": [{
            "pictureUrls": [{"num": 0, "url": "images121/abc/1.png"}, "/images121/abc/2.webp"],
            "pictureUrlsProcessed": 2,
        }]}}
        session = SimpleNamespace(post=AsyncMock(side_effect=[
            response(json=lambda: {"data": metadata}), response(json=lambda: {"data": chapter}),
        ]))
        items = await plugin.extract(session)
        self.assertIn("translationType:raw", session.post.await_args.kwargs["json"]["query"])
        self.assertEqual([item["url"] for item in items], [
            "https://aln.youtube-anime.com/images121/abc/1.png",
            "https://aln.youtube-anime.com/images121/abc/2.webp",
        ])
        self.assertEqual(items[0]["folder"], "Chapter 1.5")
        self.assertIsNone(plugin._image_url({"url": "https://127.0.0.1/a.jpg"}))

    async def test_mangahere_requests_vertical_reader_once(self):
        url = "https://www.mangahere.cc/manga/sample/c002/1.html"
        page = r"""
            <a class="reader-header-title-1">Series</a>
            <p class="reader-header-title-2">Chapter 2</p>
            <script>eval(function(p,a,c,k,e,d){}('newImgs=[\'//zjcdn.mangahere.org/1.jpg\',\'//zjcdn.mangahere.org/2.png\']',10,0,''.split('|')))</script>
        """
        session = SimpleNamespace(get=AsyncMock(return_value=response(page)))
        plugin = MangaHereExtractor(url.replace("www.mangahere.cc", "mangahere.co").replace("/1.html", "/4.html"))
        items = await plugin.extract(session)
        self.assertEqual(session.get.await_count, 1)
        self.assertEqual(session.get.await_args.args[0], url)
        self.assertEqual(session.get.await_args.kwargs["cookies"], {"readway": "2"})
        self.assertEqual(plugin.title, "Series")
        self.assertEqual(len(items), 2)
        self.assertEqual(items[1]["url"], "https://zjcdn.mangahere.org/2.png")
        self.assertEqual(items[1]["referer"], url)

    async def test_8muses_io_uses_gallery_count_and_full_pages(self):
        url = "https://8muses.io/g/123"
        gallery = {"@graph": [{"url": url, "name": "Album", "numberOfPages": 3}]}
        page = f'<script type="application/ld+json">{json.dumps(gallery)}</script>'
        session = SimpleNamespace(
            get=AsyncMock(return_value=response(page)),
            head=AsyncMock(return_value=response(status=302, headers={"location": "https://cdn.8muses.io/1.webp"})),
        )
        plugin = EightMusesExtractor(url)
        items = await plugin.extract(session)
        self.assertEqual(plugin.title, "Album (123)")
        self.assertEqual(len(items), 3)
        self.assertEqual(items[2]["url"], "https://8muses.io/api/legacy-media/123/3")
        self.assertEqual(items[2]["filename"], "0003.webp")
        session.head.return_value = response(status=302, headers={"location": "https://example.org/out.jpg"})
        with self.assertRaises(SourceUnavailable):
            await plugin.extract(session)

    async def test_8muses_album_pagination_names_and_shared_limit(self):
        url = "https://comics.8muses.com/porn/album/Series"
        pages = {
            url: {"album": {"displayName": "Series"}, "page": 1, "pages": 2, "albums": [
                {"displayName": "First", "permalink": "Series/1-one"}, {"isPrivate": True},
            ]},
            url + "/2": {"page": 2, "pages": 2, "albums": [
                {"displayName": "Second", "permalink": "Series/2-two"},
            ]},
            url + "/1-one": {"pictures": [{"name": "a", "publicUri": "first"}]},
            url + "/2-two": {"pictures": [{"name": "b", "publicUri": "second"}]},
        }
        active = peak = 0

        async def get(link, **kwargs):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
            payload = EightMusesExtractor.rot47(json.dumps(pages[link]))
            return response(f"<script>!{payload}</script>")

        with patch("plugins.eightmuses.get_settings", return_value={
            "request_timeout_seconds": 10, "max_extract_concurrency": 1,
        }):
            plugin = EightMusesExtractor(url)
            items = await plugin.extract(SimpleNamespace(get=get))
        self.assertEqual(peak, 1)
        self.assertEqual(plugin.title, "Series")
        self.assertEqual([item["folder"] for item in items], ["First", "Second"])
        self.assertEqual(plugin.extraction_errors, [])

    async def test_hentairead_moe_routes_and_deduplicates_reader_layouts(self):
        gallery = "https://hentairead.moe/hentai/sample-722829"
        reader = gallery + "/translated/p/1"
        manager = PluginManager()
        manager.load_plugins()
        self.assertEqual(type(manager.get_extractor(gallery)).__name__, "HentaiReadExtractor")
        self.assertIsNone(manager.get_extractor(gallery.replace(".moe", ".moe.example.org")))
        self.assertIsNotNone(manager.get_extractor(gallery.replace(".moe", ".com")))
        page = """
            <h1><a>Album</a></h1><div x-data="reader({total: 2})">
            <template><img alt="Page 2" src="https://readimg.site/galleries/55/2.webp">
            <img alt="Page 1" src="https://readimg.site/galleries/55/1.webp"></template>
            <img alt="Page 1" src="https://readimg.site/galleries/55/1.webp">
            <img alt="Page 3" src="https://untrusted.example/galleries/55/3.webp"></div>
        """
        session = SimpleNamespace(get=AsyncMock(side_effect=[
            response('<a href="/hentai/sample-722829/translated/p/1">Read</a>'), response(page),
        ]))
        plugin = HentaiReadExtractor(gallery)
        items = await plugin.extract(session)
        self.assertEqual(plugin.title, "Album (722829)")
        self.assertEqual(session.get.await_args.args[0], reader)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0], {"url": "https://readimg.site/galleries/55/1.webp", "referer": reader})
        session.get = AsyncMock(return_value=response(page.replace("total: 2", "total: 3")))
        with self.assertRaisesRegex(RuntimeError, "incomplete"):
            await HentaiReadExtractor(gallery + "/translated/p/2").extract(session)
        self.assertEqual(session.get.await_count, 1)

    async def test_ehentai_preserves_stem_and_reports_missing_page(self):
        url = "https://e-hentai.org/g/123/abc/"
        gallery = """
            <div id="gdt">
            <a href="https://e-hentai.org/s/a/123-1"><div title="Page 1: 01.jpg"></div></a>
            <a href="https://e-hentai.org/s/b/123-2"><div title="Page 2: 02.jpg"></div></a>
            </div>
        """
        session = SimpleNamespace(cookies=Mock(), get=AsyncMock(side_effect=[
            response(gallery), response('<img id="img" src="https://cdn.hath.network/1.webp?a=1">'),
            response(status=503),
        ]))
        plugin = EHentaiExtractor(url)
        item, = await plugin.extract(session)
        self.assertEqual(item["filename"], "01.webp")
        self.assertEqual(len(plugin.extraction_errors), 1)

    async def test_luscious_pagination_excludes_recommendations_and_keeps_largest_fallback(self):
        def page(n, ext):
            urls = [
                {"width": width, "url": f"https://cdn3.luscious.net/album/{n}.{width}x0.{ext}"}
                for width in (320, 1280)
            ]
            data = {"info": {"page": n, "total_pages": 2}, "items": [{"thumbnails": urls}]}
            cache = {"POST /api/v1/picture/list_in_album PictureListInsideAlbum": {"data": data}}
            payload = base64.b64encode(json.dumps(cache).encode()).decode()
            return response(
                '<img src="https://ah-img.luscious.net/other/cover.315x0.jpg">'
                f'<script>window.__ANANSI_CACHE__ = "{payload}";</script>'
            )

        async def head(url, **kwargs):
            return response(status=200 if url.endswith("/1.webp") else 404)

        url = "https://www.luscious.net/albums/example_123/"
        session = SimpleNamespace(get=AsyncMock(side_effect=[page(1, "jpg"), page(2, "avif")]), head=head)
        items = await LusciousExtractor(url + "?page=2").extract(session)
        self.assertEqual([c.args[0] for c in session.get.await_args_list], [url, url + "?page=2"])
        self.assertEqual([item["filename"] for item in items], ["001.webp", "002_thumb.avif"])
        self.assertTrue(items[-1]["url"].endswith("/2.1280x0.avif"))
