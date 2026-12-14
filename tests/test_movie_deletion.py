import asyncio
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from backend.api.router import delete_task, delete_task_item, open_task_folder
from backend.core.downloader import DownloadManager
from backend.core.limits import ResizableLimiter
from backend.database.models import Base, DownloadTask


class MovieDeletionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / "movie"
        self.folder.mkdir()
        self.existing = self.folder / "finished.mp4"
        self.existing.write_bytes(b"existing")
        engine = create_engine("sqlite://")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.db = self.enterContext(Session(engine))
        self.db.add(DownloadTask(
            id="movie", url="https://example.org/movie", status="downloading",
            title="Movie", output_path=str(self.folder),
        ))
        self.db.commit()
        self.manager = DownloadManager()
        self.manager.global_item_semaphore = ResizableLimiter(1)
        self.manager.task_events["movie"] = asyncio.Event()
        self.manager.task_events["movie"].set()
        self.enterContext(patch.object(DownloadManager, "get_instance", return_value=self.manager))
        self.enterContext(patch("backend.api.router.PROJECT_ROOT", self.root))
        self.settings = {
            "image_download_dir": str(self.root / "images"),
            "video_download_dir": str(self.root),
        }
        self.enterContext(patch("backend.api.router.get_settings", return_value=self.settings))

    async def test_flat_video_and_nested_roots_are_protected_from_task_and_item_deletion(self):
        self.settings["image_download_dir"] = str(self.root)
        self.settings["video_download_dir"] = str(self.folder)
        with patch("backend.api.router._open_directory") as opened:
            open_task_folder("movie", self.db)
            opened.assert_called_once_with(self.folder)
        with self.assertRaises(HTTPException) as error:
            await delete_task("movie", True, self.db)
        self.assertEqual(error.exception.status_code, 409)
        with self.assertRaises(HTTPException) as error:
            delete_task_item("movie", "Media", self.db)
        self.assertEqual(error.exception.status_code, 409)
        await delete_task("movie", False, self.db)
        self.assertEqual(self.existing.read_bytes(), b"existing")

    async def test_album_containing_other_download_root_cannot_be_deleted(self):
        self.settings["image_download_dir"] = str(self.folder / "pictures")
        with self.assertRaises(HTTPException) as error:
            await delete_task("movie", True, self.db)
        self.assertEqual(error.exception.status_code, 409)
        self.assertTrue(self.existing.exists())

    async def test_mixed_album_only_opens_and_deletes_its_image_folder(self):
        images = self.root / "images" / "movie"
        images.mkdir(parents=True)
        self.db.get(DownloadTask, "movie").output_path = str(images)
        self.db.commit()
        with patch("backend.api.router._open_directory") as opened:
            open_task_folder("movie", self.db)
            opened.assert_called_once_with(images)
        await delete_task("movie", True, self.db)
        self.assertFalse(images.exists())
        self.assertTrue(images.parent.exists())
        self.assertTrue(self.existing.exists())

    def start_movie(self):
        item = {
            "url": "https://example.org/sw.m3u8", "type": "hls", "height": 720,
            "source": "SW", "filename": "movie.mp4", "alternatives": [
                {"url": "https://example.org/fl.m3u8", "type": "hls", "height": 720, "source": "FL"},
            ],
        }
        task = asyncio.create_task(self.manager._download_item(
            None, "movie", "https://example.org/movie", self.folder, 0, item, Mock(), Mock()
        ))
        self.manager.task_handles["movie"] = task
        return task

    async def test_remove_during_hls_stops_worker_without_retry_or_deleting_finished_file(self):
        started = asyncio.Event()
        done = threading.Event()
        loop = asyncio.get_running_loop()

        def stream(urls):
            options = ytdlp.call_args.args[0]
            hook = options["progress_hooks"][0]
            with Path(options["outtmpl"]).with_suffix(".part").open("wb") as partial:
                partial.write(b"partial")
                loop.call_soon_threadsafe(started.set)
                for _ in range(200):
                    if done.wait(0.01):
                        break
                    hook({"status": "downloading", "downloaded_bytes": 7})
            return 1

        with patch("backend.core.media.yt_dlp.YoutubeDL") as ytdlp:
            ytdlp.return_value.__enter__.return_value.download.side_effect = stream
            task = self.start_movie()
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                await asyncio.wait_for(delete_task("movie", False, self.db), timeout=1)
            finally:
                done.set()
            self.assertEqual(task.result(), ("cancelled", 0))
            ytdlp.assert_called_once()
        self.assertIsNone(self.db.get(DownloadTask, "movie"))
        self.assertEqual(list(self.folder.iterdir()), [self.existing])

    async def test_pause_preserves_hls_journal_and_releases_slots_until_resume(self):
        loop = asyncio.get_running_loop()
        paths = []
        paused = asyncio.Event()
        self.manager.wait_until_runnable = lambda task_id: self.manager.task_events[task_id].wait()

        def download(urls):
            options = ytdlp.call_args.args[0]
            path = Path(options["outtmpl"])
            paths.append(path)
            journal = path.with_suffix(".ytdl")
            if len(paths) == 1:
                journal.write_bytes(b"fragment journal")
                ready = threading.Event()
                loop.call_soon_threadsafe(self.manager._set_task_paused, "movie", True)
                loop.call_soon_threadsafe(paused.set)
                loop.call_soon_threadsafe(ready.set)
                ready.wait(1)
                options["progress_hooks"][0]({"status": "downloading", "downloaded_bytes": 4})
                self.fail("Paused transfer continued")
            self.assertEqual(journal.read_bytes(), b"fragment journal")
            path.write_bytes(b"complete")
            return 0

        with patch("backend.core.media.yt_dlp.YoutubeDL") as ytdlp:
            def new_downloader(options):
                instance = MagicMock()
                instance.__enter__.return_value.download.side_effect = download
                return instance

            ytdlp.side_effect = new_downloader
            task = self.start_movie()
            try:
                async with asyncio.timeout(2):
                    await paused.wait()
                    while self.manager.global_item_semaphore.active:
                        await asyncio.sleep(0.01)
                self.assertFalse(task.done())
                self.assertFalse((self.folder / "movie.mp4").exists())
            finally:
                self.manager._set_task_paused("movie", False)
            self.assertEqual(await asyncio.wait_for(task, timeout=2), ("success", 8))
        self.assertEqual(len(paths), 2)
        self.assertEqual(paths[0], paths[1])
        self.assertFalse(paths[0].parent.exists())
        self.assertEqual(self.existing.read_bytes(), b"existing")

    async def test_delete_while_waiting_for_capacity_releases_host_and_removes_directory(self):
        async with self.manager.global_item_semaphore:
            task = self.start_movie()
            async with asyncio.timeout(2):
                while not self.manager.host_semaphores:
                    await asyncio.sleep(0.01)
            await asyncio.wait_for(delete_task("movie", True, self.db), timeout=1)
            self.assertEqual(task.result(), ("cancelled", 0))
            self.assertEqual(self.manager.host_semaphores["example.org"].active, 0)
        self.assertFalse(self.folder.exists())
        self.assertIsNone(self.db.get(DownloadTask, "movie"))

    async def test_cancel_blocks_queued_fragment_requests_before_any_progress(self):
        started = asyncio.Event()
        release = threading.Event()
        loop = asyncio.get_running_loop()

        def download(urls):
            loop.call_soon_threadsafe(started.set)
            release.wait(2)
            instance.urlopen("https://example.org/next.ts")
            return 1

        with patch("backend.core.media.yt_dlp.YoutubeDL") as ytdlp:
            instance = ytdlp.return_value.__enter__.return_value
            request = instance.urlopen
            instance.download.side_effect = download
            task = self.start_movie()
            try:
                await asyncio.wait_for(started.wait(), timeout=2)
                self.assertFalse(await self.manager.cancel_task_and_wait("movie", timeout=0))
                self.assertTrue(self.existing.exists())
            finally:
                release.set()
            self.assertEqual(await asyncio.wait_for(task, timeout=1), ("cancelled", 0))
            request.assert_not_called()
            ytdlp.assert_called_once()

    async def test_locked_folder_keeps_stopped_record_and_allows_remove_only(self):
        with patch("backend.api.router._remove_tree_with_retries", side_effect=PermissionError("locked")):
            with self.assertRaises(HTTPException) as error:
                await delete_task("movie", True, self.db)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.db.get(DownloadTask, "movie").status, "error")
        await delete_task("movie", False, self.db)
        self.assertTrue(self.existing.exists())
        self.assertIsNone(self.db.get(DownloadTask, "movie"))

    async def test_keep_files_never_requires_or_removes_a_stored_path_outside_current_root(self):
        self.db.get(DownloadTask, "movie").output_path = str(self.root.parent)
        self.db.commit()
        with patch("backend.api.router._remove_tree_with_retries") as remove:
            with self.assertRaises(HTTPException) as error:
                await delete_task("movie", True, self.db)
            self.assertEqual(error.exception.status_code, 400)
            await delete_task("movie", False, self.db)
            remove.assert_not_called()
        self.assertIsNone(self.db.get(DownloadTask, "movie"))
