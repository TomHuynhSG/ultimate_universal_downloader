import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from playwright.async_api import TimeoutError as PlaywrightTimeout

from backend.core.downloader import _is_video, _item_filename
from backend.core.paths import MAX_MOVIE_FILENAME_LENGTH
from backend.plugins.base import SourceUnavailable
from backend.plugins.manager import PluginManager
from plugins.spankbang import SpankBangExtractor


PAGE = "https://spankbang.com/a5mlf/video/sample+title"
CDN = "https://vdownload-44.sb-cd.com/1/7"
HLS = "https://hls-uranus.sb-cd.com/video/master.m3u8"
CHECK = "<title>Just a moment...</title>"


def player(data):
    return f"""
        <h1 data-testid="video-title">Test: A &amp; B?</h1>
        <meta property="og:image" content="//tbi.sb-cd.com/cover.jpg">
        <video><source data-src="https://tbv.sb-cd.com/td.mp4"></video>
        <script>var stream_data = {data!r};</script>
    """


def session(html, status=200):
    return SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status_code=status, text=html)))


class SpankBangTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = {"request_timeout_seconds": 10, "use_playwright": False}
        self.enterContext(patch("plugins.spankbang.get_settings", return_value=self.settings))
        self.plugin = SpankBangExtractor(PAGE)

    async def test_routing_normalization_and_invalid_pages(self):
        manager = PluginManager()
        manager.load_plugins()
        for video_id in ("a5mlf", "a5hdx", "a5mju", "9rd86", "a5lcr"):
            url = f"https://spankbang.com/{video_id}/video/sample+title"
            self.assertEqual(type(manager.get_extractor(url)).__name__, "SpankBangExtractor")
        self.assertIsNone(manager.get_extractor(PAGE.replace("spankbang.com", "notspankbang.com")))
        for url in (
            PAGE.replace(".com", ".com.example.org"), PAGE.replace(".com", ".com:1234"),
            PAGE.replace("spankbang", "user@spankbang"), PAGE.replace("video", "profile"),
            PAGE + "/other", PAGE + "%2fother", PAGE.replace("sample+title", "%2e%2e"),
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                await SpankBangExtractor(url).extract(None)
        http = session(player({"480p": [f"{CDN}/movie.mp4"]}))
        await SpankBangExtractor("http://www.spankbang.com/a5mlf/video/sample+title/?ref=1#t").extract(http)
        http.get.assert_awaited_once_with(PAGE, timeout=10, allow_redirects=False)

    async def test_direct_mp4_and_same_height_hls_backup(self):
        direct = f"{CDN}/123-720p.mp4?example=a+b&n=2"
        html = player({
            "240p": [], "1080p": [f"{CDN}/123-1080p.mp4"], "720p": [direct],
            "m3u8": [HLS], "m3u8_720p": [HLS], "main": [direct],
        })
        with patch("backend.plugins.video.read_playlist") as read:
            item, = await self.plugin.extract(session(html))
            read.assert_not_awaited()
        self.assertEqual((item["type"], item["height"], item["url"]), ("video", 720, direct))
        self.assertTrue(self.plugin.flat_directory)
        self.assertTrue(_is_video(item))
        self.assertEqual(_item_filename(0, item), "Test A & B a5mlf - spankbang.mp4")
        self.assertEqual(self.plugin.thumbnail, "https://tbi.sb-cd.com/cover.jpg")
        self.assertEqual(item["referer"], PAGE)
        backup, = item["alternatives"]
        self.assertEqual((backup["type"], backup["height"], backup["url"]), ("hls", 720, HLS))
        self.assertEqual(backup["referer"], PAGE)

    async def test_quality_order_across_formats(self):
        for labels, height, kind in (
            (["1080p", "m3u8_720p"], 720, "hls"),
            (["4k", "1080p", "480p"], 1080, "video"),
            (["4k", "m3u8_1080p"], 1080, "hls"),
            (["4k", "480p"], 2160, "video"),
            (["240p", "480p"], 480, "video"),
        ):
            data = {key: [HLS if key.startswith("m3u8") else f"{CDN}/{key}.mp4"] for key in labels}
            with self.subTest(labels=labels):
                item, = await self.plugin.extract(session(player(data)))
                self.assertEqual((item["height"], item["type"]), (height, kind))
                self.assertNotIn("alternatives", item)

    async def test_master_playlist_can_supply_missing_720p(self):
        playlist = "#EXTM3U\n#EXT-X-STREAM-INF:RESOLUTION=1280x720\nvideo.m3u8\n"
        html = player({"m3u8": [HLS], "1080p": [f"{CDN}/movie.mp4"]})
        http = session(html)
        with patch("backend.plugins.video.read_playlist", return_value=playlist) as read:
            item, = await self.plugin.extract(http)
        read.assert_awaited_once_with(http, HLS, PAGE, 10)
        self.assertEqual((item["height"], item["type"], item["url"]), (720, "hls", HLS))

    async def test_main_player_and_long_title(self):
        html = f'<video id="main_video_player"><source src="{CDN}/123-480p.mp4"></video>'
        item, = await self.plugin.extract(session(html))
        self.assertEqual(item["filename"], "sample title a5mlf - spankbang.mp4")
        self.assertEqual(item["height"], 480)
        item, = await self.plugin.extract(session(f'<h1>{"long title " * 50}</h1>{html}'))
        self.assertLessEqual(len(item["filename"]), MAX_MOVIE_FILENAME_LENGTH)
        self.assertTrue(item["filename"].endswith(" a5mlf - spankbang.mp4"))

    async def test_master_timeout_keeps_available_mp4(self):
        html = player({"m3u8": [HLS], "1080p": [f"{CDN}/video.mp4"]})
        with patch("backend.plugins.video.read_playlist", side_effect=TimeoutError):
            item, = await self.plugin.extract(session(html))
        self.assertEqual((item["type"], item["height"]), ("video", 1080))

    async def test_rejects_removed_pages_previews_and_untrusted_sources(self):
        for url in (
            "file:///movie.mp4", "http://127.0.0.1/movie.mp4", "https://sb-cd.com.example.org/movie.mp4",
            "https://name@sb-cd.com/movie.mp4", "https://sb-cd.com:81/movie.mp4",
        ):
            with self.subTest(url=url), self.assertRaises(SourceUnavailable):
                await self.plugin.extract(session(player({"720p": [url]})))
        with self.assertRaises(SourceUnavailable):
            await self.plugin.extract(session(player({})))
        with self.assertRaises(SourceUnavailable):
            await self.plugin.extract(session('<div id="video_removed"></div>' + player({"720p": [f"{CDN}/a.mp4"]})))
        with self.assertRaises(SourceUnavailable):
            await self.plugin.extract(session("", 404))
        with self.assertRaisesRegex(RuntimeError, "HTTP 503"):
            await self.plugin.extract(session("", 503))

    async def test_browser_check_respects_setting(self):
        with patch("plugins.spankbang._browser_page", return_value=player({"720p": [f"{CDN}/a.mp4"]})) as browser:
            with self.assertRaisesRegex(SourceUnavailable, "Enable Playwright"):
                await self.plugin.extract(session(CHECK, 403))
            browser.assert_not_awaited()
            self.settings["use_playwright"] = True
            item, = await self.plugin.extract(session(CHECK, 403))
            self.assertEqual(item["height"], 720)
            browser.assert_awaited_once_with(PAGE, 10)

    async def test_browser_closes_on_timeout(self):
        self.settings["use_playwright"] = True
        with patch("plugins.spankbang.async_playwright") as playwright:
            browser = MagicMock()
            playwright.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
            browser.close = AsyncMock()
            page = MagicMock()
            browser.new_page = AsyncMock(return_value=page)
            page.goto = AsyncMock(side_effect=PlaywrightTimeout("timeout"))
            with self.assertRaisesRegex(SourceUnavailable, "in time"):
                await self.plugin.extract(session(CHECK, 403))
            browser.close.assert_awaited_once()
