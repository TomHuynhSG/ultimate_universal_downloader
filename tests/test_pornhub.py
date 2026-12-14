import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

from backend.core.downloader import _is_video, _item_filename
from backend.core.paths import MAX_MOVIE_FILENAME_LENGTH
from backend.plugins.base import SourceUnavailable
from backend.plugins.manager import PluginManager
from plugins.pornhub import PornHubExtractor


KEY = "ph5f5000b2dcf15"
PAGE = f"https://www.pornhub.com/view_video.php?viewkey={KEY}"
ENDPOINT = "https://www.pornhub.com/video/get_media?id=123"
REMOTE = {"format": "mp4", "remote": True, "height": 1080, "quality": [], "videoUrl": ENDPOINT}


def source(quality, kind="mp4"):
    path = "master.m3u8" if kind == "hls" else "video.mp4"
    return {
        "format": kind, "quality": str(quality),
        "videoUrl": f"https://ev.phncdn.com/{quality}/{path}?n=1&example=a+b",
    }


def page(definitions, **values):
    data = {"mediaDefinitions": definitions, "video_unavailable": "false", **values}
    player = json.dumps(data).replace("/", r"\/")
    html = f"""
        <meta property="og:image" content="//ei.phncdn.com/poster.jpg">
        <h1 class="title"><span class="inlineFree">Title: A &amp; B?</span></h1>
        <script>var flashvars_123 = {player}; initPlayer();</script>
    """
    return SimpleNamespace(status_code=200, text=html)


def session(*responses):
    return SimpleNamespace(get=AsyncMock(side_effect=responses))


class PornHubTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("plugins.pornhub.get_settings", return_value={"request_timeout_seconds": 8}))
        self.plugin = PornHubExtractor(PAGE)

    async def test_routing_and_viewkey_validation(self):
        manager = PluginManager()
        manager.load_plugins()
        for key in (KEY, "6b0ce6c889570", "6b038b47daa78", "6b022bae955a3", "68cae79b5212d", "6afc146aabdb3"):
            self.assertEqual(type(manager.get_extractor(PAGE.replace(KEY, key))).__name__, "PornHubExtractor")
        self.assertIsNone(manager.get_extractor(PAGE.replace("www.", "not")))
        self.assertIsNone(manager.get_extractor("https://www.pornhub.com/"))
        for bad in (
            PAGE + "&viewkey=another", PAGE.replace(KEY, ""), PAGE.replace(KEY, "..%2fmovie"),
            PAGE.replace(".com", ".com.example.org"), PAGE.replace("www.", "user@www."),
            PAGE.replace(".com", ".com:7000"), PAGE.replace(".php", ".php/extra"),
        ):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                await PornHubExtractor(bad).extract(None)
        http = session(page([source(720)]))
        await PornHubExtractor(PAGE.replace("https://www.", "http://") + "&ref=foo#t").extract(http)
        http.get.assert_awaited_once_with(PAGE, timeout=8, allow_redirects=False)

    async def test_remote_list_and_same_resolution_backup(self):
        hls = source(720, "hls")
        direct = source(720)
        metadata = SimpleNamespace(status_code=200, json=lambda: [source(1080), direct, direct, REMOTE])
        http = session(page([source(1080, "hls"), hls, REMOTE]), metadata)
        item, = await self.plugin.extract(http)
        self.assertEqual(http.get.await_args_list, [
            call(PAGE, timeout=8, allow_redirects=False),
            call(ENDPOINT, headers={"Referer": PAGE}, timeout=8, allow_redirects=False),
        ])
        self.assertEqual((item["type"], item["url"], item["height"]), ("video", direct["videoUrl"], 720))
        self.assertEqual(item["referer"], PAGE)
        self.assertEqual(_item_filename(0, item), f"Title A & B {KEY} - pornhub.mp4")
        self.assertTrue(_is_video(item))
        self.assertTrue(self.plugin.flat_directory)
        self.assertEqual(self.plugin.thumbnail, "https://ei.phncdn.com/poster.jpg")
        backup, = item["alternatives"]
        self.assertEqual((backup["type"], backup["height"], backup["url"]), ("hls", 720, hls["videoUrl"]))
        self.assertEqual(backup["referer"], PAGE)

    async def test_resolution_precedes_format(self):
        for definitions, height, kind in (
            ([source(1080), source(720, "hls")], 720, "hls"),
            ([source(2160), source(1080, "hls")], 1080, "hls"),
            ([source(480), source(240)], 480, "video"),
            ([source(2160), source(480)], 2160, "video"),
        ):
            with self.subTest(height=height):
                item, = await self.plugin.extract(session(page(definitions)))
                self.assertEqual((item["height"], item["type"]), (height, kind))
                self.assertNotIn("alternatives", item)

    async def test_failed_mp4_lookup_keeps_hls(self):
        for failure in (
            TimeoutError(), SimpleNamespace(status_code=403),
            SimpleNamespace(status_code=200, json=Mock(side_effect=ValueError)),
        ):
            http = session(page([REMOTE, source(480, "hls")]), failure)
            item, = await self.plugin.extract(http)
            self.assertEqual((item["type"], item["height"]), ("hls", 480))

    async def test_unlabelled_master_and_long_title(self):
        master = {**source("auto", "hls"), "quality": [480, 720], "height": 1080}
        response = page([master])
        response.text = response.text.replace("Title:", "Very long title " * 40)
        playlist = "#EXTM3U\n#EXT-X-STREAM-INF:RESOLUTION=1280x720\n720.m3u8"
        with patch("backend.plugins.video.read_playlist", return_value=playlist):
            item, = await self.plugin.extract(session(response))
        self.assertEqual(item["height"], 720)
        filename = _item_filename(0, item)
        self.assertLessEqual(len(filename), MAX_MOVIE_FILENAME_LENGTH)
        self.assertTrue(filename.endswith(f" {KEY} - pornhub.mp4"))

    async def test_unavailable_or_untrusted_sources_never_follow_related_video(self):
        bad = [
            {**REMOTE, "videoUrl": "https://www.pornhub.com.example.org/video/get_media"},
            {**REMOTE, "videoUrl": "https://ev.phncdn.com/video/get_media"},
            {**source(720), "videoUrl": "https://phncdn.com.example.org/a.mp4"},
            {**source(720), "videoUrl": "http://127.0.0.1/a.mp4"},
        ]
        for response in (
            page(bad, nextVideo={"mediaDefinitions": [source(720)]}),
            page([REMOTE], video_unavailable_country="true"),
            page([REMOTE], video_unavailable=True),
            SimpleNamespace(status_code=404),
        ):
            http = session(response)
            with self.assertRaises(SourceUnavailable):
                await self.plugin.extract(http)
            http.get.assert_awaited_once()
