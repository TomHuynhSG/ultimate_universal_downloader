import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.core.downloader import _is_video, _item_filename
from backend.plugins.base import SourceUnavailable
from backend.plugins.manager import PluginManager
from plugins.boyfriend import BoyfriendTVExtractor


PAGE = "https://www.boyfriend.tv/videos/1778123/poker-night/"
MASTER = "https://cdn.boyfriend.tv/media=hls4A/_TPL_.mp4"


def session(sources):
    data = json.dumps(sources).replace("/", r"\/")
    html = f"""
        <meta property="og:title" content="Poker Night">
        <meta property="og:image" content="https://cdn77-t.boyfriendtv.com/cover.jpg">
        <script>var playerConfig = {{sources: {data}, defaultPreferences: {{quality: '720p'}}}};</script>
        <video src="https://cc.boyfriend.tv/pv/preview.mp4"></video>
    """
    return SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status_code=200, text=html)))


class BoyfriendTVTests(unittest.IsolatedAsyncioTestCase):
    async def test_video_routing_and_canonical_link(self):
        manager = PluginManager()
        manager.load_plugins()
        for path in ("1778123/poker-night", "1778104/daily-alternative-stuff-dr-mtr-nny", "1777832/hunter-s-gangbang"):
            plugin = manager.get_extractor(f"https://www.boyfriend.tv/videos/{path}/")
            self.assertEqual(type(plugin).__name__, "BoyfriendTVExtractor")
        for url in (PAGE.replace("www.", "not"), PAGE.replace(".tv", ".tv.invalid"), PAGE.replace("videos", "users")):
            self.assertIsNone(manager.get_extractor(url))
        for url in (PAGE.replace("1778123", ".."), PAGE.replace("www.", "user@"), PAGE + "more/"):
            with self.assertRaises(ValueError):
                await BoyfriendTVExtractor(url).extract(None)
        http = session({"mp4": [{"quality": "720p", "src": "https://cdn.boyfriend.tv/movie.mp4"}]})
        plugin = BoyfriendTVExtractor("http://boyfriend.tv/videos/1778123/poker-night?ref=example")
        item, = await plugin.extract(http)
        self.assertEqual(http.get.await_args.args[0], PAGE)
        self.assertFalse(http.get.await_args.kwargs["allow_redirects"])
        self.assertEqual(item["type"], "video")
        self.assertEqual(item["referer"], PAGE)

    async def test_mp4_named_hls_master_selects_quality_and_video_directory(self):
        for heights, selected in (([480, 240], 480), ([480, 720, 1080, 2160], 720), ([2160, 1080], 1080)):
            playlist = "#EXTM3U\n" + "".join(
                f"#EXT-X-STREAM-INF:RESOLUTION=1280x{h}\n//ip123.ahcdn.com/{h}/index.m3u8\n" for h in heights
            )
            plugin = BoyfriendTVExtractor(PAGE)
            with self.subTest(heights=heights), patch("backend.plugins.video.read_playlist", return_value=playlist):
                item, = await plugin.extract(session({"hlsAuto": MASTER}))
                self.assertEqual((item["type"], item["height"], item["url"]), ("hls", selected, MASTER))
                self.assertEqual(_item_filename(0, item), "Poker Night 1778123 - boyfriend.mp4")
                self.assertEqual(plugin.thumbnail, "https://cdn77-t.boyfriendtv.com/cover.jpg")
                self.assertTrue(_is_video(item))
                self.assertTrue(plugin.flat_directory)

    async def test_ignores_previews_and_other_sites_player_urls(self):
        for sources in ({}, {"hlsAuto": "https://cdn.ashemaletube.com/video.mp4"},
                        {"hlsAuto": "https://cdn.boyfriend.tv.example.org/movie.mp4"}):
            with self.assertRaises(SourceUnavailable):
                await BoyfriendTVExtractor(PAGE).extract(session(sources))
