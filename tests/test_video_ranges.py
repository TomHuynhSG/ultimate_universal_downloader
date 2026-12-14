import asyncio
import re
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend.core.downloader import DownloadManager
from backend.core.limits import ResizableLimiter


VIDEO = bytes(range(251))
REFERER = "https://example.org/movie"
ITEM = {"url": "https://cdn.example.org/file", "filename": "movie.mp4", "referer": REFERER}


class RangeServer:
    def __init__(self):
        self.requests = []
        self.active = self.peak = 0
        self.completed = []
        self.on_request = None
        self.on_read = None

    @asynccontextmanager
    async def stream(self, method, url, *, headers, **options):
        self.requests.append((url, headers))
        interval = headers.get("Range")
        if interval:
            match = re.fullmatch(r"bytes=(\d+)-(\d*)", interval)
            start = int(match[1])
            stop = min(len(VIDEO), int(match[2]) + 1 if match[2] else len(VIDEO))
        else:
            start, stop = 0, len(VIDEO)
        response = SimpleNamespace(
            status_code=206 if interval else 200,
            headers={
                "content-range": f"bytes {start}-{stop - 1}/{len(VIDEO)}",
                "content-length": str(stop - start),
                "etag": '"video-1"',
            },
            body=VIDEO[start:stop],
        )
        if self.on_request:
            self.on_request(response, start, headers)

        async def chunks():
            await asyncio.sleep(0)  # Simulate a pending socket read.
            if self.on_read:
                await self.on_read(start)
            yield response.body
            self.completed.append(start)

        self.active += 1
        self.peak = max(self.active, self.peak)
        try:
            response.aiter_content = chunks
            yield response
        finally:
            self.active -= 1


class VideoRangeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.target = self.folder / "movie.mp4"
        self.manager = DownloadManager()
        self.manager.global_item_semaphore = ResizableLimiter(5)
        self.manager.host_limit = 4
        self.items = self.manager.task_item_limiters["one"] = ResizableLimiter(3)
        self.event = self.manager.task_events["one"] = asyncio.Event()
        self.event.set()
        self.server = RangeServer()
        self.logger = Mock()
        self.updates = []
        self.enterContext(patch("backend.core.ranges.PROBE_BYTES", 11))
        self.enterContext(patch("backend.core.ranges.MIN_VIDEO_BYTES", 64))
        self.enterContext(patch("backend.core.ranges.MIN_BLOCK_BYTES", 8))
        self.enterContext(patch("backend.core.ranges.MAX_BLOCK_BYTES", 40))

    async def download(self, item=ITEM):
        async with self.items, asyncio.timeout(3):
            return await self.manager._download_item(
                self.server, "one", "https://example.org/", self.folder, 0, item, self.logger,
                lambda *args: self.updates.append(args),
            )

    def assert_released(self):
        self.assertEqual(self.server.active, 0)
        self.assertEqual(self.manager.global_item_semaphore.active, 0)
        self.assertEqual(self.items.active, 0)
        self.assertEqual(self.manager.host_semaphores["cdn.example.org"].active, 0)

    async def test_out_of_order_ranges_use_spare_workers_and_publish_atomically(self):
        ahead = asyncio.Event()

        async def delay_first(start):
            self.assertFalse(self.target.exists())
            if start == 11:
                await ahead.wait()
            elif start >= 131:
                ahead.set()

        self.server.on_read = delay_first
        self.assertEqual(await self.download(), ("success", len(VIDEO)))
        self.assertEqual(self.server.peak, 3)
        self.assertNotEqual(self.server.completed, sorted(self.server.completed))
        self.assertEqual(self.target.read_bytes(), VIDEO)
        self.assertEqual(list(self.folder.iterdir()), [self.target])
        self.assertEqual(self.updates, sorted(self.updates))
        self.assertEqual(self.updates[-1], (len(VIDEO), len(VIDEO)))
        self.assertTrue(all(total == len(VIDEO) for _, total in self.updates))
        for index, (url, headers) in enumerate(self.server.requests):
            self.assertEqual(url, ITEM["url"])
            self.assertEqual(headers["Referer"], REFERER)
            self.assertEqual(headers["Accept-Encoding"], "identity")
            if index:
                self.assertEqual(headers["If-Range"], '"video-1"')
        self.assert_released()

    async def test_host_and_global_limits_and_no_nested_slot_deadlock(self):
        for host, overall in [(2, 5), (4, 2), (1, 5), (4, 1)]:
            with self.subTest(host=host, overall=overall):
                self.manager.host_limit = host
                self.manager.host_semaphores.clear()
                await self.manager.global_item_semaphore.resize(overall)
                self.server = RangeServer()
                self.assertEqual(await self.download(), ("success", len(VIDEO)))
                self.assertEqual(self.server.peak, min(host, overall))
                if self.server.peak == 1:
                    self.assertNotIn("Range", self.server.requests[0][1])
                self.assert_released()
                self.target.unlink()

    async def test_live_worker_limit_can_shrink_while_ranges_are_running(self):
        async def shrink(start):
            if start == 11:
                await self.items.resize(1)
            elif start >= 131:
                self.assertEqual(self.server.active, 1)

        self.server.on_read = shrink
        self.assertEqual(await self.download(), ("success", len(VIDEO)))
        self.assertEqual(self.target.read_bytes(), VIDEO)
        self.assert_released()

    async def test_ignored_probe_uses_original_response_once(self):
        def ignore(response, start, headers):
            response.status_code = 200
            response.headers = {"content-length": str(len(VIDEO))}
            response.body = VIDEO

        self.server.on_request = ignore
        self.assertEqual(await self.download(), ("success", len(VIDEO)))
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(self.target.read_bytes(), VIDEO)
        self.assert_released()

    async def test_small_file_fits_in_probe_without_a_validator(self):
        def no_validator(response, start, headers):
            response.headers.pop("etag")

        self.server.on_request = no_validator
        with patch("backend.core.ranges.PROBE_BYTES", 256):
            self.assertEqual(await self.download(), ("success", len(VIDEO)))
        self.assertEqual(len(self.server.requests), 1)
        self.assertEqual(self.target.read_bytes(), VIDEO)
        self.assert_released()

    async def test_short_range_retries_just_missing_bytes(self):
        def truncate(response, start, headers):
            if start == 51:
                response.body = response.body[:17]

        self.server.on_request = truncate
        self.assertEqual(await self.download(), ("success", len(VIDEO)))
        intervals = [h["Range"] for _, h in self.server.requests]
        self.assertIn("bytes=68-90", intervals)
        self.assertEqual(len(intervals), 8)  # Probe, six blocks, one repair.
        self.assertEqual(self.target.read_bytes(), VIDEO)
        self.assertEqual(self.updates, sorted(self.updates))
        self.assert_released()

    async def test_throttled_range_retries_serially_from_committed_prefix(self):
        def throttle(response, start, headers):
            if start == 11:
                self.server.on_request = None
                response.status_code = 429
                response.headers["retry-after"] = "0"

        def on_log(message):
            if "HTTP 429" in message:
                self.assertEqual(self.server.active, 0)
                self.server.peak = 0

        self.server.on_request = throttle
        self.logger.log.side_effect = on_log
        self.assertEqual(await self.download(), ("success", len(VIDEO)))
        self.assertIn("HTTP 429", str(self.logger.log.call_args_list))
        self.assertEqual(self.server.peak, 1)
        self.assertEqual(self.target.read_bytes(), VIDEO)
        self.assert_released()

    async def test_unsafe_ranges_restart_cleanly_with_plain_get(self):
        for fault in ("changed", "ignored", "wrong-offset", "encoded", "oversized", "weak", "denied"):
            def corrupt(response, start, headers):
                if "Range" not in headers:
                    response.body = VIDEO[::-1]
                elif fault == "weak":
                    response.headers["etag"] = 'W/"weak"'
                elif fault == "denied":
                    response.status_code = 416
                elif start == 11:
                    if fault == "changed":
                        response.headers["etag"] = '"video-2"'
                    elif fault == "ignored":
                        response.status_code = 200
                    elif fault == "wrong-offset":
                        response.headers["content-range"] = "bytes 12-51/251"
                    elif fault == "encoded":
                        response.headers["content-encoding"] = "gzip"
                    elif fault == "oversized":
                        response.body += b"extra"

            with self.subTest(fault=fault):
                self.server = RangeServer()
                self.server.on_request = corrupt
                self.assertEqual(await self.download(), ("success", len(VIDEO)))
                self.assertNotIn("Range", self.server.requests[-1][1])
                self.assertEqual(self.target.read_bytes(), VIDEO[::-1])
                self.assertIn((0, None), self.updates)
                self.assert_released()
                self.target.unlink()

    async def test_plain_get_that_keeps_returning_only_a_prefix_fails(self):
        def broken(response, start, headers):
            response.status_code = 206
            response.headers = {"content-range": "bytes 0-10/251", "content-length": "11"}
            response.body = VIDEO[:11]

        self.server.on_request = broken
        self.assertEqual(await self.download(), ("failed", 0))
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assert_released()

    async def test_pause_discards_uncommitted_blocks_and_resumes_verified_prefix(self):
        paused = False

        async def pause(start):
            nonlocal paused
            if start == 11 and not paused:
                paused = True
                self.event.clear()

        def on_log(message):
            if message.startswith("PAUSED:"):
                self.assertFalse(self.target.exists())
                self.assertEqual((self.folder / "movie.mp4.part").read_bytes(), VIDEO[:11])
                self.assertEqual(self.server.active, 0)
                self.event.set()

        self.server.on_read = pause
        self.logger.log.side_effect = on_log
        self.assertEqual(await self.download(), ("success", len(VIDEO)))
        self.assertEqual(self.target.read_bytes(), VIDEO)
        self.assertEqual(sum(h.get("Range") == "bytes=11-50" for _, h in self.server.requests), 2)
        self.assert_released()

    async def test_cancel_drains_all_workers_and_removes_partial(self):
        async def cancel(start):
            if start:
                self.manager._cancel_task("one")

        self.server.on_read = cancel
        self.assertEqual(await self.download(), ("cancelled", 0))
        self.assertEqual(list(self.folder.iterdir()), [])
        self.assert_released()
