import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from backend.core.downloader import DownloadManager, MirrorWatch, SlowMirror
from backend.core.limits import ResizableLimiter
from plugins.sextb import SAMPLE_BYTES, _rank_sources, _sample_rate


class SourceRankingTests(unittest.IsolatedAsyncioTestCase):
    async def test_preference_breaks_close_ties_and_unknown_rates_come_last(self):
        for rates, order in [
            ([80, 100, 20, None], "SW FL ST DD"),
            ([15, 100, None, 70], "FL DD SW ST"),
            ([None, None, None, None], "SW FL ST DD"),
            ([None, 80, 100, 105], "ST DD FL SW"),
        ]:
            with self.subTest(rates=rates), patch("plugins.sextb._sample_rate", side_effect=rates):
                items = [{"source": label, "_variant_url": "test"} for label in "SW FL ST DD".split()]
                ranked = await _rank_sources(None, items, 10)
                self.assertEqual([item["source"] for item in ranked], order.split())
                self.assertTrue(all("_variant_url" not in item for item in ranked))

    async def test_only_one_source_skips_speed_test(self):
        with patch("plugins.sextb._sample_rate") as sample:
            items = await _rank_sources(None, [{"source": "F4", "_variant_url": "test"}], 10)
            self.assertEqual(items, [{"source": "F4"}])
            sample.assert_not_awaited()

    async def test_hls_sample_resolves_relative_segment_and_stops_if_range_ignored(self):
        item = {
            "type": "hls", "_variant_url": "https://example.org/720/index.m3u8",
            "referer": "https://example.org/player",
        }

        async def chunks():
            yield b"x" * SAMPLE_BYTES
            self.fail("read past sample limit")

        requests = []
        quit_now = asyncio.Event()

        @asynccontextmanager
        async def stream(method, url, **kwargs):
            requests.append((url, kwargs))
            yield SimpleNamespace(status_code=200, headers={}, aiter_content=chunks, quit_now=quit_now)

        playlist = '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n#EXTINF:6,\n../first.ts\nsecond.ts\nthird.ts\nlast.ts'
        with (
            patch("plugins.sextb._public_media", return_value=True),
            patch("plugins.sextb._playlist", return_value=playlist),
        ):
            speed = await _sample_rate(SimpleNamespace(stream=stream), item, 5)
        self.assertGreater(speed, 0)
        self.assertTrue(quit_now.is_set())
        self.assertEqual([url for url, _ in requests], [
            "https://example.org/first.ts", "https://example.org/720/third.ts",
        ])
        for _, options in requests:
            self.assertEqual(options["headers"]["Range"], f"bytes=0-{SAMPLE_BYTES - 1}")
            self.assertFalse(options["allow_redirects"])

    async def test_private_segment_and_html_are_never_ranked_as_fast(self):
        item = {
            "type": "hls", "_variant_url": "https://example.org/720/index.m3u8",
            "referer": "https://example.org/player",
        }
        session = Mock()
        with (
            patch("plugins.sextb._public_media", side_effect=[True, False]) as public,
            patch("plugins.sextb._playlist", return_value="#EXTM3U\nhttp://127.0.0.1/first.ts"),
        ):
            self.assertIsNone(await _sample_rate(session, item, 5))
            self.assertEqual(public.await_args.args, ("http://127.0.0.1/first.ts",))
            session.stream.assert_not_called()

        @asynccontextmanager
        async def stream(*args, **kwargs):
            yield SimpleNamespace(status_code=200, headers={"content-type": "text/html"})

        with patch("plugins.sextb._public_media", return_value=True):
            direct = {"url": "https://example.org/movie.mp4", "referer": item["referer"]}
            self.assertIsNone(await _sample_rate(SimpleNamespace(stream=stream), direct, 5))


class MirrorRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.manager = DownloadManager()
        self.manager.global_item_semaphore = ResizableLimiter(1)
        self.manager.task_events["test"] = asyncio.Event()
        self.manager.task_events["test"].set()
        self.logger = Mock()
        self.item = {
            "url": "https://example.org/sw.m3u8", "type": "hls", "height": 720, "source": "SW",
            "filename": "movie.mp4", "alternatives": [
                {"url": "https://example.org/fl.m3u8", "type": "hls", "height": 720, "source": "FL"},
            ],
        }

    async def download(self, session=None, progress=None):
        return await self.manager._download_item(
            session, "test", "https://example.org/", self.folder, 0, self.item, self.logger, progress
        )

    def test_slow_watch_requires_sustained_low_rate_and_spares_nearly_finished_files(self):
        watch = MirrorWatch()
        watch.check(0, 0, 0)
        watch.check(1024, 0.01, 29)
        watch.check(3_000_000, 0.02, 30)
        with self.assertRaises(SlowMirror):
            watch.check(3_010_000, 0.03, 60)
        watch = MirrorWatch()
        watch.check(0, 0.89, 0)
        watch.check(1024, 0.91, 30)

    async def test_hls_switch_discards_fragments_and_resets_progress(self):
        paths = []
        progress = Mock()
        clock = Mock()
        clock.monotonic.return_value = 1

        def download(urls):
            options = ytdlp.call_args.args[0]
            path = Path(options["outtmpl"])
            paths.append(path)
            if len(paths) == 1:
                path.with_suffix(".part").write_bytes(b"abandoned")
                hook = options["progress_hooks"][0]
                hook({"status": "downloading", "downloaded_bytes": 100})
                clock.monotonic.return_value = 32
                hook({"status": "downloading", "downloaded_bytes": 100})
                return 1
            path.write_bytes(b"backup")
            return 0

        with (
            patch("backend.core.media.yt_dlp.YoutubeDL") as ytdlp,
            patch("backend.core.downloader.time", clock),
        ):
            # Each mirror uses a separate downloader with its own request guard.
            def make_downloader(options):
                instance = MagicMock()
                instance.__enter__.return_value.download.side_effect = download
                return instance

            ytdlp.side_effect = make_downloader
            self.assertEqual(await self.download(progress=progress), ("success", 6))
        self.assertEqual(len(paths), 2)
        self.assertNotEqual(paths[0].parent, paths[1].parent)
        progress.assert_any_call(0, None)
        self.assertIn("too slow", str(self.logger.log.call_args_list))
        self.assertEqual(list(self.folder.iterdir()), [self.folder / "movie.mp4"])
        self.assertEqual((self.folder / "movie.mp4").read_bytes(), b"backup")

    async def test_direct_stall_restarts_without_range_or_leftover_bytes(self):
        sources = [self.item, *self.item["alternatives"]]
        for source in sources:
            source.pop("type")
            source["url"] = source["url"].replace(".m3u8", ".mp4")
        requests = []

        async def chunks():
            if len(requests) == 1:
                yield b"incomplete"
                await asyncio.sleep(5)
            yield b"second"

        @asynccontextmanager
        async def stream(method, url, **kwargs):
            requests.append((url, kwargs["headers"]))
            yield SimpleNamespace(status_code=200, headers={}, aiter_content=chunks)

        self.manager.stall_timeout = 0.05
        result = await self.download(SimpleNamespace(stream=stream))
        self.assertEqual(result, ("success", 6))
        self.assertEqual([url for url, _ in requests], [s["url"] for s in sources])
        self.assertNotIn("Range", requests[1][1])
        self.assertEqual((self.folder / "movie.mp4").read_bytes(), b"second")

    async def test_cancelled_task_never_starts_backup(self):
        with patch.object(self.manager, "_download_single", return_value=("cancelled", 0)) as single:
            self.assertEqual(await self.download(), ("cancelled", 0))
            single.assert_awaited_once()
