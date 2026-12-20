import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from backend.core.downloader import DownloadManager, MirrorWatch, SlowMirror
from backend.core.limits import ResizableLimiter
from backend.plugins.base import SourceUnavailable
from plugins.sextb import SAMPLE_BYTES, SPOT_CHECKS, _has_gaps, _rank_sources, _sample_rate


WEBP = b"RIFF" + (64).to_bytes(4, "little") + b"WEBPVP8X" + bytes(56)
PACKETS = (b"\x47" + bytes(187)) * 8


class SourceRankingTests(unittest.IsolatedAsyncioTestCase):
    async def test_verified_f4_beats_faster_mirrors_even_after_retry_rotation(self):
        for rate, expected in [(10, "F4 FL SW"), (None, "FL SW F4")]:
            with self.subTest(rate=rate), patch("plugins.sextb._sample_rate", side_effect=[50, 100, rate]):
                items = [{"source": label, "height": 720} for label in ("SW", "FL", "F4")]
                ranked = await _rank_sources(None, items, 10)
                self.assertEqual([item["source"] for item in ranked], expected.split())

    async def test_preference_breaks_close_ties_and_unknown_rates_come_last(self):
        for rates, order in [
            ([80, 100, 20, None], "SW FL ST DD"),
            ([15, 100, None, 70], "FL DD SW ST"),
            ([None, None, None, None], "SW FL ST DD"),
            ([None, 80, 100, 105], "ST DD FL SW"),
        ]:
            with self.subTest(rates=rates), patch("plugins.sextb._sample_rate", side_effect=rates):
                items = [{"source": label, "height": 720, "_variant_url": "test"} for label in "SW FL ST DD".split()]
                ranked = await _rank_sources(None, items, 10)
                self.assertEqual([item["source"] for item in ranked], order.split())
                self.assertTrue(all("_variant_url" not in item for item in ranked))

    async def test_only_one_direct_source_skips_speed_test(self):
        with patch("plugins.sextb._sample_rate") as sample:
            items = await _rank_sources(None, [{"source": "F4", "height": 720}], 10)
            self.assertEqual(items, [{"source": "F4", "height": 720}])
            sample.assert_not_awaited()

    async def test_hls_rejects_png_placeholders_but_keeps_image_labeled_transport_streams(self):
        player = {"Origin": "https://player.example", "User-Agent": "Media client"}
        item = {
            "source": "SW", "type": "hls", "height": 720, "player_headers": player,
            "_variant_url": "https://cdn.example/sw/index.txt", "referer": "https://player.example/",
        }
        backup = {**item, "source": "F4", "height": 1080, "_variant_url": "https://cdn.example/f4/index.txt"}
        wrapped = {**item, "source": "FL", "_variant_url": "https://cdn.example/fl/index.txt"}
        requests = []

        @asynccontextmanager
        async def stream(method, url, **kwargs):
            requests.append((url, kwargs["headers"]))

            async def chunks():
                if url.endswith("index.txt"):
                    yield b"#EXTM3U\n#EXTINF:5,\nfirst.png\n#EXTINF:5,\nmiddle.png\n#EXT-X-ENDLIST"
                else:
                    if url.endswith("sw/middle.png") or "/fl/" in url:
                        yield b"\x89PN"
                        yield b"G\r\n\x1a\n" + bytes(54) + b"IEND\xae\x42\x60\x82"
                        if "/sw/" in url:
                            return
                        yield (b"\x47" + bytes(187)) * 500
                    yield (b"\x47" + bytes(187)) * 8

            yield SimpleNamespace(status_code=200, headers={"content-type": "image/png"}, aiter_content=chunks)

        session = SimpleNamespace(stream=stream)
        with patch("plugins.sextb._public_media", return_value=True):
            with self.assertRaisesRegex(SourceUnavailable, "placeholder"):
                await _rank_sources(session, [dict(item)], 5)
            ranked = await _rank_sources(session, [item, dict(backup)], 5)
            same_height = await _rank_sources(session, [wrapped, {**backup, "height": 720}], 5)
        self.assertEqual([c["source"] for c in ranked], ["F4"])
        self.assertEqual([c["source"] for c in same_height], ["F4", "FL"])
        self.assertTrue(same_height[1]["fallback_only"])
        self.assertGreater(ranked[0]["sample_bps"], 0)
        for url, headers in requests:
            expected = {**player, "Referer": item["referer"]}
            if url.endswith(".png"):
                expected["Range"] = f"bytes=0-{SAMPLE_BYTES - 1}"
            self.assertEqual(headers, expected)

    async def test_webp_wrapped_segments_are_sampled_and_bare_ones_rejected(self):
        item = {
            "source": "SW", "type": "hls", "height": 720, "referer": "https://player.example/",
            "_variant_url": "https://cdn.example/index.txt",
        }
        for body, accepted in ((WEBP + PACKETS, True), (WEBP, False)):
            @asynccontextmanager
            async def stream(method, url, **kwargs):
                async def chunks():
                    yield body
                yield SimpleNamespace(status_code=200, headers={"content-type": "image/webp"}, aiter_content=chunks)

            with (
                self.subTest(accepted=accepted),
                patch("plugins.sextb._public_media", return_value=True),
                patch("plugins.sextb._playlist", return_value="#EXTM3U\nfirst.webp\nmiddle.webp"),
            ):
                if accepted:
                    ranked, = await _rank_sources(SimpleNamespace(stream=stream), [dict(item)], 5)
                    self.assertGreater(ranked["sample_bps"], 0)
                else:
                    with self.assertRaises(SourceUnavailable):
                        await _rank_sources(SimpleNamespace(stream=stream), [dict(item)], 5)

    async def test_spot_check_finds_gaps_missed_by_the_opening_and_middle_samples(self):
        item = {"type": "hls", "referer": "https://player.example/", "_variant_url": "https://cdn.example/index.txt"}
        names = [f"{n}.png" for n in range(900)]
        requests = []
        gaps = set()
        status = 206

        @asynccontextmanager
        async def stream(method, url, **kwargs):
            name = url.rsplit("/", 1)[-1]
            requests.append(name)

            async def chunks():
                yield WEBP if name in gaps else WEBP + PACKETS * 4
            yield SimpleNamespace(status_code=status, headers={"content-type": "image/png"}, aiter_content=chunks)

        session = SimpleNamespace(stream=stream)
        with (
            patch("plugins.sextb._public_media", return_value=True),
            patch("plugins.sextb._playlist", return_value="#EXTM3U\n" + "\n".join(names)),
        ):
            self.assertFalse(await _has_gaps(session, item, 5))
            self.assertEqual(len(set(requests)), SPOT_CHECKS)
            self.assertGreater(max(int(name.split(".")[0]) for name in requests), 800)
            # Both segments used for the speed sample are intact.
            gaps.update(name for n, name in enumerate(names) if n not in (0, 450) and n % 9 < 5)
            self.assertIsNotNone(await _sample_rate(session, dict(item), 5))
            self.assertTrue(await _has_gaps(session, item, 5))
            # An HTTP failure is not evidence that the video is missing.
            status = 503
            self.assertFalse(await _has_gaps(session, item, 5))
        self.assertFalse(await _has_gaps(None, {"url": "https://example.org/movie.mp4"}, 5))

    async def test_hls_sample_resolves_relative_segment_and_stops_if_range_ignored(self):
        item = {
            "type": "hls", "_variant_url": "https://example.org/720/index.m3u8",
            "referer": "https://example.org/player",
        }

        async def chunks():
            yield (b"\x47" + bytes(187)) * (SAMPLE_BYTES // 188 + 1)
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

    async def test_fast_non_media_in_middle_cannot_outrank_recognizable_video(self):
        master = {
            "source": "F4", "height": 720, "type": "hls", "referer": "https://player.example/",
            "_variant_url": "https://cdn.example/720/index.txt",
        }
        playlist = "#EXTM3U\nfirst.png\nmiddle.png"

        @asynccontextmanager
        async def stream(method, url, **kwargs):
            async def chunks():
                if url.endswith("/720/middle.png"):
                    yield b"x" * SAMPLE_BYTES
                else:
                    yield b"\x00\x00\x00\x18stypmsdh" + bytes(12)
            yield SimpleNamespace(status_code=200, headers={"content-type": "video/mp4"}, aiter_content=chunks)

        with (
            patch("plugins.sextb._public_media", return_value=True),
            patch("plugins.sextb._playlist", return_value=playlist),
        ):
            for height in (720, 480):
                other = {**master, "source": "SW", "height": height, "_variant_url": "https://cdn.example/sw/index.txt"}
                items = await _rank_sources(SimpleNamespace(stream=stream), [dict(master), other], 5)
                self.assertEqual(items[0]["source"], "SW")
                if height == 720:
                    self.assertIsNone(items[1]["sample_bps"])
                    self.assertTrue(items[1]["fallback_only"])
                else:
                    self.assertEqual(len(items), 1)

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

    async def test_unverified_backup_only_used_after_failure(self):
        self.item["alternatives"][0]["fallback_only"] = True
        with patch.object(self.manager, "_download_hls_item", side_effect=[("failed", 0), ("success", 5)]) as hls:
            self.assertEqual(await self.download(), ("success", 5))
        self.assertFalse(hls.await_args_list[0].args[7])
        self.assertEqual(hls.await_args_list[1].args[1], self.item["alternatives"][0]["url"])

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

    async def test_player_headers_follow_only_their_own_mirror(self):
        self.item.update(
            referer="https://player.example/",
            player_headers={"Origin": "https://player.example", "User-Agent": "Client", "Cookie": "ignored"},
        )
        with patch.object(self.manager, "_download_hls_item", side_effect=[("failed", 0), ("success", 5)]) as hls:
            self.assertEqual(await self.download(), ("success", 5))
        self.assertEqual(hls.await_args_list[0].args[2], {
            "Referer": "https://player.example/", "Origin": "https://player.example", "User-Agent": "Client",
        })
        self.assertEqual(hls.await_args_list[1].args[2], {"Referer": "https://example.org/"})
