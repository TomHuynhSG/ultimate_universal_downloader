import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.core.downloader import _is_video, _item_filename
from backend.core.paths import MAX_MOVIE_FILENAME_LENGTH
from backend.plugins.base import SourceUnavailable
from backend.plugins.hls import MAX_PLAYLIST_BYTES
from backend.plugins.manager import PluginManager
from plugins.ashemaletube import AShemaleTubeExtractor


PAGE = "https://www.ashemaletube.com/videos/1276482/example-6/"
MASTER = "https://cdn.ashemaletube.com/media=hls4A/multi=1280x720:example/_TPL_.mp4"


def player(sources):
    data = json.dumps(sources).replace("/", r"\/")
    return f"""
        <meta property="og:title" content="Example: A &amp; B?">
        <meta property="og:image" content="//cdn77-t.ashemaletube.com/poster.jpg">
        <script>
            var playerConfig = {{
                sources: {data},
                aspectRatio: isEmbedMode ? ratio() : '852/480',
                defaultPreferences: {{quality: '720p'}},
            }};
        </script>
        <video src="https://cc.ashemaletube.com/pv/preview.mp4"></video>
    """


def master(*heights):
    return "#EXTM3U\n" + "".join(
        f'#EXT-X-STREAM-INF:RESOLUTION=1280x{h},CODECS="mp4a.40.2,avc1.4d4015"\n'
        f"//ip123.ahcdn.com/{h}.mp4/index.m3u8\n" for h in heights
    )


class AShemaleTubeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("backend.plugins.player_config.get_settings", return_value={
            "request_timeout_seconds": 9, "use_playwright": False,
        }))
        self.plugin = AShemaleTubeExtractor(PAGE)

    def session(self, html, playlist="", status=200):
        async def chunks():
            yield playlist[:12].encode()
            yield playlist[12:].encode()

        @asynccontextmanager
        async def stream(method, url, **kwargs):
            self.assertEqual((method, url), ("GET", MASTER))
            self.assertEqual(kwargs["headers"], {"Referer": PAGE})
            self.assertEqual(kwargs["timeout"], 9)
            self.assertFalse(kwargs["allow_redirects"])
            yield SimpleNamespace(status_code=200, aiter_content=chunks)

        get = AsyncMock(return_value=SimpleNamespace(status_code=status, text=html))
        return SimpleNamespace(get=get, stream=stream)

    async def test_routing_and_canonical_page(self):
        manager = PluginManager()
        manager.load_plugins()
        url = "http://ashemaletube.com/videos/1276482/example-6?ref=test#start"
        plugin = manager.get_extractor(url)
        self.assertEqual(type(plugin).__name__, "AShemaleTubeExtractor")
        for bad in (PAGE.replace("www.", "not"), PAGE.replace(".com", ".com.invalid"),
                    PAGE.replace("/videos/", "/models/")):
            self.assertIsNone(manager.get_extractor(bad))
        for bad in (PAGE.replace("1276482", ".."), PAGE + "other/", PAGE.replace("www.", "user@"),
                    PAGE.replace(".com", ".com:1234"), PAGE.replace("example-6", "%2e%2e")):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                await AShemaleTubeExtractor(bad).extract(None)
        session = self.session(player({"hlsAuto": MASTER}), master(720))
        await AShemaleTubeExtractor(url).extract(session)
        session.get.assert_awaited_once_with(PAGE, timeout=9, allow_redirects=False)

    async def test_encoded_and_literal_chinese_titles_use_the_same_page(self):
        encoded = (
            "https://www.ashemaletube.com/videos/1113886/"
            "yuzichucunqi-%E9%B1%BC%E7%B1%BD%E5%82%A8%E5%AD%98%E5%99%A8-compilation-2/"
        )
        slug = "yuzichucunqi-鱼籽储存器-compilation-2"
        for url in (encoded, f"https://www.ashemaletube.com/videos/1113886/{slug}/?ref=test"):
            with self.subTest(url=url):
                plugin = AShemaleTubeExtractor(url)
                html = player({"mp4": [{"quality": "720p", "src": "https://cdn.ashemaletube.com/movie.mp4"}]})
                session = self.session(html.replace("Example: A &amp; B?", ""))
                item, = await plugin.extract(session)
                session.get.assert_awaited_once_with(encoded, timeout=9, allow_redirects=False)
                self.assertEqual(item["referer"], encoded)
                self.assertEqual(item["filename"], f"{slug} 1113886 - ashemaletube.mp4")

    async def test_encoded_separators_and_invalid_utf8_are_rejected_before_fetch(self):
        for slug in ("a%2Fb", "a%5Cb", "%252f", "%00", "%FF", "%E9%B1", "bad%zz"):
            with self.subTest(slug=slug), self.assertRaises(ValueError):
                await AShemaleTubeExtractor(PAGE.replace("example-6", slug)).extract(None)

    async def test_master_selection_and_flat_video_output(self):
        for heights, expected in (
            ([480, 240, 720, 1080, 2160], 720),
            ([2160, 1080, 480], 1080),
            ([480, 240], 480),
            ([2160, 480], 2160),
        ):
            with self.subTest(heights=heights):
                session = self.session(player({"hlsAuto": MASTER}), master(*heights))
                item, = await self.plugin.extract(session)
                self.assertEqual(item["height"], expected)
                self.assertEqual(item["type"], "hls")
                self.assertEqual(item["url"], MASTER)
                self.assertEqual(item["referer"], PAGE)
                self.assertTrue(_is_video(item))
                self.assertTrue(self.plugin.flat_directory)
                self.assertEqual(_item_filename(0, item), "Example A & B 1276482 - ashemaletube.mp4")
                self.assertEqual(self.plugin.thumbnail, "https://cdn77-t.ashemaletube.com/poster.jpg")

    async def test_long_title_keeps_trailing_video_id(self):
        html = player({"hlsAuto": MASTER}).replace("Example", "Example" * 60)
        item, = await self.plugin.extract(self.session(html, master(720)))
        filename = _item_filename(0, item)
        self.assertTrue(filename.startswith("Example"))
        self.assertTrue(filename.endswith(" 1276482 - ashemaletube.mp4"))
        self.assertLessEqual(len(filename), MAX_MOVIE_FILENAME_LENGTH)

    async def test_resolution_first_then_direct_mp4(self):
        direct = "https://cdn.ashemaletube.com/video.mp4"
        for quality, kind in (("480p", "hls"), ("720p", "video"), ("1080p", "hls")):
            with self.subTest(quality=quality):
                html = player({"mp4": [{"quality": quality, "src": direct}], "hlsAuto": MASTER})
                item, = await self.plugin.extract(self.session(html, master(720, 480)))
                self.assertEqual(item["type"], kind)
                self.assertEqual(item["url"], direct if kind == "video" else MASTER)

    async def test_single_media_playlist_has_no_height_filter(self):
        html = player({"hlsAuto": MASTER})
        item, = await self.plugin.extract(self.session(html, "#EXTM3U\n#EXTINF:4,\nsegment.ts\n"))
        self.assertEqual(item["type"], "hls")
        self.assertIsNone(item.get("height"))

    async def test_unsafe_or_missing_sources_do_not_select_previews(self):
        for url in ("file:///movie", "https://127.0.0.1/movie", "https://cdn.ashemaletube.com.example.org/",
                    "https://user@cdn.ashemaletube.com/movie", "https://cdn.ashemaletube.com:81/movie"):
            with self.subTest(url=url), self.assertRaises(SourceUnavailable):
                await self.plugin.extract(self.session(player({"hlsAuto": url})))
        for playlist in ("<html>720p</html>", master(720).replace("ip123.ahcdn.com", "127.0.0.1"),
                         master(720) + "#" * MAX_PLAYLIST_BYTES):
            with self.assertRaises(SourceUnavailable):
                await self.plugin.extract(self.session(player({"hlsAuto": MASTER}), playlist))
        with self.assertRaises(SourceUnavailable):
            await self.plugin.extract(self.session(player({})))
        with self.assertRaises(SourceUnavailable):
            await self.plugin.extract(self.session("", status=410))
        with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
            await self.plugin.extract(self.session("", status=503))
