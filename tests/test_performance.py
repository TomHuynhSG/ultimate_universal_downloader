import asyncio
import json
import tempfile
import unittest
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch

from backend.api.router import SettingsUpdate, api_get_settings, api_update_settings
from backend.core.config import DEFAULT_SETTINGS, PERFORMANCE_PRESETS, get_settings
from backend.core.downloader import DownloadManager
from backend.core.limits import ResizableLimiter


class PerformanceSettingsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = root / "settings.json"
        self.enterContext(patch("backend.core.config.SETTINGS_FILE", self.file))
        self.manager = DownloadManager()
        self.manager.global_item_semaphore = ResizableLimiter(15)
        self.enterContext(patch.object(DownloadManager, "get_instance", return_value=self.manager))

    def test_migrate_legacy_profiles_without_changing_queue_or_timeout(self):
        for name, values in [
            ("Gentle", (1, 2, 2, 1, 1, 45)),
            ("Balanced", (2, 3, 6, 3, 4, 30)),
            ("Fast", (4, 8, 24, 8, 12, 30)),
        ]:
            with self.subTest(name=name):
                keys = (
                    "max_concurrent_tasks", "max_concurrent_items", "max_global_items",
                    "max_concurrent_per_host", "max_extract_concurrency", "request_timeout_seconds",
                )
                old = dict(zip(keys, values))
                self.file.write_text(json.dumps(old), encoding="utf-8")
                migrated = get_settings()
                for profiles in PERFORMANCE_PRESETS.values():
                    for key, value in profiles[name].items():
                        self.assertEqual(migrated[key], value)
                for key in ("max_concurrent_tasks", "max_global_items", "request_timeout_seconds"):
                    self.assertEqual(migrated[key], old[key])
                self.assertEqual(json.loads(self.file.read_text(encoding="utf-8")), old)

    def test_legacy_custom_limits_keep_existing_range_and_fragment_caps(self):
        self.file.write_text('{"max_concurrent_items": 2, "max_concurrent_per_host": 5}')
        settings = get_settings()
        self.assertEqual(settings["max_concurrent_items"], 2)
        self.assertEqual(settings["max_concurrent_per_host"], 5)
        self.assertEqual(settings["video_range_connections"], 2)
        self.assertEqual(settings["video_hls_fragments"], 5)

    async def test_independent_presets_and_manual_changes_round_trip(self):
        draft = api_get_settings()
        profiles = draft.pop("performance_presets")
        for media in profiles.values():
            self.assertTrue(media["Balanced"].items() <= draft.items())
        draft.update(profiles["images"]["Gentle"])
        draft.update(profiles["videos"]["Fast"])
        draft["video_range_connections"] = 7
        result = await api_update_settings(SettingsUpdate(**draft))
        self.assertEqual(result["settings"], draft)
        self.assertEqual(get_settings(), draft)
        self.assertEqual(self.manager.host_limit, 1)
        self.assertEqual(self.manager.video_settings["video_max_concurrent_per_host"], 10)
        self.assertNotIn("performance_presets", self.file.read_text(encoding="utf-8"))
        for field, value in [("video_range_connections", 9), ("video_hls_fragments", 17),
                             ("video_max_concurrent_items", 0), ("video_max_concurrent_per_host", 51)]:
            with self.subTest(field=field), self.assertRaises(ValueError):
                SettingsUpdate(**{**draft, field: value})

    async def test_hls_and_images_share_global_capacity_and_drain_independently(self):
        settings = {**DEFAULT_SETTINGS, **PERFORMANCE_PRESETS["images"]["Gentle"],
                    "max_global_items": 5}
        await self.manager.apply_runtime_settings(settings)
        manager = self.manager
        task = manager.video_task_limiters["mixed"] = ResizableLimiter(6)
        url = "https://example.org/movie.m3u8"
        async with asyncio.timeout(2), manager.download_slot(url, "mixed"), task:
            async with manager.download_slot(url, "mixed", video=True, hls=True) as fragments:
                self.assertEqual(fragments, 4)
                self.assertEqual(task.active, 4)
                self.assertEqual(manager.global_item_semaphore.active, 5)
                self.assertEqual(manager.host_semaphores["example.org"].active, 1)
                self.assertEqual(manager.video_host_semaphores["example.org"].active, 4)
                changes = {**settings, **PERFORMANCE_PRESETS["videos"]["Gentle"]}
                self.assertTrue((await manager.apply_runtime_settings(changes))["draining"])
                self.assertEqual(task.limit, 1)
            async with manager.download_slot(url, "mixed", video=True, hls=True) as fragments:
                self.assertEqual(fragments, 1)
        self.assertEqual(manager.global_item_semaphore.active, 0)
        self.assertEqual(manager.video_host_semaphores["example.org"].active, 0)
        self.assertEqual(task.active, 0)

    async def test_hls_uses_configured_fragments_and_returns_unused_slots(self):
        settings = {**DEFAULT_SETTINGS, "video_hls_fragments": 3}
        await self.manager.apply_runtime_settings(settings)
        url = "https://example.org/movie.m3u8"
        for capacity in (2, 6):
            task = self.manager.video_task_limiters["movie"] = ResizableLimiter(capacity)
            async with task, self.manager.download_slot(url, "movie", video=True, hls=True) as count:
                self.assertEqual(count, min(capacity, 3))
                self.assertEqual(self.manager.global_item_semaphore.active, count)
                self.assertEqual(self.manager.video_host_semaphores["example.org"].active, count)
            self.assertEqual(self.manager.global_item_semaphore.active, 0)

    async def test_four_active_movies_share_six_slots_even_with_out_of_order_extraction(self):
        manager = self.manager
        settings = {**DEFAULT_SETTINGS, "max_concurrent_tasks": 4, "max_global_items": 6}
        await manager.apply_runtime_settings(settings)
        url = "https://example.org/movie.m3u8"
        manager.task_handles = dict.fromkeys("abcd", asyncio.current_task())
        counts = {}
        async with asyncio.timeout(2), AsyncExitStack() as stack:
            for task_id in "dbca":
                limiter = manager.video_task_limiters[task_id] = ResizableLimiter(6)
                await stack.enter_async_context(limiter)
                counts[task_id] = await stack.enter_async_context(
                    manager.download_slot(url, task_id, video=True, hls=True)
                )
            self.assertEqual(counts, {"a": 2, "b": 2, "c": 1, "d": 1})
            self.assertEqual(manager.global_item_semaphore.active, 6)
            self.assertEqual(manager.video_host_semaphores["example.org"].active, 6)
        self.assertEqual(manager.global_item_semaphore.active, 0)
        self.assertEqual(manager.video_host_semaphores["example.org"].active, 0)

        # Priority is exclusive and a lone video can still use the whole pool.
        manager.priority_task_id = "c"
        async with manager.download_slot(url, "c", video=True, hls=True) as count:
            self.assertEqual(count, 6)
        manager.priority_task_id = None
        for task_id in "abc":
            manager._set_task_paused(task_id, True)
        async with manager.download_slot(url, "d", video=True, hls=True) as count:
            self.assertEqual(count, 6)
