import asyncio
import json
import re
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from backend.core.config import DEFAULT_SETTINGS, PERFORMANCE_PRESETS
from backend.core.downloader import DownloadManager, _ByteReporter
from backend.core.limits import ResizableLimiter
from backend.core.ranges import RangeWindow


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

    async def test_direct_range_limit_is_independent_of_image_profile(self):
        settings = {
            **DEFAULT_SETTINGS, **PERFORMANCE_PRESETS["images"]["Gentle"],
            "video_range_connections": 2,
        }
        self.manager.task_item_limiters.clear()
        self.manager.video_task_limiters["one"] = self.items
        await self.manager.apply_runtime_settings(settings)
        self.assertEqual(await self.download(), ("success", len(VIDEO)))
        self.assertEqual(self.server.peak, 2)
        self.assertEqual(self.target.read_bytes(), VIDEO)
        self.assertEqual(self.manager.host_semaphores, {})
        self.assertEqual(self.manager.video_host_semaphores["cdn.example.org"].active, 0)
        self.assertEqual(self.manager.global_item_semaphore.active, 0)
        self.assertEqual(self.items.active, 0)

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

    def test_range_concurrency_recovers_gradually_and_stays_bounded(self):
        window = RangeWindow(5)
        window.back_off()
        self.assertEqual(window.limit, 2)
        window.back_off(throttled=True)
        for _ in range(7):
            window.completed()
        self.assertEqual(window.limit, 1)
        window.completed()
        self.assertEqual(window.limit, 2)
        for _ in range(100):
            window.completed()
        self.assertEqual(window.limit, 5)

    def test_recovered_bytes_contribute_to_progress_but_not_speed(self):
        state = {"transferred": 0}
        in_flight = {}
        report = _ByteReporter(0, in_flight, state)
        report.restore(100, 200)
        report(120, 200)
        self.assertEqual(in_flight[0], (120, 200))
        self.assertEqual(state["transferred"], 20)
        self.assertEqual(state["restored_bytes"], 100)
        report(0, None)
        self.assertEqual(state["restored_bytes"], 0)

    async def test_expired_media_link_preserves_checkpoint_for_fresh_extraction(self):
        partial, state = await self.interrupt_video()
        self.server.on_request = lambda response, *_: setattr(response, "status_code", 403)
        self.assertEqual(await self.download(), ("failed", 0))
        self.assertTrue(state.exists())
        self.assertEqual(partial.read_bytes(), VIDEO[:131])
        self.server = RangeServer()
        self.assertEqual(await self.download(), ("success", len(VIDEO)))
        self.assertEqual(self.server.requests[1][1]["Range"], "bytes=131-170")
        self.assertEqual(self.target.read_bytes(), VIDEO)

    async def test_serial_video_checkpoints_only_with_range_support(self):
        self.manager.host_limit = 1
        entered = asyncio.Event()

        @asynccontextmanager
        async def serial(*args, **kwargs):
            async with RangeServer.stream(self.server, *args, **kwargs) as response:
                async def chunks():
                    yield response.body[:104]
                    entered.set()
                    await asyncio.Event().wait()

                response.headers["accept-ranges"] = "bytes"
                response.aiter_content = chunks
                yield response

        with patch.object(self.server, "stream", serial):
            job = asyncio.create_task(self.download())
            await asyncio.wait_for(entered.wait(), timeout=2)
            job.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await job
        self.assertNotIn("Range", self.server.requests[0][1])
        self.assertEqual(await self.download(), ("success", len(VIDEO)))
        self.assertTrue(self.server.requests[2][1]["Range"].startswith("bytes=104-"))
        self.assertEqual(self.target.read_bytes(), VIDEO)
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

    async def interrupt_video(self):
        # Complete a contiguous prefix and interrupt the remaining requests,
        # just as DownloadManager.stop() cancels the application's workers.
        blocked = asyncio.Event()

        async def stop_after_first_blocks(start):
            if start >= 131:
                blocked.set()
                await asyncio.Event().wait()

        self.server.on_read = stop_after_first_blocks
        item = {**ITEM, "url": ITEM["url"] + "?token=original"}
        job = asyncio.create_task(self.download(item))
        async with asyncio.timeout(2):
            await blocked.wait()
        job.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await job
        self.assert_released()
        self.assertFalse(self.target.exists())
        partial = self.folder / "movie.mp4.part"
        state = next(self.folder.glob("*.resume"))
        self.assertEqual(partial.read_bytes(), VIDEO[:131])
        self.assertEqual(json.loads(state.read_text())["size"], 131)
        self.assertNotIn("token", state.read_text())
        self.assertNotIn("example.org", state.read_text())
        self.server = RangeServer()
        return partial, state

    async def test_fresh_manager_reuses_verified_prefix_after_url_refresh(self):
        partial, _ = await self.interrupt_video()
        with partial.open("ab") as f:
            f.write(b"uncommitted tail")
        self.manager = DownloadManager()
        self.manager.task_events["one"] = self.event
        self.manager.global_item_semaphore = ResizableLimiter(4)
        self.manager.host_limit = 3
        self.manager.task_item_limiters["one"] = self.items
        refreshed = {**ITEM, "url": ITEM["url"] + "?token=refreshed"}
        self.assertEqual(await self.download(refreshed), ("success", len(VIDEO)))
        self.assertEqual(self.server.requests[0][1]["Range"], "bytes=0-10")
        self.assertEqual(self.server.requests[1][1]["Range"], "bytes=131-170")
        self.assertEqual(self.target.read_bytes(), VIDEO)
        self.assertEqual(list(self.folder.iterdir()), [self.target])
        self.assert_released()

    async def test_invalid_checkpoints_restart_from_fresh_bytes(self):
        for fault in ("tampered", "truncated", "metadata", "changed", "reused-tag", "different-path"):
            with self.subTest(fault=fault):
                partial, state = await self.interrupt_video()
                item = dict(ITEM)
                if fault == "tampered":
                    partial.write_bytes(b"x" * 131)
                elif fault == "truncated":
                    partial.write_bytes(b"short")
                elif fault == "metadata":
                    state.write_text("incomplete")
                elif fault == "different-path":
                    item["url"] += "/new"
                else:
                    def replace_version(response, start, headers):
                        if fault == "changed":
                            response.headers["etag"] = '"video-2"'
                        response.body = VIDEO[::-1][start:start + len(response.body)]
                    self.server.on_request = replace_version
                self.assertEqual(await self.download(item), ("success", len(VIDEO)))
                self.assertEqual(self.server.requests[1][1]["Range"], "bytes=11-50")
                expected = VIDEO[::-1] if fault in {"changed", "reused-tag"} else VIDEO
                self.assertEqual(self.target.read_bytes(), expected)
                self.assertEqual(list(self.folder.iterdir()), [self.target])
                self.target.unlink()
                self.server = RangeServer()

    async def test_duplicate_target_is_written_only_once(self):
        results = await asyncio.gather(self.download(), self.download())
        self.assertCountEqual(results, [("success", len(VIDEO)), ("skipped", len(VIDEO))])
        self.assertEqual(sum(h["Range"] == "bytes=0-10" for _, h in self.server.requests), 1)
        self.assertEqual(self.target.read_bytes(), VIDEO)
        self.assert_released()
