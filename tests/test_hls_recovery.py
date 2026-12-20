import asyncio
import threading
import unittest
from collections import Counter
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from yt_dlp import YoutubeDL
from yt_dlp.networking import Response
from yt_dlp.networking.exceptions import HTTPError

from backend.core.config import DEFAULT_SETTINGS
from backend.core.downloader import DownloadManager
from backend.core.limits import ResizableLimiter


PNG = b"\x89PNG\r\n\x1a\n" + bytes(54) + b"IEND\xae\x42\x60\x82"
WEBP = b"RIFF" + (64).to_bytes(4, "little") + b"WEBPVP8X" + bytes(56)


class HlsRecoveryTests(unittest.IsolatedAsyncioTestCase):
    """Exercise yt-dlp's actual fragment pool, ordered writer and resume journal offline."""

    async def asyncSetUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.manager = DownloadManager()
        self.manager.global_item_semaphore = ResizableLimiter(4)
        await self.manager.apply_runtime_settings({**DEFAULT_SETTINGS, "video_hls_fragments": 4})
        self.manager.task_events["test"] = asyncio.Event()
        self.manager.task_events["test"].set()
        self.manager.video_task_limiters["test"] = ResizableLimiter(4)
        self.logger = Mock()
        self.progress = Mock()
        self.segments = {f"{n}.ts": bytes([n]) * 188 for n in range(48)}
        self.playlist = (
            "#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:1\n"
            + "".join(f"#EXTINF:1,\n{name}\n" for name in self.segments)
            + "#EXT-X-ENDLIST\n"
        ).encode()
        self.calls = Counter()
        self.workers = []
        self.failures = 3
        self.status = 404
        self.error_headers = {}
        self.content_type = "video/mp2t"
        self.item = {"url": "https://example.org/movie.m3u8", "type": "hls", "filename": "movie.mp4"}
        self.missing = threading.Event()
        self.enterContext(patch("backend.core.media.HLS_RETRY_DELAYS", (0.02, 0.02, 0.02)))
        self.enterContext(patch("backend.core.downloader.HLS_RESUME_DELAY", 0.01))

        def serve(downloader, request):
            # Use opaque fragment bytes and verify the assembled file before remuxing.
            downloader.params["fixup"] = "never"
            name = request.url.rsplit("/", 1)[-1]
            self.calls[name] += 1
            backup = "/backup/" in request.url
            if name == "9.ts" and not backup:
                self.workers.append(downloader.params["concurrent_fragment_downloads"])
                if self.calls[name] <= self.failures:
                    self.missing.set()
                    raise HTTPError(Response(BytesIO(), request.url, self.error_headers, status=self.status))
            body = self.segments.get(name, self.playlist)
            if backup and name in self.segments:
                body = b"B" * len(body)
            return Response(BytesIO(body), request.url, {
                "Content-Length": str(len(body)),
                "Content-Type": self.content_type if name in self.segments else "application/vnd.apple.mpegurl",
            })

        self.enterContext(patch.object(YoutubeDL, "urlopen", serve))

    async def download(self):
        async with self.manager.video_task_limiters["test"], asyncio.timeout(10):
            return await self.manager._download_item(
                None, "test", self.item["url"], self.folder, 0, self.item, self.logger, self.progress
            )

    def assert_complete(self):
        self.assertEqual(list(self.folder.iterdir()), [self.folder / "movie.mp4"])
        self.assertEqual((self.folder / "movie.mp4").read_bytes(), b"".join(self.segments.values()))
        self.assertEqual(self.calls["0.ts"], 1)
        self.assertTrue(self.progress.called)
        self.assertIn("HTTP 404", str(self.logger.log.call_args_list))
        self.assertNotIn("closed file", str(self.logger.log.call_args_list))

    async def test_transient_404_retries_only_missing_fragment(self):
        self.assertEqual(await self.download(), ("success", 48 * 188))
        self.assertEqual(self.workers, [4] * 4)
        for name in self.segments:
            self.assertEqual(self.calls[name], 4 if name == "9.ts" else 1)
        self.assert_complete()

    async def test_late_movie_gets_slots_while_first_resumes_its_journal(self):
        manager = self.manager
        await manager.global_item_semaphore.resize(4)
        manager.task_handles["test"] = asyncio.current_task()
        midway = threading.Event()
        release = threading.Event()
        workers = []

        def serve(downloader, request):
            downloader.params["fixup"] = "never"
            name = request.url.rsplit("/", 1)[-1]
            self.calls[name] += 1
            if name in self.segments:
                if int(name.split(".")[0]) >= 24 and not release.is_set():
                    midway.set()
                    release.wait(5)
            elif not workers or workers[-1] != downloader.params["concurrent_fragment_downloads"]:
                workers.append(downloader.params["concurrent_fragment_downloads"])
            body = self.segments.get(name, self.playlist)
            return Response(BytesIO(body), request.url, {
                "Content-Length": str(len(body)),
                "Content-Type": "video/mp2t" if name in self.segments else "application/vnd.apple.mpegurl",
            })

        with patch.object(YoutubeDL, "urlopen", serve):
            first = asyncio.create_task(self.download())
            try:
                self.assertTrue(await asyncio.to_thread(midway.wait, 4))
                self.assertEqual(manager.global_item_semaphore.active, 4)
                manager.task_handles["late"] = asyncio.current_task()
                async with asyncio.timeout(5):
                    # Let the first video's in-flight requests finish after
                    # the second video has asked for a share of the pool.
                    asyncio.get_running_loop().call_soon(release.set)
                    async with manager.download_slot(
                        self.item["url"], "late", video=True, hls=True
                    ) as slots:
                        self.assertEqual(slots, 2)
                        self.assertEqual(await first, ("success", 48 * 188))
            finally:
                release.set()
                await asyncio.gather(first, return_exceptions=True)
        self.assertEqual(workers, [4, 2])
        self.assertEqual(self.calls["0.ts"], 1)
        self.assertEqual((self.folder / "movie.mp4").read_bytes(), b"".join(self.segments.values()))
        self.assertEqual(manager.global_item_semaphore.active, 0)
        self.assertFalse(manager._hls_borrowers)

    async def test_plain_text_hls_keeps_player_headers_through_fragment_download(self):
        self.item.update(
            url="https://cdn.example/playlist.txt", height=720, referer="https://player.example/",
            player_headers={"Origin": "https://player.example", "User-Agent": "Test player"},
        )
        packets = (b"\x47" + bytes(187)) * 8
        files = {
            "playlist.txt": b"#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\n720p/index.txt\n",
            "720p/index.txt": b"#EXTM3U\n#EXT-X-TARGETDURATION:5\n#EXTINF:5,\nseg.png\n#EXT-X-ENDLIST\n",
            "720p/seg.png": packets,
        }
        seen = set()

        def serve(downloader, request):
            downloader.params["fixup"] = "never"
            path = request.url.removeprefix("https://cdn.example/")
            seen.add(path)
            # urlopen runs before yt-dlp merges the global and per-request headers.
            headers = downloader.params["http_headers"].copy()
            headers.update(request.headers)
            self.assertEqual(headers.get("Referer"), "https://player.example/")
            self.assertEqual(headers.get("Origin"), "https://player.example")
            self.assertEqual(headers.get("User-Agent"), "Test player")
            data = files[path]
            return Response(BytesIO(data), request.url, {
                "Content-Type": "image/png" if path.endswith(".png") else "text/plain",
                "Content-Length": str(len(data)),
            })

        with patch.object(YoutubeDL, "urlopen", serve):
            self.assertEqual(await self.download(), ("success", len(packets)))
        self.assertEqual(seen, set(files))
        self.assertEqual((self.folder / "movie.mp4").read_bytes(), packets)

    async def test_image_wrappers_are_removed_from_the_assembled_video(self):
        self.failures = 0
        video = b"".join(self.segments.values())
        images = (PNG, WEBP)
        self.segments = {
            name: images[n % 2] + body for n, (name, body) in enumerate(self.segments.items())
        }
        for self.content_type in ("image/png", "video/mp2t"):
            with self.subTest(content_type=self.content_type):
                self.assertEqual(await self.download(), ("success", len(video)))
                self.assertEqual((self.folder / "movie.mp4").read_bytes(), video)
                (self.folder / "movie.mp4").unlink()

    async def test_bare_image_segment_stops_source_and_never_publishes(self):
        self.failures = 0
        for image, self.content_type in ((PNG, "image/png"), (WEBP, "image/webp"), (PNG, "video/mp2t")):
            with self.subTest(content_type=self.content_type):
                self.calls.clear()
                self.logger.reset_mock()
                self.segments["9.ts"] = image
                self.assertEqual(await self.download(), ("failed", 0))
                self.assertEqual(self.calls["9.ts"], 1)
                self.assertIn("missing video segments", str(self.logger.log.call_args_list))
                self.assertNotIn("SUCCESS", str(self.logger.log.call_args_list))
                self.assertEqual(list(self.folder.iterdir()), [])

    async def test_bare_image_segment_switches_to_backup(self):
        self.failures = 0
        self.content_type = "image/png"
        self.segments["9.ts"] = PNG
        # The backup serves the same names with its own bytes.
        size = sum(map(len, self.segments.values()))
        self.item.update(source="first", height=None, alternatives=[{
            "url": "https://example.org/backup/index.m3u8", "type": "hls", "source": "backup", "height": None,
        }])
        self.assertEqual(await self.download(), ("success", size))
        self.assertEqual((self.folder / "movie.mp4").read_bytes(), b"B" * size)

    async def test_longer_outage_resumes_journal_with_fewer_connections(self):
        self.failures = 5
        self.assertEqual(await self.download(), ("success", 48 * 188))
        self.assertEqual(self.workers, [4] * 4 + [2] * 2)
        self.assert_complete()

    async def test_permanent_gap_limits_prefetch_and_never_publishes(self):
        self.failures = 100
        self.assertEqual(await self.download(), ("failed", 0))
        self.assertEqual(self.workers, [4] * 4 + [2] * 4)
        self.assertEqual(self.calls["0.ts"], 1)
        self.assertEqual(self.calls["47.ts"], 0)
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assertEqual(self.manager.global_item_semaphore.active, 0)

    async def test_permanent_gap_switches_to_clean_backup_after_recovery(self):
        self.failures = 100
        self.item.update(source="first", height=None, alternatives=[{
            "url": "https://example.org/backup/index.m3u8", "type": "hls", "source": "backup", "height": None,
        }])
        self.assertEqual(await self.download(), ("success", 48 * 188))
        self.assertEqual(self.workers, [4] * 4 + [2] * 4)
        self.assertEqual(self.calls["0.ts"], 2)
        self.assertEqual((self.folder / "movie.mp4").read_bytes(), b"B" * (48 * 188))
        self.progress.assert_any_call(0, None)

    async def test_long_retry_after_ends_source_without_another_request(self):
        self.status = 503
        self.error_headers = {"Retry-After": "120"}
        self.assertEqual(await self.download(), ("failed", 0))
        self.assertEqual(self.calls["9.ts"], 1)
        self.assertEqual(list(self.folder.iterdir()), [])

    async def test_cancel_during_rate_limit_backoff_drains_workers(self):
        self.status = 429
        with patch("backend.core.media.HLS_RETRY_DELAYS", (20,)):
            task = asyncio.create_task(self.download())
            try:
                self.assertTrue(await asyncio.to_thread(self.missing.wait, 5))
            finally:
                self.manager._cancel_task("test")
                result = await asyncio.wait_for(task, 3)
        self.assertEqual(result, ("cancelled", 0))
        self.assertEqual(self.calls["9.ts"], 1)
        self.assertEqual(self.manager.global_item_semaphore.active, 0)
        self.assertEqual(list(self.folder.iterdir()), [])
