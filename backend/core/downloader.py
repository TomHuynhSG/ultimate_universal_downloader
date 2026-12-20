from __future__ import annotations

import asyncio
import datetime
import hashlib
import json
import logging
import os
import stat
import tempfile
import threading
import time
import urllib.parse
from collections import OrderedDict
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from weakref import WeakValueDictionary

import aiofiles
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException

from backend.core import ranges
from backend.core.checkpoint import VideoCheckpoint
from backend.core.config import get_settings
from backend.core.limits import ResizableLimiter
from backend.core.media import HlsRequestError, IncompleteHls, MediaProcessor
from backend.core.paths import (
    MAX_FILENAME_LENGTH,
    MAX_MOVIE_FILENAME_LENGTH,
    PROJECT_ROOT,
    resolve_within,
    sanitize_component,
    sanitize_filename,
    task_output_path,
    unique_filename,
)
from backend.core.ranges import RangeUnsupported, VideoRanges
from backend.core.streams import RETRYABLE_STATUSES, open_stream, retry_delay
from backend.database.models import DownloadTask, SessionLocal
from backend.plugins.base import InvalidVideoURL, SourceUnavailable
from backend.plugins.hls import hls_headers
from backend.plugins.manager import PluginManager
from backend.plugins.preview import PREVIEW_TIMEOUT, preview_fields, preview_label
from backend.plugins.utils import resize_runtime_extraction_limit


MAX_AUTO_RETRIES = 2
MAX_PREVIEWS = 3
METADATA_RETRY_DELAY = 2
HLS_RESUME_DELAY = 2
VIDEO_EXTENSIONS = {".avi", ".m4v", ".mkv", ".mov", ".mp4", ".webm"}
KNOWN_EXTENSIONS = VIDEO_EXTENSIONS | {
    ".avif",
    ".gif",
    ".jpeg",
    ".jpg",
    ".pdf",
    ".png",
    ".webp",
    ".zip",
}
# curl_cffi only aborts a streamed transfer below 1 byte/s, and X's video CDN
# can leave a connection silent for minutes while a fresh one runs at full
# speed. These bound how long one connection may idle or crawl before it is
# dropped and the download resumes from the partial file on a new one.
STALL_TIMEOUT_SECONDS = 20
LOW_SPEED_WINDOW_SECONDS = 30
LOW_SPEED_BYTES_PER_SECOND = 16 * 1024
# Reconnects that moved data forward are free; a stalled connection that
# delivered nothing counts as an ordinary failed attempt instead.
MAX_FREE_RECONNECTS = 10
WRITE_BUFFER_BYTES = 256 * 1024
PROGRESS_INTERVAL_SECONDS = 0.5
MIRROR_SPEED_WINDOW = 30
MIRROR_MIN_RATE = 64 * 1024


class SlowMirror(RuntimeError):
    """The current source is slow and another verified source is available."""


class MirrorWatch:
    """Track sustained transfer speed independently of the dashboard refresh rate."""

    def __init__(self):
        self.started = None
        self.start_bytes = 0
        self.slow = False

    def check(self, received, fraction, now):
        if self.slow:
            raise SlowMirror("Switching away from a slow source")
        if self.started is None:
            self.started, self.start_bytes = now, received
            return
        elapsed = now - self.started
        if elapsed >= MIRROR_SPEED_WINDOW:
            rate = (received - self.start_bytes) / elapsed
            self.started, self.start_bytes = now, received
            if rate < MIRROR_MIN_RATE and fraction < 0.9:
                self.slow = True
                raise SlowMirror(f"{rate / 1024:.1f} KiB/s over {elapsed:.0f}s")


class StalledTransfer(RuntimeError):
    """A streamed download stopped making progress on its connection."""

    def __init__(self, message, received):
        super().__init__(message)
        self.received = received


class TransferInterrupted(RuntimeError):
    """The owning task was paused or cancelled while a transfer was in flight."""


class _RebalanceHls(RuntimeError):
    """Reopen the same playlist with fewer workers for a waiting task."""


class ExpiredSource(RuntimeError):
    """The next attempt needs fresh plugin metadata before resuming."""


async def _checkpoint_io(operation, *args):
    """Finish filesystem work before releasing the destination lock on shutdown."""
    worker = asyncio.create_task(asyncio.to_thread(operation, *args))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        await asyncio.gather(worker, return_exceptions=True)
        raise


class _ByteReporter:
    """Keep restored progress out of the current connection's speed estimate."""

    def __init__(self, index, in_flight, state):
        self.index = index
        self.in_flight = in_flight
        self.state = state

    def restore(self, received, expected):
        self.in_flight[self.index] = (received, expected)
        self.state["restored_bytes"] = received

    def video(self, mode, slots):
        self.state["video_mode"] = mode
        self.state["video_slots"] = slots

    def __call__(self, received, expected):
        previous = self.in_flight.get(self.index, (0, None))[0]
        self.state["transferred"] += max(0, received - previous)
        self.in_flight[self.index] = (received, expected)
        if received == 0:
            self.state["restored_bytes"] = 0


def _check_retryable(response, attempt, filename):
    if response.status_code in RETRYABLE_STATUSES:
        delay = retry_delay(response.headers, 2**attempt)
        raise RuntimeError(f"retry:{delay}:HTTP {response.status_code} for {filename}")


async def _watched_chunks(
    response,
    stall_timeout,
    window_seconds,
    min_rate,
    interrupted=None,
    poll_seconds=0.5,
):
    """Yield body chunks, raising StalledTransfer when the connection idles or crawls.

    While waiting for data it also polls `interrupted`, so pausing or deleting
    a task takes effect at once instead of after the stall timeout.
    """
    chunks = response.aiter_content()
    received = 0
    window_started = time.monotonic()
    window_bytes = 0
    too_slow = None
    loop = asyncio.get_running_loop()

    def poll():
        nonlocal timer
        remaining = deadline - loop.time()
        if remaining <= 0 or (interrupted and interrupted()):
            scope.reschedule(0)
        else:
            timer = loop.call_later(min(poll_seconds, remaining), poll)

    while True:
        # Most reads are ready immediately. Await the iterator directly instead
        # of scheduling a task and a second wait for every curl callback.
        deadline = loop.time() + stall_timeout
        timer = loop.call_later(min(poll_seconds, stall_timeout), poll)
        scope = asyncio.timeout(None)
        try:
            async with scope:
                chunk = await anext(chunks)
        except TimeoutError:
            if not scope.expired():
                raise
            if interrupted and interrupted():
                raise TransferInterrupted(f"after {received} bytes on this connection") from None
            raise StalledTransfer(f"no data for {stall_timeout:g}s", received) from None
        except StopAsyncIteration:
            return
        finally:
            timer.cancel()
        if too_slow:
            # Only give up once more body is actually pending: a crawl that
            # just delivered the final chunk must still complete, or the resume
            # would ask for a range past the end of the file.
            raise StalledTransfer(too_slow, received)
        received += len(chunk)
        window_bytes += len(chunk)
        elapsed = time.monotonic() - window_started
        if elapsed >= window_seconds:
            if window_bytes / max(elapsed, 1e-9) < min_rate:
                too_slow = f"below {min_rate / 1024:g} KiB/s for {elapsed:.0f}s"
            else:
                window_started = time.monotonic()
                window_bytes = 0
        yield chunk


def _utcnow():
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


def _hls_progress_hook(report, watch=None, logger=None):
    """Forward yt-dlp worker updates to the same byte reporter as direct files."""
    loop = asyncio.get_running_loop()
    lock = threading.Lock()
    tracks = {}
    track_count = 1
    next_report = 0.0
    next_warning = 0.0

    def hook(event):
        nonlocal next_report, next_warning, track_count
        status = event.get("status")
        if status == "retrying" and logger:
            with lock:
                now = time.monotonic()
                if now >= next_warning and not loop.is_closed():
                    next_warning = now + 5
                    loop.call_soon_threadsafe(
                        logger.log, f"HTTP {event['http_status']} on HLS request. Retrying in place."
                    )
            return
        if status not in {"downloading", "finished"}:
            return
        with lock:
            now = time.monotonic()
            if watch and watch.slow:
                raise SlowMirror("Switching away from a slow source")
            if status != "finished" and now < next_report:
                return
            next_report = now + PROGRESS_INTERVAL_SECONDS / 2
            info = event.get("info_dict") or {}
            key = info.get("format_id") or event.get("filename")
            # yt-dlp resets its counters between separate video and audio files.
            if info.get("acodec") == "none" or info.get("vcodec") == "none":
                track_count = 2
            prev_bytes, prev_fraction = tracks.get(key, (0, 0))
            received = max(prev_bytes, event.get("downloaded_bytes") or 0)
            total = event.get("total_bytes") or event.get("total_bytes_estimate")
            fragments = event.get("fragment_count")
            if status == "finished":
                fraction = 1.0
            elif fragments and event.get("fragment_index") is not None:
                # The running byte estimate fluctuates as parallel fragments arrive.
                fraction = event["fragment_index"] / fragments
            else:
                fraction = received / total if total else 0
            tracks[key] = (received, max(prev_fraction, fraction))
            downloaded = sum(size for size, _ in tracks.values())
            # Reserve 100% for successful postprocessing and atomic rename.
            progress = min(0.99, sum(part for _, part in tracks.values()) / track_count)
            expected = downloaded / progress if progress else None
            if watch and status == "downloading":
                watch.check(downloaded, progress, now)
            if report and not loop.is_closed():
                loop.call_soon_threadsafe(report, downloaded, expected)

    return hook


def _file_size(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return 0
    return info.st_size if stat.S_ISREG(info.st_mode) else 0


def _prepare_destination(output_path, subfolder, filename, is_hls, direct_video=False):
    """Run path resolution and filesystem checks together off the event loop."""
    directory = resolve_within(output_path, subfolder) if subfolder else Path(output_path)
    target = resolve_within(directory, filename)
    partial = target.with_name(
        f"{target.stem}.part{target.suffix}" if is_hls else f"{target.name}.part"
    )
    if is_hls and len(target.name) > MAX_FILENAME_LENGTH:
        # yt-dlp adds format IDs and fragment numbers to its working paths.
        digest = hashlib.sha256(target.name.encode("utf-8")).hexdigest()[:24]
        partial = target.with_name(f"{digest}.part{target.suffix}")
    size = _file_size(target)
    if not size:
        target.parent.mkdir(parents=True, exist_ok=True)
        if not is_hls and not direct_video:
            # Only direct videos with a matching checkpoint can survive a restart.
            partial.unlink(missing_ok=True)
    return target, partial, size


@asynccontextmanager
async def _buffered_output(path, mode, checkpoint=None):
    """Batch small network chunks into bounded writes to the file executor."""
    async with aiofiles.open(path, mode) as handle:
        pending = bytearray()

        async def persist(data):
            count = await handle.write(data)
            if checkpoint:
                if count != len(data):
                    raise OSError("Incomplete write to video partial")
                if checkpoint.record(data):
                    await handle.flush()
                    await _checkpoint_io(checkpoint.save)

        async def write(chunk):
            nonlocal pending
            if not pending and len(chunk) >= WRITE_BUFFER_BYTES:
                await persist(chunk)
                return
            pending.extend(chunk)
            if len(pending) >= WRITE_BUFFER_BYTES:
                data, pending = pending, bytearray()
                await persist(data)

        try:
            yield write
        finally:
            # A pause, stall or transport error must preserve the tail for Range.
            if pending:
                await persist(pending)
            if checkpoint:
                await handle.flush()
                await _checkpoint_io(checkpoint.save)


def _filename_limit(item):
    if isinstance(item, dict) and item.get("long_filename"):
        return MAX_MOVIE_FILENAME_LENGTH
    return MAX_FILENAME_LENGTH


def _item_filename(index, item):
    """Resolve the on-disk filename the downloader will use for one media item."""
    image_url = item if isinstance(item, str) else item.get("url") or ""
    media_type = "" if isinstance(item, str) else item.get("type", "")
    explicit_filename = None if isinstance(item, str) else item.get("filename")
    url_path = urllib.parse.unquote(urllib.parse.urlparse(image_url).path)
    url_name = Path(url_path).name
    if explicit_filename:
        filename = sanitize_filename(
            explicit_filename, fallback=f"{index + 1:03d}.bin", max_length=_filename_limit(item)
        )
    elif Path(url_name).suffix.lower() in KNOWN_EXTENSIONS:
        filename = sanitize_filename(url_name, fallback=f"{index + 1:03d}.bin")
    else:
        extension = "mp4" if media_type == "video" else "jpg"
        filename = f"{index + 1:03d}.{extension}"
    is_hls = media_type == "hls" or url_path.lower().endswith(".m3u8")
    if is_hls and Path(filename).suffix.lower() != ".mp4":
        filename = f"{Path(filename).stem}.mp4"
    return filename


def _is_video(item):
    # A converted GIF is an image even if its source was an MP4.
    return item.get("convert_to") != "gif" and (
        item.get("type") in {"hls", "video"}
        or Path(item["filename"]).suffix.lower() in VIDEO_EXTENSIONS
    )


def _assign_unique_filenames(items):
    """Pin an explicit, collision-free filename on every item of one task.

    Long titles are truncated to fit the filename budget, so unrelated items
    can sanitize down to the same name. Without this pass they would share one
    `.part` file, download over each other, and silently produce a single
    output file for several distinct media URLs.
    """
    taken_by_folder = {}
    for index, item in enumerate(items):
        folder = "" if isinstance(item, str) else item.get("folder", "")
        taken = taken_by_folder.setdefault(folder, set())
        resolved = unique_filename(_item_filename(index, item), taken, max_length=_filename_limit(item))
        taken.add(resolved.lower())
        if isinstance(item, str):
            items[index] = {"url": item, "filename": resolved}
        else:
            item["filename"] = resolved
    return items


def _task_snapshot(task_id):
    db = SessionLocal()
    try:
        task = db.query(DownloadTask).filter(DownloadTask.id == task_id).first()
        if not task:
            return None
        return {
            "id": task.id,
            "url": task.url,
            "title": task.title,
            "thumbnail": task.thumbnail,
            "status": task.status,
            "progress": task.progress,
            "details": task.details or "{}",
            "output_path": task.output_path,
        }
    finally:
        db.close()


def _save_preview(task_id, previous_title, fields, *, refresh_status=None):
    # The dispatcher may have started extraction or the user may have
    # removed the task while the network request was in flight.
    with SessionLocal() as db:
        query = db.query(DownloadTask).filter(
            DownloadTask.id == task_id,
            DownloadTask.status == (refresh_status or "pending"),
            DownloadTask.title == previous_title,
        )
        if refresh_status:
            # Existing tasks already have a cover and an output location.
            if not fields.get("title"):
                return
            fields = {"title": fields["title"]}
        else:
            query = query.filter(DownloadTask.output_path.is_(None), DownloadTask.thumbnail.is_(None))
        query.update({**fields, "updated_at": _utcnow()}, synchronize_session=False)
        db.commit()


def _update_task(task_id, **fields):
    db = SessionLocal()
    try:
        task = db.query(DownloadTask).filter(DownloadTask.id == task_id).first()
        if not task:
            return None
        for key, value in fields.items():
            setattr(task, key, value)
        task.updated_at = _utcnow()
        db.commit()
        return task.status
    finally:
        db.close()


def _set_statuses(task_ids, status, only_from):
    """Move each listed task to `status` if it is currently in `only_from`."""
    db = SessionLocal()
    try:
        tasks = (
            db.query(DownloadTask)
            .filter(DownloadTask.id.in_(list(task_ids)))
            .filter(DownloadTask.status.in_(list(only_from)))
            .all()
        )
        for task in tasks:
            task.status = status
            task.updated_at = _utcnow()
        db.commit()
    finally:
        db.close()


def _recover_interrupted_tasks():
    db = SessionLocal()
    try:
        tasks = (
            db.query(DownloadTask)
            .filter(DownloadTask.status.in_(["pending", "extracting", "downloading"]))
            .all()
        )
        recovered = []
        for task in tasks:
            task.status = "pending"
            if task.title == "Fetching metadata..." and not task.output_path:
                task.title = preview_label(task.url)
            task.updated_at = _utcnow()
            recovered.append((task.id, task.url))
        paused = db.query(DownloadTask.id, DownloadTask.url).filter(DownloadTask.status == "paused").all()
        db.commit()
        return recovered, paused
    finally:
        db.close()


class TaskLogger:
    def __init__(self, task_id):
        self.task_id = task_id
        self.path = PROJECT_ROOT / "task_logs" / f"{task_id}.log"
        self.queue = asyncio.Queue(maxsize=4096)
        self.worker = None
        self.dropped = 0

    async def start(self):
        await asyncio.to_thread(self.path.parent.mkdir, parents=True, exist_ok=True)
        self.worker = asyncio.create_task(self._run())

    def log(self, message):
        timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{timestamp}] {message}\n"
        if not message.startswith("SUCCESS:"):
            print(f"[Task {self.task_id}] {message}")
        try:
            self.queue.put_nowait(line)
        except asyncio.QueueFull:
            self.dropped += 1

    async def _run(self):
        async with aiofiles.open(self.path, "a", encoding="utf-8") as handle:
            dirty = False
            while True:
                try:
                    line = await asyncio.wait_for(self.queue.get(), timeout=1.0)
                except TimeoutError:
                    if dirty:
                        await handle.flush()
                        dirty = False
                    continue
                try:
                    if line is None:
                        if self.dropped:
                            await handle.write(f"[logger] Dropped {self.dropped} repetitive messages.\n")
                        await handle.flush()
                        return
                    await handle.write(line)
                    dirty = True
                finally:
                    self.queue.task_done()

    async def close(self):
        if not self.worker:
            return
        await self.queue.put(None)
        await self.worker


class DownloadManager:
    _instance = None

    @classmethod
    def get_instance(cls):
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    def __init__(self):
        self.queue = asyncio.Queue()
        self._pending_previews = OrderedDict()
        self._preview_tasks = {}
        self.plugin_manager = PluginManager()
        self.plugin_manager.load_plugins()
        self.cancelled_chapters = {}
        self._cancel_lock = threading.RLock()
        self._pending_before_start = []
        self._pending_lock = threading.RLock()
        self.loop = None
        self.dispatcher_task = None
        self.running_tasks = set()
        self.task_handles = {}
        self.task_item_limiters = {}
        self.video_task_limiters = {}
        self.video_host_semaphores = {}
        self._hls_borrowers = {}
        self.video_settings = {}
        self._video_writers = WeakValueDictionary()
        self.item_limit = 1
        self.task_events = {}
        self.cancelled_tasks = set()
        self._cancel_scopes = {}
        self.global_item_semaphore = None
        self.task_semaphore = None
        self.host_semaphores = {}
        self.host_limit = 1
        self.stall_timeout = STALL_TIMEOUT_SECONDS
        self.low_speed_window = LOW_SPEED_WINDOW_SECONDS
        self.low_speed_rate = LOW_SPEED_BYTES_PER_SECOND
        # A prioritized task runs outside the task limit while the dispatcher
        # holds every queued task back and the tasks it paused wait for it.
        self.priority_task_id = None
        self._priority_idle = asyncio.Event()
        self._priority_idle.set()
        self._priority_paused = set()
        self._launched_out_of_band = set()

    async def start(self):
        if self.dispatcher_task and not self.dispatcher_task.done():
            return
        self.loop = asyncio.get_running_loop()
        settings = get_settings()
        self.task_semaphore = ResizableLimiter(settings["max_concurrent_tasks"])
        self.global_item_semaphore = ResizableLimiter(settings["max_global_items"])
        self.item_limit = settings["max_concurrent_items"]
        self.host_limit = settings["max_concurrent_per_host"]
        self.host_semaphores = {}
        self.video_settings = settings
        self.video_host_semaphores = {}
        self.dispatcher_task = asyncio.create_task(self._dispatcher(), name="download-dispatcher")

        recovered, paused = await asyncio.to_thread(_recover_interrupted_tasks)
        with self._pending_lock:
            recovered.extend(self._pending_before_start)
            self._pending_before_start.clear()
        for item in recovered:
            self._enqueue_item(item)
        # Paused tasks are eligible for title repairs only. Never dispatch them.
        self._pending_previews.update(paused)
        self._start_previews()

    async def apply_runtime_settings(self, settings):
        running_loop = asyncio.get_running_loop()
        if self.loop and self.loop.is_running() and self.loop is not running_loop:
            future = asyncio.run_coroutine_threadsafe(
                self._apply_runtime_settings_local(settings), self.loop
            )
            return await asyncio.wrap_future(future)
        return await self._apply_runtime_settings_local(settings)

    async def _apply_runtime_settings_local(self, settings):
        self.item_limit = settings["max_concurrent_items"]
        self.host_limit = settings["max_concurrent_per_host"]
        self.video_settings = settings
        resize_operations = [
            resize_runtime_extraction_limit(settings["max_extract_concurrency"])
        ]
        if self.task_semaphore:
            resize_operations.append(
                self.task_semaphore.resize(settings["max_concurrent_tasks"])
            )
        if self.global_item_semaphore:
            resize_operations.append(
                self.global_item_semaphore.resize(settings["max_global_items"])
            )
        resize_operations.extend(
            limiter.resize(self.host_limit)
            for limiter in list(self.host_semaphores.values())
        )
        resize_operations.extend(
            limiter.resize(self.item_limit)
            for limiter in list(self.task_item_limiters.values())
        )
        resize_operations.extend(
            limiter.resize(settings["video_max_concurrent_per_host"])
            for limiter in list(self.video_host_semaphores.values())
        )
        resize_operations.extend(
            limiter.resize(settings["video_max_concurrent_items"])
            for limiter in list(self.video_task_limiters.values())
        )
        results = await asyncio.gather(*resize_operations)
        extraction = results[0]

        task_active = self.task_semaphore.active if self.task_semaphore else 0
        global_active = (
            self.global_item_semaphore.active if self.global_item_semaphore else 0
        )
        draining = (
            bool(self.task_semaphore and self.task_semaphore.draining)
            or bool(self.global_item_semaphore and self.global_item_semaphore.draining)
            or any(limiter.draining for limiter in self.host_semaphores.values())
            or any(limiter.draining for limiter in self.task_item_limiters.values())
            or any(limiter.draining for limiter in self.video_host_semaphores.values())
            or any(limiter.draining for limiter in self.video_task_limiters.values())
            or extraction["draining"]
        )
        return {
            "applied_live": True,
            "draining": draining,
            "active_tasks": task_active,
            "active_downloads": global_active,
            "active_extractions": extraction["active"],
        }

    async def stop(self):
        if self.dispatcher_task:
            self.dispatcher_task.cancel()
        self._pending_previews.clear()
        previews = list(self._preview_tasks.values())
        for task in previews:
            task.cancel()
        for task in list(self.running_tasks):
            task.cancel()
        await asyncio.gather(*self.running_tasks, *previews, return_exceptions=True)
        if self.dispatcher_task:
            await asyncio.gather(self.dispatcher_task, return_exceptions=True)
        self.running_tasks.clear()
        self.task_handles.clear()
        self.task_item_limiters.clear()
        self.video_task_limiters.clear()
        self.dispatcher_task = None

    def enqueue(self, task_id, url):
        item = (task_id, url)
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self._enqueue_item, item)
        else:
            with self._pending_lock:
                self._pending_before_start.append(item)

    def _enqueue_item(self, item):
        task_id, url = item
        self._forget_task(task_id)
        self.queue.put_nowait(item)
        if task_id not in self._preview_tasks:
            self._pending_previews[task_id] = url
            self._start_previews()

    def _start_previews(self):
        # Keep only a few active lookups even when restoring a large queue.
        while self._pending_previews and len(self._preview_tasks) < MAX_PREVIEWS:
            task_id, url = self._pending_previews.popitem(last=False)
            task = asyncio.create_task(self._preview(task_id, url))
            self._preview_tasks[task_id] = task
            task.add_done_callback(lambda _, key=task_id: self._preview_finished(key))

    def _preview_finished(self, task_id):
        self._preview_tasks.pop(task_id, None)
        self._start_previews()

    def _cancel_preview(self, task_id):
        self._pending_previews.pop(task_id, None)
        if task := self._preview_tasks.get(task_id):
            task.cancel()

    async def _preview(self, task_id, url):
        try:
            snapshot = await asyncio.to_thread(_task_snapshot, task_id)
            if not snapshot or snapshot["status"] not in {"pending", "paused"}:
                return
            extractor = self.plugin_manager.get_extractor(url)
            if not extractor:
                return
            refresh = extractor.needs_title_refresh(snapshot.get("title"))
            if not refresh and (
                snapshot["status"] != "pending"
                or snapshot.get("output_path") or snapshot.get("thumbnail")
                or snapshot.get("title") != preview_label(url)
            ):
                return
            async with asyncio.timeout(PREVIEW_TIMEOUT):
                fields = preview_fields(*await extractor.preview())
            if fields:
                await asyncio.to_thread(
                    _save_preview, task_id, snapshot["title"], fields,
                    refresh_status=snapshot["status"] if refresh else None,
                )
        except Exception as exc:
            # Previews never change status, retry counts, or download order.
            logging.getLogger(__name__).debug("Preview skipped for %s (%s)", task_id, type(exc).__name__)

    def _schedule_control(self, callback, *args):
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(callback, *args)

    def set_task_paused(self, task_id, paused):
        self._schedule_control(self._set_task_paused, task_id, paused)

    def _set_task_paused(self, task_id, paused):
        event = self.task_events.setdefault(task_id, asyncio.Event())
        if paused:
            event.clear()
        else:
            event.set()
        # A manual pause or resume overrides whatever prioritizing decided.
        self._priority_paused.discard(task_id)
        if paused and task_id == self.priority_task_id:
            self._release_priority()

    def is_task_paused(self, task_id):
        event = self.task_events.get(task_id)
        return event is not None and not event.is_set()

    async def prioritize_task(self, task_id):
        running_loop = asyncio.get_running_loop()
        if self.loop and self.loop.is_running() and self.loop is not running_loop:
            future = asyncio.run_coroutine_threadsafe(
                self._prioritize_task_local(task_id), self.loop
            )
            return await asyncio.wrap_future(future)
        return await self._prioritize_task_local(task_id)

    async def _prioritize_task_local(self, task_id):
        snapshot = await asyncio.to_thread(_task_snapshot, task_id)
        if not snapshot or snapshot["status"] not in {
            "pending",
            "extracting",
            "downloading",
            "paused",
        }:
            return False

        self.priority_task_id = task_id
        self._priority_idle.clear()
        self._priority_paused.discard(task_id)

        # Only runnable tasks are recorded, so a task the user paused by hand
        # stays paused once the prioritized task finishes.
        paused_now = []
        for other_id in list(self.task_handles):
            if other_id == task_id or self.is_task_paused(other_id):
                continue
            self.task_events.setdefault(other_id, asyncio.Event()).clear()
            self._priority_paused.add(other_id)
            paused_now.append(other_id)
        if paused_now:
            await asyncio.to_thread(
                _set_statuses, paused_now, "paused", only_from={"downloading"}
            )

        if task_id in self.task_handles:
            self.task_events.setdefault(task_id, asyncio.Event()).set()
            await asyncio.to_thread(
                _set_statuses, [task_id], "downloading", only_from={"paused"}
            )
        else:
            # Pending or paused-before-start: it is either waiting in the
            # queue or not queued at all, so start it directly and let the
            # dispatcher drop its queue entry when it reaches it.
            self._forget_task(task_id)
            await asyncio.to_thread(
                _set_statuses, [task_id], "pending", only_from={"paused"}
            )
            if snapshot["status"] == "pending":
                self._launched_out_of_band.add(task_id)
            self._launch(task_id, snapshot["url"], holds_slot=False)
        return True

    def _release_priority(self):
        self.priority_task_id = None
        self._priority_idle.set()
        resumed = list(self._priority_paused)
        self._priority_paused.clear()
        for other_id in resumed:
            event = self.task_events.get(other_id)
            if event is not None:
                event.set()
        if resumed:
            task = asyncio.create_task(
                asyncio.to_thread(
                    _set_statuses, resumed, "downloading", only_from={"paused"}
                )
            )
            self.running_tasks.add(task)
            task.add_done_callback(self.running_tasks.discard)

    def cancel_task(self, task_id):
        self._schedule_control(self._cancel_task, task_id)

    def _cancel_task(self, task_id):
        self._cancel_preview(task_id)
        self.cancelled_tasks.add(task_id)
        self.task_events.setdefault(task_id, asyncio.Event()).set()
        for scope in self._cancel_scopes.get(task_id, ()):
            if not scope.expired():
                scope.reschedule(0)

    @asynccontextmanager
    async def _interruptible(self, task_id):
        """Interrupt only async waits. Never abandon a thread that owns a file."""
        if self.is_task_cancelled(task_id):
            raise TransferInterrupted("Task cancelled")
        scopes = self._cancel_scopes.setdefault(task_id, set())
        scope = asyncio.timeout(None)
        scopes.add(scope)
        try:
            async with scope:
                yield
        except TimeoutError:
            if not scope.expired():
                raise
            raise TransferInterrupted("Task cancelled") from None
        finally:
            scopes.discard(scope)
            if not scopes:
                self._cancel_scopes.pop(task_id, None)

    async def cancel_task_and_wait(self, task_id, timeout=30):
        running_loop = asyncio.get_running_loop()
        if self.loop and self.loop.is_running() and self.loop is not running_loop:
            future = asyncio.run_coroutine_threadsafe(
                self._cancel_task_and_wait_local(task_id, timeout), self.loop
            )
            return await asyncio.wrap_future(future)
        return await self._cancel_task_and_wait_local(task_id, timeout)

    async def _cancel_task_and_wait_local(self, task_id, timeout):
        self._cancel_task(task_id)
        task = self.task_handles.get(task_id)
        if not task:
            return True
        done, _pending = await asyncio.wait({task}, timeout=max(0, timeout))
        return task in done

    async def wait_until_runnable(self, task_id):
        event = self.task_events.setdefault(task_id, asyncio.Event())
        if task_id not in self.cancelled_tasks and not event.is_set():
            snapshot = await asyncio.to_thread(_task_snapshot, task_id)
            if snapshot and snapshot["status"] != "paused":
                event.set()
        await event.wait()

    def is_task_cancelled(self, task_id):
        return task_id in self.cancelled_tasks

    def cancel_chapter(self, task_id, chapter_name):
        with self._cancel_lock:
            self.cancelled_chapters.setdefault(task_id, set()).add(chapter_name)

    def load_cancelled_chapters(self, task_id, chapters):
        with self._cancel_lock:
            self.cancelled_chapters.setdefault(task_id, set()).update(chapters)

    def get_cancelled_chapters(self, task_id):
        with self._cancel_lock:
            return set(self.cancelled_chapters.get(task_id, set()))

    def is_chapter_cancelled(self, task_id, chapter_name):
        with self._cancel_lock:
            return chapter_name in self.cancelled_chapters.get(task_id, set())

    def forget_task(self, task_id):
        with self._cancel_lock:
            self.cancelled_chapters.pop(task_id, None)
        self._schedule_control(self._forget_task, task_id)

    def _forget_task(self, task_id):
        self.task_events.pop(task_id, None)
        self.cancelled_tasks.discard(task_id)

    def clear_controls(self):
        with self._cancel_lock:
            self.cancelled_chapters.clear()
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self._clear_controls)

    def _clear_controls(self):
        self.cancelled_tasks.update(self.task_events)
        for event in self.task_events.values():
            event.set()

    def _hls_share(self, task_id, host):
        # Include tasks still extracting so a faster lookup can't reserve the
        # whole pool. Stable launch order assigns any remainder (6 / 4 => 2,2,1,1).
        capacity = min(host.limit, self.global_item_semaphore.limit)
        if task_id == self.priority_task_id or task_id not in self.task_handles:
            return capacity
        active = [
            key for key in self.task_handles
            if not self.is_task_paused(key) and not self.is_task_cancelled(key)
        ]
        if task_id not in active:
            return 1
        share, remainder = divmod(capacity, len(active))
        return max(1, share + (active.index(task_id) < remainder))

    def _request_hls_capacity(self, task_id, host):
        # A video that started alone can still own every slot. Ask only
        # oversized transfers on the saturated budget to yield their extras.
        if not self._hls_borrowers:
            return
        shared = self.global_item_semaphore
        global_full = shared.active >= shared.limit
        if not global_full and host.active < host.limit:
            return
        for signal, (owner, pool, slots) in self._hls_borrowers.items():
            if owner == task_id or (not global_full and pool is not host):
                continue
            if slots > self._hls_share(owner, pool):
                signal.set()

    @asynccontextmanager
    async def download_slot(
        self, url, task_id, *, video=False, hls=False, hls_limit=None, rebalance=None
    ):
        hostname = (urllib.parse.urlparse(url).hostname or "unknown").lower()
        hosts, limit = self.host_semaphores, self.host_limit
        if video and self.video_settings:
            hosts = self.video_host_semaphores
            limit = self.video_settings["video_max_concurrent_per_host"]
        host_semaphore = hosts.get(hostname)
        if host_semaphore is None:
            host_semaphore = hosts[hostname] = ResizableLimiter(limit)
        async with AsyncExitStack() as stack:
            async with self._interruptible(task_id):
                self._request_hls_capacity(task_id, host_semaphore)
                await stack.enter_async_context(host_semaphore)
                await stack.enter_async_context(self.global_item_semaphore)
            if not hls or not self.video_settings:
                yield min(limit, hls_limit) if hls_limit else limit
                return

            # yt-dlp owns its worker threads. Reserve spare slots up front and
            # never wait for another slot while holding the first one.
            budgets = [host_semaphore, self.global_item_semaphore]
            if task_id in self.video_task_limiters:
                budgets.append(self.video_task_limiters[task_id])
            fragments = 1
            target = min(self.video_settings["video_hls_fragments"], self._hls_share(task_id, host_semaphore))
            if hls_limit:
                target = min(hls_limit, target)
            while fragments < target:
                async with AsyncExitStack() as extra:
                    for budget in budgets:
                        if not await budget.try_acquire():
                            break
                        extra.push_async_callback(budget.release)
                    else:
                        stack.push_async_callback(extra.pop_all().aclose)
                        fragments += 1
                        continue
                break
            if rebalance is not None and fragments > 1:
                self._hls_borrowers[rebalance] = (task_id, host_semaphore, fragments)
                stack.callback(self._hls_borrowers.pop, rebalance)
            yield fragments

    async def _dispatcher(self):
        print("Download dispatcher started.")
        while True:
            task_id, url = await self.queue.get()
            if task_id in self._launched_out_of_band or task_id in self.task_handles:
                # Already started by prioritizing, or still running.
                self._launched_out_of_band.discard(task_id)
                self.queue.task_done()
                continue
            while True:
                await self._priority_idle.wait()
                await self.task_semaphore.acquire()
                if self._priority_idle.is_set():
                    break
                # A task was prioritized while this one waited for a slot.
                await self.task_semaphore.release()
            if task_id in self._launched_out_of_band or task_id in self.task_handles:
                self._launched_out_of_band.discard(task_id)
                await self.task_semaphore.release()
                self.queue.task_done()
                continue
            self._launch(task_id, url, holds_slot=True)

    def _launch(self, task_id, url, holds_slot):
        self._cancel_preview(task_id)
        task = asyncio.create_task(self._run_queued_task(task_id, url, holds_slot))
        self.running_tasks.add(task)
        self.task_handles[task_id] = task
        task.add_done_callback(
            lambda completed, current_id=task_id: self._task_finished(
                current_id, completed
            )
        )

    def _task_finished(self, task_id, task):
        self.running_tasks.discard(task)
        if self.task_handles.get(task_id) is task:
            self.task_handles.pop(task_id, None)
        self._priority_paused.discard(task_id)
        if task_id == self.priority_task_id:
            self._release_priority()

    async def _run_queued_task(self, task_id, url, holds_slot=True):
        try:
            # The pipeline asks for an automatic retry by returning True. The
            # retry runs here while the task still holds its slot, so it starts
            # right away instead of behind everything waiting in the queue.
            while await self._process_single_task(task_id, url):
                if task_id != self.priority_task_id:
                    # Like a queued task, hold back while another one is
                    # prioritized.
                    async with self._interruptible(task_id):
                        await self._priority_idle.wait()
        except TransferInterrupted:
            return
        finally:
            if holds_slot:
                await self.task_semaphore.release()
                self.queue.task_done()

    async def _extract_metadata(self, task_id, extractor, sessions, timeout, logger):
        """Keep the successful session for media requests. Retry only the lookup."""
        async def lookup():
            session = await sessions.enter_async_context(AsyncSession(impersonate="chrome", timeout=timeout))
            items = await extractor.extract(session)
            if not isinstance(items, list):
                items = list(items or [])
            if not items:
                raise RuntimeError("Plugin ran successfully but returned no media items")
            return session, items

        try:
            return await lookup()
        except (TransferInterrupted, InvalidVideoURL):
            raise
        except Exception as exc:
            if not getattr(extractor, "retry_metadata", False):
                raise
            if isinstance(exc, SourceUnavailable) and not exc.retryable:
                raise
            logger.log(
                f"WARN: Video metadata lookup failed ({type(exc).__name__}). "
                f"Retrying in {METADATA_RETRY_DELAY}s (attempt 2 of 2)."
            )

        await sessions.aclose()
        await asyncio.sleep(METADATA_RETRY_DELAY)
        await self.task_events[task_id].wait()
        if self.is_task_cancelled(task_id):
            raise TransferInterrupted("Task cancelled")
        return await lookup()

    async def _process_single_task(self, task_id, url):
        logger = TaskLogger(task_id)
        await logger.start()
        pipeline_started = time.monotonic()
        try:
            logger.log(f"Initialized processing for URL: {url}")
            snapshot = await asyncio.to_thread(_task_snapshot, task_id)
            if (
                self.is_task_cancelled(task_id)
                or not snapshot
                or snapshot["status"] in {"deleted", "cancelled"}
            ):
                logger.log("Task was deleted while waiting in the queue. Skipping.")
                return

            try:
                existing_details = json.loads(snapshot["details"] or "{}")
            except (TypeError, json.JSONDecodeError):
                existing_details = {}
            cancelled = existing_details.get("_cancelled", [])
            self.load_cancelled_chapters(task_id, cancelled)
            # Counts the automatic retries this task has used; a manual
            # restart resets the details and with them this count.
            try:
                auto_retries = int(existing_details.get("_auto_retries", 0))
            except (TypeError, ValueError):
                auto_retries = 0

            event = self.task_events.setdefault(task_id, asyncio.Event())
            event.set()

            await asyncio.to_thread(
                _update_task,
                task_id,
                status="extracting",
                progress=0.0,
                details=json.dumps(
                    {
                        "_cancelled": sorted(self.get_cancelled_chapters(task_id)),
                        "_auto_retries": auto_retries,
                        "_meta": {"phase": "extracting", "completed": 0, "total": 0},
                    }
                ),
            )
            logger.log("Starting plugin extraction...")

            extraction_started = time.monotonic()
            extraction_write_lock = asyncio.Lock()
            last_extraction_write = 0.0

            async def extraction_progress(payload):
                nonlocal last_extraction_write
                now = time.monotonic()
                is_final = payload.get("total") and payload.get("completed") == payload.get("total")
                if not is_final and now - last_extraction_write < 0.5:
                    return
                async with extraction_write_lock:
                    now = time.monotonic()
                    if not is_final and now - last_extraction_write < 0.5:
                        return
                    last_extraction_write = now
                    details = {
                        "_cancelled": sorted(self.get_cancelled_chapters(task_id)),
                        "_auto_retries": auto_retries,
                        "_meta": {**payload, "phase": "extracting"},
                    }
                    # Long extractions can already know the cover before
                    # finishing their chapter or player checks.
                    fields = preview_fields(extractor.title, getattr(extractor, "thumbnail", None))
                    if fields.get("title") == "Unknown Album":
                        fields.pop("title")
                    await asyncio.to_thread(
                        _update_task,
                        task_id,
                        details=json.dumps(details),
                        **fields,
                    )

            extractor = self.plugin_manager.get_extractor(url, progress_callback=extraction_progress)
            if not extractor:
                raise RuntimeError(f"No supported plugin found for {url}")
            if snapshot.get("title") and snapshot["title"] != preview_label(url):
                extractor.preview_title = snapshot["title"]
            extractor.retry_index = auto_retries
            logger.log(f"Matched plugin: {extractor.__class__.__name__}")

            timeout = get_settings()["request_timeout_seconds"]
            async with AsyncExitStack() as sessions:
                try:
                    async with self._interruptible(task_id):
                        session, extracted_urls = await self._extract_metadata(
                            task_id, extractor, sessions, timeout, logger
                        )
                except TransferInterrupted:
                    logger.log("Task cancelled during extraction.")
                    return
                except SourceUnavailable as exc:
                    logger.log(f"Source unavailable: {exc}")
                    if exc.detail:
                        logger.log(exc.detail)
                    snapshot = await asyncio.to_thread(_task_snapshot, task_id)
                    if (
                        not self.is_task_cancelled(task_id)
                        and snapshot
                        and snapshot["status"] not in {"deleted", "cancelled"}
                    ):
                        await asyncio.to_thread(
                            _update_task,
                            task_id,
                            title=extractor.title,
                            status="failed",
                            details=json.dumps({
                                "_cancelled": sorted(self.get_cancelled_chapters(task_id)),
                                "_auto_retries": auto_retries,
                                "_meta": {
                                    "phase": "unavailable",
                                    "message": str(exc),
                                    "total_time_seconds": int(time.monotonic() - pipeline_started),
                                },
                            }),
                        )
                    return
                extraction_seconds = time.monotonic() - extraction_started
                logger.log(
                    f"Extraction finished in {extraction_seconds:.2f}s. Title: {extractor.title}"
                )

                snapshot = await asyncio.to_thread(_task_snapshot, task_id)
                if self.is_task_cancelled(task_id) or not snapshot or snapshot["status"] in {"deleted", "cancelled"}:
                    logger.log("Task was deleted during extraction. Aborting before download.")
                    return
                for item in extracted_urls:
                    if isinstance(item, dict) and item.get("folder"):
                        item["folder"] = sanitize_component(
                            item["folder"], fallback="Media", max_length=175
                        )
                _assign_unique_filenames(extracted_urls)

                total = len(extracted_urls)
                progress_details = {
                    "_cancelled": sorted(self.get_cancelled_chapters(task_id)),
                    "_auto_retries": auto_retries,
                    "_meta": {
                        "phase": "downloading",
                        "extraction_seconds": int(extraction_seconds),
                    },
                }
                for item in extracted_urls:
                    folder_name = item.get("folder") or "Media"
                    if self.is_chapter_cancelled(task_id, folder_name):
                        continue
                    progress_details.setdefault(
                        folder_name, {"total": 0, "done": 0, "failed": 0, "size_bytes": 0}
                    )["total"] += 1

                # Keep mixed albums together, including their videos and chapters.
                settings = get_settings()
                video_only = all(_is_video(item) for item in extracted_urls)
                output_path = task_output_path(
                    settings["video_download_dir" if video_only else "image_download_dir"],
                    extractor.title,
                    flat_directory=getattr(extractor, "flat_directory", False),
                )
                await asyncio.to_thread(output_path.mkdir, parents=True, exist_ok=True)
                await asyncio.to_thread(
                    _update_task,
                    task_id,
                    # Another task may have been prioritized during extraction.
                    status="paused" if self.is_task_paused(task_id) else "downloading",
                    title=extractor.title,
                    thumbnail=getattr(extractor, "thumbnail", None) or snapshot["thumbnail"],
                    output_path=str(output_path),
                    details=json.dumps(progress_details),
                )

                logger.log(f"Extracted {total} files. Target directory: {output_path}")
                item_limiter = ResizableLimiter(self.item_limit)
                self.task_item_limiters[task_id] = item_limiter
                video_limiter = ResizableLimiter(
                    (self.video_settings or settings)["video_max_concurrent_items"]
                )
                self.video_task_limiters[task_id] = video_limiter
                worker_count = min(total, 50)
                logger.log(
                    f"Starting {worker_count} queue workers "
                    f"({item_limiter.limit} image slots, {video_limiter.limit} video slots, "
                    f"{self.global_item_semaphore.limit} shared globally)."
                )

                state_lock = asyncio.Lock()
                state = {
                    "processed": 0,
                    "failed": 0,
                    "successful": 0,
                    "size_bytes": 0,
                    "transferred": 0,
                }
                # Bytes received so far for each item still downloading, so a
                # task holding one large video reports progress before it ends.
                in_flight = {}
                download_started = time.monotonic()
                finished = asyncio.Event()
                work_queue = asyncio.Queue(maxsize=max(2, worker_count * 2))

                async def record_result(index, folder_name, result, file_size):
                    async with state_lock:
                        in_flight.pop(index, None)
                        state["processed"] += 1
                        if result in {"success", "skipped"}:
                            state["successful"] += 1
                            if folder_name in progress_details:
                                progress_details[folder_name]["done"] += 1
                                progress_details[folder_name]["size_bytes"] += file_size
                            state["size_bytes"] += file_size
                        elif result == "failed":
                            state["failed"] += 1
                            if folder_name in progress_details:
                                progress_details[folder_name]["failed"] += 1

                async def producer():
                    for index, item in enumerate(extracted_urls):
                        if self.is_task_cancelled(task_id):
                            break
                        await work_queue.put((index, item))
                    for _ in range(worker_count):
                        await work_queue.put(None)

                async def worker():
                    while True:
                        entry = await work_queue.get()
                        try:
                            if entry is None:
                                return
                            index, item = entry
                            folder = "" if isinstance(item, str) else item.get("folder", "")
                            folder_name = folder or "Media"
                            try:
                                limiter = video_limiter if _is_video(item) else item_limiter
                                async with limiter:
                                    result, file_size = await self._download_item(
                                        session,
                                        task_id,
                                        url,
                                        output_path,
                                        index,
                                        item,
                                        logger,
                                        on_progress=_ByteReporter(index, in_flight, state),
                                    )
                            except Exception as exc:
                                logger.log(f"ERROR: Worker failed for item {index + 1}: {exc}")
                                result, file_size = "failed", 0
                            await record_result(index, folder_name, result, file_size)
                        finally:
                            work_queue.task_done()

                async def progress_updater():
                    speed = 0.0
                    last_transferred = 0
                    last_tick = time.monotonic()
                    while not finished.is_set():
                        try:
                            await asyncio.wait_for(finished.wait(), timeout=PROGRESS_INTERVAL_SECONDS)
                            return
                        except TimeoutError:
                            pass
                        cancelled_now = self.get_cancelled_chapters(task_id)
                        async with state_lock:
                            for chapter in cancelled_now:
                                progress_details.pop(chapter, None)
                            progress_details["_cancelled"] = sorted(cancelled_now)
                            now = time.monotonic()
                            elapsed = now - download_started
                            # Items still in flight count by the fraction of
                            # their bytes received, when the size is known.
                            partial = sum(
                                min(1.0, received / expected)
                                for received, expected in in_flight.values()
                                if expected
                            )
                            units = state["processed"] + partial
                            rate = units / elapsed if elapsed else 0
                            remaining = max(0.0, total - units)
                            tick = now - last_tick
                            if tick > 0:
                                sample = (state["transferred"] - last_transferred) / tick
                                speed = sample if not speed else 0.7 * speed + 0.3 * sample
                            last_transferred = state["transferred"]
                            last_tick = now
                            eta = remaining / rate if rate else 0
                            if total == 1 and 0 in in_flight:
                                received, expected = in_flight[0]
                                if expected:
                                    eta = max(0, expected - received) / speed if speed else 0
                            progress_details["_meta"] = {
                                "phase": "downloading",
                                "eta_seconds": int(eta),
                                "elapsed_seconds": int(elapsed),
                                "extraction_seconds": int(extraction_seconds),
                                "failed_items": state["failed"],
                                "downloaded_bytes": state["size_bytes"] + sum(n for n, _ in in_flight.values()),
                                "speed_bps": int(speed),
                            }
                            if total == 1 and video_only:
                                progress_details["_meta"].update(
                                    total_bytes=in_flight.get(0, (0, None))[1],
                                    video_mode=state.get("video_mode"),
                                    video_slots=state.get("video_slots"),
                                    restored_bytes=state.get("restored_bytes", 0),
                                )
                            details_json = json.dumps(progress_details)
                            progress = float(min(99, int((units / total) * 100)))
                        status = await asyncio.to_thread(
                            _update_task,
                            task_id,
                            progress=progress,
                            details=details_json,
                        )
                        if status in {"deleted", "cancelled"}:
                            self._cancel_task(task_id)
                            return

                async with asyncio.TaskGroup() as pipeline:
                    pipeline.create_task(progress_updater())
                    for _ in range(worker_count):
                        pipeline.create_task(worker())
                    await producer()
                    await work_queue.join()
                    finished.set()

                snapshot = await asyncio.to_thread(_task_snapshot, task_id)
                if (
                    self.is_task_cancelled(task_id)
                    or not snapshot
                    or snapshot["status"] in {"deleted", "cancelled"}
                ):
                    logger.log("Task was cancelled or deleted during download.")
                    return

                extraction_errors = list(getattr(extractor, "extraction_errors", []))
                final_status = (
                    "completed_with_errors"
                    if state["failed"] or extraction_errors
                    else "completed"
                )
                cancelled_now = self.get_cancelled_chapters(task_id)
                if (
                    final_status == "completed_with_errors"
                    and auto_retries < MAX_AUTO_RETRIES
                ):
                    # Files that already downloaded are skipped on the next
                    # pass, so it only repeats what failed.
                    logger.log(
                        f"Finished with {state['failed']} failed items and "
                        f"{len(extraction_errors)} extraction errors. "
                        f"Retrying automatically (attempt {auto_retries + 1} "
                        f"of {MAX_AUTO_RETRIES})..."
                    )
                    await asyncio.to_thread(
                        _update_task,
                        task_id,
                        status="pending",
                        progress=0.0,
                        details=json.dumps(
                            {
                                "_cancelled": sorted(cancelled_now),
                                "_auto_retries": auto_retries + 1,
                            }
                        ),
                    )
                    return True
                for chapter in cancelled_now:
                    progress_details.pop(chapter, None)
                progress_details["_cancelled"] = sorted(cancelled_now)
                progress_details["_meta"] = {
                    "phase": "completed",
                    "total_time_seconds": int(time.monotonic() - pipeline_started),
                    "extraction_seconds": int(extraction_seconds),
                    "download_seconds": int(time.monotonic() - download_started),
                    "failed_items": state["failed"],
                    "extraction_errors": len(extraction_errors),
                }
                await asyncio.to_thread(
                    _update_task,
                    task_id,
                    status=final_status,
                    progress=100.0,
                    details=json.dumps(progress_details),
                )
                logger.log(
                    f"Task finished with status {final_status}: "
                    f"{state['successful']} successful, {state['failed']} failed."
                )
        except asyncio.CancelledError:
            logger.log("Task cancelled during application shutdown.")
            raise
        except Exception as exc:
            logger.log(f"CRITICAL ERROR: Pipeline crashed: {exc}")
            snapshot = await asyncio.to_thread(_task_snapshot, task_id)
            if snapshot and snapshot["status"] not in {"deleted", "cancelled"}:
                try:
                    details = json.loads(snapshot["details"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    details = {}
                details["_meta"] = {
                    "phase": "error",
                    "message": str(exc),
                    "total_time_seconds": int(time.monotonic() - pipeline_started),
                }
                await asyncio.to_thread(
                    _update_task,
                    task_id,
                    status="error",
                    details=json.dumps(details),
                )
        finally:
            self.task_item_limiters.pop(task_id, None)
            self.video_task_limiters.pop(task_id, None)
            self._forget_task(task_id)
            await logger.close()

    async def _download_item(
        self, session, task_id, task_url, output_path, index, item, logger, on_progress=None
    ):
        # Different tasks can resolve to the same flat movie filename. Serialize
        # the entire mirror sequence so only one writer can own the partial.
        fields = item if isinstance(item, dict) else {}
        filename = fields.get("filename") or _item_filename(index, item)
        async with AsyncExitStack() as stack:
            if _is_video({**fields, "filename": filename}):
                key = await asyncio.to_thread(
                    resolve_within, output_path, fields.get("folder") or "", _item_filename(index, item)
                )
                lock = self._video_writers.setdefault(key, asyncio.Lock())
                try:
                    async with self._interruptible(task_id):
                        while True:
                            if lock.locked() and task_id == self.priority_task_id:
                                # Prioritizing a duplicate may have paused its
                                # own prerequisite, the current file writer.
                                logger.log("Waiting for the existing video download. Releasing priority.")
                                self._release_priority()
                            try:
                                async with asyncio.timeout(0.5):
                                    await stack.enter_async_context(lock)
                                break
                            except TimeoutError:
                                continue
                except TransferInterrupted:
                    return "cancelled", 0
            return await self._download_sources(
                session, task_id, task_url, output_path, index, item, logger, on_progress
            )

    async def _download_sources(
        self, session, task_id, task_url, output_path, index, item, logger, on_progress=None
    ):
        if not isinstance(item, dict) or "alternatives" not in item:
            return await self._download_single(
                session, task_id, task_url, output_path, index, item, logger, on_progress
            )

        # Each source can use a different encode or segment layout. Keep the
        # destination fixed but never reuse the previous source's partial data.
        mirrors = [item, *item["alternatives"]]
        for mirror in mirrors:
            if "sample_bps" not in mirror:
                continue
            rate = mirror.get("sample_bps")
            speed = f"{rate / 1024:.1f} KiB/s" if rate else "unmeasured"
            if mirror.get("fallback_only"):
                speed += " (fallback only)"
            logger.log(f"Sample: {mirror['source']} {mirror['height']}p, {speed}")
        for position, mirror in enumerate(mirrors):
            if self.is_task_cancelled(task_id):
                return "cancelled", 0
            candidate = {
                **mirror, "filename": item["filename"], "long_filename": item.get("long_filename"),
            }
            has_backup = position + 1 < len(mirrors)
            logger.log(f"Trying {mirror['source']} at {mirror['height']}p.")
            if position and on_progress:
                on_progress(0, None)
            try:
                result = await self._download_single(
                    session, task_id, task_url, output_path, index, candidate, logger,
                    on_progress, has_backup=has_backup,
                    switch_on_slow=has_backup and not mirrors[position + 1].get("fallback_only"),
                )
            except SlowMirror as exc:
                logger.log(f"WARN: {mirror['source']} too slow ({exc}).")
                result = "failed", 0
            if result[0] != "failed" or not has_backup:
                return result
            logger.log(f"Switching to {mirrors[position + 1]['source']} from the beginning.")

    @asynccontextmanager
    async def _media_stream(self, session, task_id, url, headers, timeout, interrupted, *, video):
        async with self.download_slot(url, task_id, video=video), AsyncExitStack() as streams:
            if interrupted():
                raise TransferInterrupted("before media request")
            async with self._interruptible(task_id):
                response = await streams.enter_async_context(open_stream(
                    session, "GET", url, headers=headers, timeout=timeout, allow_redirects=True,
                ))
            yield response

    async def _download_ranges(
        self, session, task_id, url, headers, timeout, part_path, plan, window,
        interrupted, on_progress, switch_on_slow, attempt, checkpoint,
    ):
        offset = await asyncio.to_thread(_file_size, part_path)
        if offset != checkpoint.offset:
            raise RangeUnsupported("partial length changed")
        received = offset
        watch = MirrorWatch() if switch_on_slow else None
        if on_progress:
            on_progress(offset, plan.total)

        async def read_range(start, stop, data):
            nonlocal received
            request_headers = {
                **headers, "Range": f"bytes={start}-{stop - 1}", "If-Range": plan.validator,
            }
            async with self._media_stream(
                session, task_id, url, request_headers, timeout, interrupted, video=True
            ) as response:
                if response.status_code in RETRYABLE_STATUSES:
                    window.back_off(throttled=response.status_code in {429, 503})
                if response.status_code in {401, 403, 404, 410} and checkpoint.offset > ranges.PROBE_BYTES:
                    raise ExpiredSource(f"HTTP {response.status_code} during range download")
                _check_retryable(response, attempt, part_path.name)
                plan.validate(response, start, stop)
                remaining = stop - start
                async for chunk in _watched_chunks(
                    response, self.stall_timeout, self.low_speed_window,
                    self.low_speed_rate, interrupted=interrupted,
                ):
                    if interrupted():
                        raise TransferInterrupted("during video range")
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise RangeUnsupported("oversized range")
                    data.extend(chunk)
                    received += len(chunk)
                    if watch:
                        watch.check(received, received / plan.total, time.monotonic())
                    if on_progress:
                        on_progress(received, plan.total)

        async def fetch(start, stop):
            # Salvage one interrupted block without discarding sibling work.
            if isinstance(on_progress, _ByteReporter):
                on_progress.video("ranges", window.limit)
            data = bytearray()
            try:
                await read_range(start, stop, data)
            except (RequestException, TimeoutError, StalledTransfer):
                if len(data) == stop - start:
                    raise
            if len(data) < stop - start:
                window.back_off()
                if not data:
                    async with self._interruptible(task_id):
                        await asyncio.sleep(0.25)
                await read_range(start + len(data), stop, data)
            if len(data) != stop - start:
                raise RuntimeError(f"retry:{2**attempt}:Incomplete video range")
            return data

        async with _buffered_output(part_path, "ab", checkpoint) as write:
            await plan.download(
                offset, window, self._video_limiter(task_id), fetch, write
            )
        if await asyncio.to_thread(_file_size, part_path) != plan.total:
            raise RangeUnsupported("unexpected assembled size")

    def _video_limiter(self, task_id):
        if self.video_settings:
            return self.video_task_limiters.get(task_id)
        return self.task_item_limiters.get(task_id)

    async def _download_hls_item(
        self, task_id, url, headers, file_path, height, interrupted, on_progress, switch_on_slow, logger,
    ):
        # Keep yt-dlp's fragment journal for pauses and same-source recovery. Never
        # reuse a playlist's fragment numbers for a different rendition.
        with tempfile.TemporaryDirectory(prefix=".uud-", dir=file_path.parent) as work:
            staged = Path(work) / "video.mp4"
            hls_limit = None
            while True:
                stopped = threading.Event()
                rebalance = threading.Event()

                def check_cancelled():
                    if stopped.is_set() or interrupted():
                        stopped.set()
                        raise TransferInterrupted("HLS transfer interrupted")
                    if rebalance.is_set():
                        raise _RebalanceHls()

                options = {"check_cancelled": check_cancelled}
                if height:
                    options["height"] = height
                if on_progress or switch_on_slow:
                    watch = MirrorWatch() if switch_on_slow else None
                    options["progress_hook"] = _hls_progress_hook(on_progress, watch, logger)
                try:
                    async with self.download_slot(
                        url, task_id, video=True, hls=True, hls_limit=hls_limit, rebalance=rebalance
                    ) as fragments:
                        check_cancelled()
                        if isinstance(on_progress, _ByteReporter):
                            on_progress.video("hls", fragments)
                        transfer = asyncio.create_task(asyncio.to_thread(
                            MediaProcessor.download_video, url, str(staged), headers, fragments, **options
                        ))
                        try:
                            await asyncio.shield(transfer)
                        except asyncio.CancelledError:
                            # A thread can still own open fragment files on Windows.
                            stopped.set()
                            await asyncio.gather(transfer, return_exceptions=True)
                            raise
                    if interrupted():
                        raise TransferInterrupted("HLS transfer interrupted")
                except _RebalanceHls:
                    # The old workers have closed their files. Reuse the same
                    # staging directory and journal without spending a retry.
                    logger.log("Sharing HLS slots with another task. Resuming from the fragment journal.")
                    await self.wait_until_runnable(task_id)
                    continue
                except HlsRequestError as exc:
                    # Reopen the same playlist once, giving the CDN a break
                    # and returning the reserved slots during the cooldown.
                    if hls_limit or not exc.can_resume:
                        raise
                    hls_limit = max(1, fragments // 2)
                    delay = max(HLS_RESUME_DELAY, exc.delay)
                    logger.log(
                        f"WARN: {exc}. Resuming this source in {delay:g}s with "
                        f"up to {hls_limit} connection(s), keeping completed fragments."
                    )
                    async with self._interruptible(task_id):
                        await asyncio.sleep(delay)
                    await self.wait_until_runnable(task_id)
                    continue
                except TransferInterrupted:
                    if not self.is_task_paused(task_id) or self.is_task_cancelled(task_id):
                        raise
                    logger.log(f"PAUSED: {file_path.name} (HLS fragments retained)")
                    await self.wait_until_runnable(task_id)
                    continue
                size = await asyncio.to_thread(_file_size, staged)
                if not size:
                    raise RuntimeError("HLS download did not produce a complete video")
                await asyncio.to_thread(os.replace, staged, file_path)
                logger.log(f"SUCCESS: Downloaded {file_path.name} ({size} bytes)")
                return "success", size

    async def _download_single(
        self,
        session,
        task_id,
        task_url,
        output_path,
        index,
        item,
        logger,
        on_progress=None,
        *,
        has_backup=False,
        switch_on_slow=False,
    ):
        await self.wait_until_runnable(task_id)
        if self.is_task_cancelled(task_id):
            return "cancelled", 0

        image_url = item if isinstance(item, str) else item.get("url")
        if not image_url or urllib.parse.urlparse(image_url).scheme not in {"http", "https"}:
            logger.log(f"ERROR: Item {index + 1} has an invalid media URL")
            return "failed", 0

        subfolder = "" if isinstance(item, str) else item.get("folder", "")
        folder_name = subfolder or "Media"
        if self.is_chapter_cancelled(task_id, folder_name):
            return "cancelled", 0

        media_type = "" if isinstance(item, str) else item.get("type", "")
        convert_to = "" if isinstance(item, str) else item.get("convert_to", "")
        fallback_url = None if isinstance(item, str) else item.get("fallback_url")
        url_path = urllib.parse.unquote(urllib.parse.urlparse(image_url).path)
        filename = _item_filename(index, item)
        is_hls = media_type == "hls" or url_path.lower().endswith(".m3u8")
        direct_video = not is_hls and not convert_to and (
            media_type == "video" or Path(filename).suffix.lower() in VIDEO_EXTENSIONS
        )

        file_path, part_path, size = await asyncio.to_thread(
            _prepare_destination, output_path, subfolder, filename, is_hls, direct_video
        )
        if size:
            logger.log(f"SKIPPED: {filename} already exists")
            return "skipped", size

        referer = item.get("referer") if isinstance(item, dict) else None
        headers = {"Referer": referer or task_url}
        if is_hls and isinstance(item, dict):
            headers = hls_headers(referer or task_url, item.get("player_headers"))
        timeout = get_settings()["request_timeout_seconds"]

        def interrupted():
            return (
                self.is_task_paused(task_id) or self.is_task_cancelled(task_id)
                or self.is_chapter_cancelled(task_id, folder_name)
            )

        connections = 1
        plan = None
        checkpoint = None
        if direct_video:
            source = item.get("source") if isinstance(item, dict) else None
            checkpoint = VideoCheckpoint(part_path, task_url, image_url, source)
            await asyncio.to_thread(checkpoint.prepare)
            item_limiter = self._video_limiter(task_id)
            if not item_limiter or item_limiter.active < item_limiter.limit:
                connections = min(
                    self.video_settings.get("video_range_connections", ranges.MAX_CONNECTIONS),
                    self.video_settings.get("video_max_concurrent_per_host", self.host_limit),
                    getattr(self.global_item_semaphore, "limit", 1),
                    item_limiter.limit if item_limiter else ranges.MAX_CONNECTIONS,
                )
            headers["Accept-Encoding"] = "identity"

        async def discard_partial():
            if checkpoint:
                await asyncio.to_thread(checkpoint.discard)
            elif not is_hls:
                await asyncio.to_thread(part_path.unlink, missing_ok=True)

        attempt = 0
        free_reconnects = 0
        first_request = True
        while attempt < 3:
            if self.is_task_cancelled(task_id) or self.is_chapter_cancelled(
                task_id, folder_name
            ):
                await discard_partial()
                return "cancelled", 0
            try:
                if is_hls:
                    return await self._download_hls_item(
                        task_id, image_url, headers, file_path,
                        item.get("height") if isinstance(item, dict) else None,
                        interrupted, on_progress, switch_on_slow, logger,
                    )

                if plan:
                    await self._download_ranges(
                        session, task_id, image_url, headers, timeout, part_path, plan,
                        window, interrupted, on_progress, switch_on_slow, attempt, checkpoint,
                    )
                    if interrupted():
                        raise TransferInterrupted("after video ranges")
                    await asyncio.to_thread(os.replace, part_path, file_path)
                    try:
                        await asyncio.to_thread(checkpoint.clear)
                    except OSError:
                        logger.log(f"WARN: Could not remove the resume record for {filename}.")
                    logger.log(f"SUCCESS: Downloaded {filename} ({plan.total} bytes)")
                    return "success", plan.total

                request_headers = dict(headers)
                if direct_video and isinstance(on_progress, _ByteReporter):
                    on_progress.video("direct", 1)
                restoring = bool(checkpoint and checkpoint.pending)
                probe = restoring or (first_request and connections > 1)
                serial_video = direct_video and first_request and not probe
                resume_from = 0 if first_request or restoring else await asyncio.to_thread(_file_size, part_path)
                first_request = False
                if probe:
                    request_headers["Range"] = f"bytes=0-{ranges.PROBE_BYTES - 1}"
                elif resume_from:
                    request_headers["Range"] = f"bytes={resume_from}-"

                async with self._media_stream(
                    session, task_id, image_url, request_headers, timeout, interrupted, video=direct_video
                ) as response:
                    if response.status_code == 416 and resume_from:
                        await asyncio.to_thread(part_path.unlink, missing_ok=True)
                        raise RuntimeError(
                            f"retry:0:Server rejected resume for {filename}"
                        )
                    _check_retryable(response, attempt, filename)
                    if restoring and response.status_code in {401, 403, 404, 410}:
                        raise ExpiredSource(f"HTTP {response.status_code} during resume")
                    if probe and response.status_code not in {200, 206}:
                        raise RangeUnsupported(f"HTTP {response.status_code} for initial range")
                    if response.status_code not in {200, 206}:
                        await asyncio.to_thread(part_path.unlink, missing_ok=True)
                        logger.log(f"ERROR: HTTP {response.status_code} while downloading {filename}")
                        return "failed", 0
                    initial_size = resume_from if response.status_code == 206 else 0
                    write_mode = "ab" if initial_size else "wb"
                    if probe and response.status_code == 206:
                        candidate = VideoRanges.from_probe(response)
                        if candidate:
                            head = bytearray()
                            if restoring:
                                async for chunk in _watched_chunks(
                                    response, self.stall_timeout, self.low_speed_window,
                                    self.low_speed_rate, interrupted=interrupted,
                                ):
                                    if len(head) + len(chunk) > ranges.PROBE_BYTES:
                                        raise RangeUnsupported("oversized resume probe")
                                    head.extend(chunk)
                                if len(head) != ranges.PROBE_BYTES:
                                    raise RuntimeError("Incomplete resume probe")
                            verified = await _checkpoint_io(checkpoint.begin, candidate, interrupted, head)
                            if verified is None:
                                raise TransferInterrupted("during video verification")
                            plan = candidate
                            window = ranges.RangeWindow(
                                connections if plan.total >= ranges.MIN_VIDEO_BYTES else 1
                            )
                            if verified:
                                if isinstance(on_progress, _ByteReporter):
                                    on_progress.restore(verified, plan.total)
                                logger.log(f"RESUMING: {filename} from {verified} verified bytes")
                                continue
                            if restoring:
                                logger.log(f"Resume checks failed for {filename}. Starting from fresh bytes.")
                                async with _buffered_output(part_path, "wb", checkpoint) as write:
                                    await write(head)
                                continue
                    if restoring and not plan:
                        await discard_partial()
                    if plan:
                        expected_size = ranges.PROBE_BYTES
                        expected_total = plan.total
                    else:
                        try:
                            expected_size = ranges.stream_length(response, initial_size)
                        except RangeUnsupported as exc:
                            await asyncio.to_thread(part_path.unlink, missing_ok=True)
                            raise RuntimeError(f"retry:0:Invalid resume response for {filename}") from exc
                        expected_total = (
                            initial_size + expected_size if expected_size is not None else None
                        )
                        if initial_size:
                            logger.log(f"RESUMING: {filename} from {initial_size} bytes")
                    content_type = response.headers.get("content-type", "").lower()
                    if content_type.startswith("text/html") or content_type.startswith(
                        "application/json"
                    ):
                        await asyncio.to_thread(part_path.unlink, missing_ok=True)
                        logger.log(
                            f"ERROR: Unexpected {content_type} response for {filename}"
                        )
                        return "failed", 0
                    if serial_video:
                        plan = VideoRanges.from_stream(response, expected_total)
                        if plan:
                            checkpoint.begin(plan, interrupted)
                            window = ranges.RangeWindow(1)
                    response_written = 0
                    cancelled_during_transfer = False
                    async with _buffered_output(part_path, write_mode, checkpoint if plan else None) as write:
                        async for chunk in _watched_chunks(
                            response,
                            self.stall_timeout,
                            MIRROR_SPEED_WINDOW if switch_on_slow else self.low_speed_window,
                            MIRROR_MIN_RATE if switch_on_slow else self.low_speed_rate,
                            interrupted=interrupted,
                        ):
                            if self.is_task_cancelled(task_id) or self.is_chapter_cancelled(task_id, folder_name):
                                cancelled_during_transfer = True
                                break
                            if chunk:
                                if plan and response_written + len(chunk) > expected_size:
                                    raise RangeUnsupported("oversized initial range")
                                await write(chunk)
                                response_written += len(chunk)
                                if on_progress:
                                    on_progress(initial_size + response_written, expected_total)
                            if self.is_task_paused(task_id):
                                raise TransferInterrupted(
                                    f"paused at {initial_size + response_written} bytes"
                                )
                    if cancelled_during_transfer:
                        await discard_partial()
                        return "cancelled", 0
                    if expected_size is not None and response_written != expected_size:
                        raise RuntimeError(
                            f"retry:{2**attempt}:Incomplete {filename}: "
                            f"expected {expected_size}, received {response_written}"
                        )
                    written = initial_size + response_written
                    if written <= 0:
                        raise RuntimeError(f"retry:{2**attempt}:Empty response for {filename}")

                if plan:
                    if written < plan.total and plan.total >= ranges.MIN_VIDEO_BYTES:
                        logger.log(f"Downloading {filename} with up to {connections} parallel ranges.")
                    continue

                if convert_to:
                    converted_path = file_path.with_name(
                        f"{file_path.stem}.converted.part{file_path.suffix}"
                    )
                    await asyncio.to_thread(converted_path.unlink, missing_ok=True)
                    try:
                        if convert_to != "gif":
                            raise RuntimeError(
                                f"Unsupported conversion target: {convert_to}"
                            )
                        await asyncio.to_thread(
                            MediaProcessor.convert_to_gif,
                            part_path,
                            converted_path,
                        )
                        if self.is_task_cancelled(
                            task_id
                        ) or self.is_chapter_cancelled(task_id, folder_name):
                            await asyncio.to_thread(part_path.unlink, missing_ok=True)
                            await asyncio.to_thread(
                                converted_path.unlink, missing_ok=True
                            )
                            return "cancelled", 0
                        await asyncio.to_thread(part_path.unlink, missing_ok=True)
                        await asyncio.to_thread(
                            os.replace, converted_path, file_path
                        )
                        converted_size = (
                            await asyncio.to_thread(file_path.stat)
                        ).st_size
                        logger.log(
                            f"SUCCESS: Downloaded and converted {filename} "
                            f"({converted_size} bytes)"
                        )
                        return "success", converted_size
                    except Exception as conversion_error:
                        await asyncio.to_thread(part_path.unlink, missing_ok=True)
                        await asyncio.to_thread(
                            converted_path.unlink, missing_ok=True
                        )
                        if fallback_url:
                            logger.log(
                                f"WARN: Could not convert {filename}: "
                                f"{conversion_error}. Downloading original GIF..."
                            )
                            fallback_item = dict(item)
                            fallback_item["url"] = fallback_url
                            fallback_item.pop("convert_to", None)
                            fallback_item.pop("fallback_url", None)
                            return await self._download_item(
                                session,
                                task_id,
                                task_url,
                                output_path,
                                index,
                                fallback_item,
                                logger,
                                on_progress=on_progress,
                            )
                        raise RuntimeError(
                            f"Media conversion failed: {conversion_error}"
                        ) from conversion_error

                await asyncio.to_thread(os.replace, part_path, file_path)
                logger.log(f"SUCCESS: Downloaded {filename} ({written} bytes)")
                return "success", written
            except ExpiredSource as exc:
                if has_backup:
                    await discard_partial()
                logger.log(f"WARN: {exc} for {filename}. A fresh media link is needed.")
                return "failed", 0
            except RangeUnsupported as exc:
                # A server may ignore If-Range or change the file between requests.
                # Never append a replacement representation to the previous prefix.
                plan = None
                await discard_partial()
                if on_progress:
                    on_progress(0, None)
                logger.log(f"WARN: {exc}. Restarting {filename} with a single stream.")
                continue
            except TransferInterrupted as exc:
                # Drop the connection so a paused task stops using bandwidth,
                # then pick the partial file up again with a range request.
                if self.is_task_cancelled(task_id) or self.is_chapter_cancelled(task_id, folder_name):
                    await discard_partial()
                    return "cancelled", 0
                logger.log(f"PAUSED: {filename} {exc}")
                await self.wait_until_runnable(task_id)
                continue
            except StalledTransfer as exc:
                if switch_on_slow:
                    await discard_partial()
                    raise SlowMirror(str(exc)) from exc
                if exc.received and free_reconnects < MAX_FREE_RECONNECTS:
                    free_reconnects += 1
                    logger.log(
                        f"WARN: {filename} stalled ({exc}). Reconnecting to resume "
                        f"({free_reconnects}/{MAX_FREE_RECONNECTS})..."
                    )
                    continue
                attempt = await self._handle_failed_attempt(
                    exc, attempt, filename, logger, task_id
                )
            except SlowMirror:
                await discard_partial()
                raise
            except Exception as exc:
                if self.is_task_cancelled(task_id) or self.is_chapter_cancelled(task_id, folder_name):
                    await discard_partial()
                    return "cancelled", 0
                if isinstance(exc, (HlsRequestError, IncompleteHls)):
                    logger.log(f"WARN: {exc}. Stopping this source.")
                    return "failed", 0
                if is_hls and has_backup:
                    # yt-dlp has already retried individual requests/fragments.
                    logger.log(f"WARN: HLS source failed ({type(exc).__name__}).")
                    return "failed", 0
                attempt = await self._handle_failed_attempt(
                    exc, attempt, filename, logger, task_id
                )
        if checkpoint and (checkpoint.saved or checkpoint.pending) and not has_backup:
            logger.log(f"Keeping the resume checkpoint for {filename} until the next attempt.")
        else:
            await discard_partial()
        return "failed", 0

    async def _handle_failed_attempt(self, exc, attempt, filename, logger, task_id):
        """Log a failed attempt, back off before the next one, and return its number."""
        message = str(exc)
        delay = 2**attempt
        if message.startswith("retry:"):
            _, raw_delay, message = message.split(":", 2)
            try:
                delay = min(float(raw_delay), 300)
            except ValueError:
                pass
        if attempt < 2:
            logger.log(
                f"WARN: {message}. Retrying {filename} in {delay:.1f}s..."
            )
            try:
                async with self._interruptible(task_id):
                    await asyncio.sleep(delay)
            except TransferInterrupted:
                # The next iteration removes the partial and returns cancelled.
                pass
        else:
            logger.log(f"ERROR: Failed to download {filename}: {message}")
        return attempt + 1
