import asyncio
import datetime
import ipaddress
import json
import os
import re
import shutil
import socket
import time
import urllib.parse
import uuid
from collections import OrderedDict
from pathlib import Path
from typing import Any, Dict, List, Optional
from weakref import WeakValueDictionary

from curl_cffi.requests import AsyncSession
from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import Response
from pydantic import AliasChoices, BaseModel, Field, HttpUrl, field_validator
from sqlalchemy import case
from sqlalchemy.orm import Session

from backend.core.config import DEFAULT_SETTINGS, PERFORMANCE_PRESETS, get_settings, save_settings
from backend.core.downloader import DownloadManager
from backend.core.paths import PROJECT_ROOT, resolve_within, sanitize_component, task_output_path
from backend.database.models import DownloadTask, SessionLocal


router = APIRouter()
ACTIVE_STATUSES = {"pending", "extracting", "downloading", "paused"}
FINISHED_STATUSES = {"completed", "completed_with_errors", "error", "failed"}
FAILED_STATUSES = FINISHED_STATUSES - {"completed"}
LOG_ID_PATTERN = re.compile(r"[A-Fa-f0-9-]{8,36}")
PROXY_CACHE_MAX_ITEMS = 128
PROXY_CACHE_MAX_BYTES = 64 * 1024 * 1024
PROXY_CACHE_TTL_SECONDS = 3600
PROXY_MAX_BYTES = 20 * 1024 * 1024
PROXY_MAX_CONCURRENT = 6


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def _parse_details(raw):
    try:
        value = json.loads(raw or "{}")
        return value if isinstance(value, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def _serialize_task(task):
    return {
        "id": task.id,
        "url": task.url,
        "title": task.title,
        "thumbnail": task.thumbnail,
        "status": task.status,
        "progress": task.progress,
        "details": _parse_details(task.details),
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "priority": task.id == DownloadManager.get_instance().priority_task_id,
    }


def _safe_output_path(task, *, deleting=False):
    settings = get_settings()
    roots = [
        Path(settings[key]).expanduser().resolve(strict=False)
        for key in ("image_download_dir", "video_download_dir")
    ]
    if task.output_path:
        path = Path(task.output_path).expanduser().resolve(strict=False)
        if not any(path.is_relative_to(root) for root in roots):
            raise HTTPException(status_code=400, detail="Stored output path is unsafe")
    else:
        # Records predating output_path used a single album directory.
        path = task_output_path(roots[0], task.title)

    if deleting:
        # A root can be nested inside the other root or a task directory.
        # Only a dedicated album folder can be removed, never a shared folder.
        title = sanitize_component(task.title, fallback="Unknown Album")
        if (
            any(root.is_relative_to(path) for root in roots)
            or path.parent not in roots
            or path.name.casefold() != title.casefold()
        ):
            raise HTTPException(
                status_code=409,
                detail="Cannot delete a shared folder. Choose Keep downloaded files and remove files manually.",
            )
    return path


def _open_directory(path):
    if os.name == "nt":
        os.startfile(str(path))
        return

    import subprocess
    import sys

    command = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([command, str(path)])


def _remove_tree_with_retries(path, *, attempts=5, initial_delay=0.05):
    last_error = None
    for attempt in range(attempts):
        try:
            shutil.rmtree(path)
        except OSError as exc:
            last_error = exc
        if not path.exists():
            return
        if attempt + 1 < attempts:
            time.sleep(initial_delay * (2**attempt))
    raise last_error or OSError(f"Could not remove {path}")


async def _validate_proxy_url(raw_url):
    parsed = urllib.parse.urlparse(raw_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username:
        raise HTTPException(status_code=400, detail="Only public HTTP(S) image URLs are allowed")
    hostname = parsed.hostname.lower()
    if hostname == "localhost" or hostname.endswith(".localhost"):
        raise HTTPException(status_code=400, detail="Local proxy targets are not allowed")
    try:
        addresses = await asyncio.to_thread(
            socket.getaddrinfo, hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
        )
    except socket.gaierror as exc:
        raise HTTPException(status_code=502, detail="Proxy target could not be resolved") from exc
    for address in addresses:
        ip = ipaddress.ip_address(address[4][0])
        if not ip.is_global:
            raise HTTPException(status_code=400, detail="Private proxy targets are not allowed")
    return parsed.geturl()


async def _fetch_proxy_image(url, referer):
    headers = {"Referer": referer} if referer else {}
    current = url
    async with AsyncSession(impersonate="chrome", timeout=15) as session:
        for _ in range(4):
            current = await _validate_proxy_url(current)
            async with session.stream(
                "GET", current, headers=headers, allow_redirects=False, timeout=15
            ) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location")
                    if not location:
                        raise HTTPException(status_code=502, detail="Invalid proxy redirect")
                    current = urllib.parse.urljoin(current, location)
                    continue
                if response.status_code != 200:
                    raise HTTPException(
                        status_code=502,
                        detail=f"Remote image returned HTTP {response.status_code}",
                    )
                content_type = response.headers.get("content-type", "image/jpeg")
                if not content_type.lower().startswith("image/"):
                    raise HTTPException(status_code=415, detail="Proxy target is not an image")
                chunks = []
                total = 0
                async for chunk in response.aiter_content(chunk_size=128 * 1024):
                    total += len(chunk)
                    if total > PROXY_MAX_BYTES:
                        raise HTTPException(status_code=413, detail="Remote image is too large")
                    chunks.append(chunk)
                return b"".join(chunks), content_type
    raise HTTPException(status_code=502, detail="Too many proxy redirects")


class _ImageCache:
    def __init__(self):
        self.entries = OrderedDict()
        self.size = 0
        self.slots = asyncio.Semaphore(PROXY_MAX_CONCURRENT)
        self.locks = WeakValueDictionary()

    async def get(self, url, referer):
        key = (url, referer or "")
        # Concurrent requests for one thumbnail share a fetch. The lock lives
        # only while a request holds or waits on it, including on failure.
        lock = self.locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self.entries.pop(key, None)
            if cached:
                if time.monotonic() - cached[0] < PROXY_CACHE_TTL_SECONDS:
                    self.entries[key] = cached
                    return cached[1], cached[2]
                self.size -= len(cached[1])

            async with self.slots:
                content, content_type = await _fetch_proxy_image(url, referer)
            self.entries[key] = (time.monotonic(), content, content_type)
            self.size += len(content)
            while len(self.entries) > PROXY_CACHE_MAX_ITEMS or self.size > PROXY_CACHE_MAX_BYTES:
                _, (_, evicted, _) = self.entries.popitem(last=False)
                self.size -= len(evicted)
            return content, content_type


_proxy_cache = _ImageCache()


@router.get("/proxy")
async def proxy_image(url: str, referer: Optional[str] = None):
    content, content_type = await _proxy_cache.get(url, referer)
    return Response(
        content=content,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=3600"},
    )


class DownloadRequest(BaseModel):
    url: HttpUrl


class DownloadResponse(BaseModel):
    id: str
    url: str
    title: Optional[str]
    thumbnail: Optional[str] = None
    status: str
    progress: float
    details: Dict[str, Any] = Field(default_factory=dict)
    created_at: datetime.datetime
    updated_at: Optional[datetime.datetime] = None
    priority: bool = False


class DownloadSyncRequest(BaseModel):
    versions: Dict[str, Optional[datetime.datetime]] = Field(default_factory=dict, max_length=250)
    priority_id: Optional[str] = None


class DownloadSyncResponse(BaseModel):
    ids: List[str]
    changed: List[DownloadResponse]


@router.post("/downloads", response_model=DownloadResponse)
def add_download(req: DownloadRequest, db: Session = Depends(get_db)):
    task_id = str(uuid.uuid4())
    new_task = DownloadTask(
        id=task_id,
        url=str(req.url),
        title="Fetching metadata...",
        status="pending",
        progress=0.0,
        details="{}",
    )
    db.add(new_task)
    db.commit()
    db.refresh(new_task)
    DownloadManager.get_instance().enqueue(new_task.id, new_task.url)
    return _serialize_task(new_task)


def _ordered_downloads(db, active_only=False):
    query = db.query(DownloadTask).filter(DownloadTask.status != "deleted")
    if active_only:
        query = query.filter(DownloadTask.status.in_(ACTIVE_STATUSES))
    active_rank = case((DownloadTask.status.in_(ACTIVE_STATUSES), 0), else_=1)
    return query.order_by(active_rank, DownloadTask.created_at.desc(), DownloadTask.id)


@router.get("/downloads", response_model=List[DownloadResponse])
def get_downloads(
    limit: int = Query(250, ge=1, le=1000),
    offset: int = Query(0, ge=0),
    active_only: bool = False,
    db: Session = Depends(get_db),
):
    tasks = _ordered_downloads(db, active_only).offset(offset).limit(limit).all()
    return [_serialize_task(task) for task in tasks]


@router.post("/downloads/sync", response_model=DownloadSyncResponse)
def sync_downloads(req: DownloadSyncRequest, db: Session = Depends(get_db)):
    """Return dashboard order and only load chapter details for changed rows."""
    rows = (
        _ordered_downloads(db)
        .with_entities(DownloadTask.id, DownloadTask.updated_at)
        .limit(250)
        .all()
    )
    # Priority is in memory, so it can change without a database write.
    priority_id = DownloadManager.get_instance().priority_task_id
    changed_ids = [
        task_id
        for task_id, updated_at in rows
        if updated_at is None
        or req.versions.get(task_id) != updated_at
        or (task_id == priority_id) != (task_id == req.priority_id)
    ]
    changed = []
    if changed_ids:
        tasks = db.query(DownloadTask).filter(
            DownloadTask.id.in_(changed_ids), DownloadTask.status != "deleted"
        ).all()
        changed = [_serialize_task(task) for task in tasks]
    # A task may have been removed between the two queries.
    removed = set(changed_ids) - {task["id"] for task in changed}
    return {
        "ids": [task_id for task_id, _ in rows if task_id not in removed],
        "changed": changed,
    }


@router.post("/downloads/{task_id}/pause")
def pause_task(task_id: str, db: Session = Depends(get_db)):
    task = db.query(DownloadTask).filter(DownloadTask.id == task_id).first()
    if task and task.status == "downloading":
        task.status = "paused"
        db.commit()
        DownloadManager.get_instance().set_task_paused(task_id, True)
    return {"status": "ok"}


@router.post("/downloads/{task_id}/resume")
def resume_task(task_id: str, db: Session = Depends(get_db)):
    task = db.query(DownloadTask).filter(DownloadTask.id == task_id).first()
    if task and task.status == "paused":
        manager = DownloadManager.get_instance()
        if task_id in manager.task_events:
            task.status = "downloading"
            manager.set_task_paused(task_id, False)
        else:
            task.status = "pending"
            manager.enqueue(task.id, task.url)
        db.commit()
    return {"status": "ok"}


@router.post("/downloads/{task_id}/prioritize")
async def prioritize_task(task_id: str):
    prioritized = await DownloadManager.get_instance().prioritize_task(task_id)
    if not prioritized:
        raise HTTPException(status_code=409, detail="Only an active task can be prioritized")
    return {"status": "ok"}


def _reset_for_restart(task):
    # Fresh details also reset the automatic retry count.
    cancelled = _parse_details(task.details).get("_cancelled", [])
    task.status = "pending"
    task.progress = 0.0
    task.details = json.dumps({"_cancelled": cancelled})


@router.post("/downloads/{task_id}/restart")
def restart_task(task_id: str, db: Session = Depends(get_db)):
    task = db.query(DownloadTask).filter(DownloadTask.id == task_id).first()
    if task and task.status in FINISHED_STATUSES:
        _reset_for_restart(task)
        db.commit()
        DownloadManager.get_instance().enqueue(task.id, task.url)
    return {"status": "ok"}


@router.post("/downloads/retry-failed")
def retry_failed_tasks(db: Session = Depends(get_db)):
    tasks = (
        db.query(DownloadTask)
        .filter(DownloadTask.status.in_(FAILED_STATUSES))
        .order_by(DownloadTask.created_at)
        .all()
    )
    for task in tasks:
        _reset_for_restart(task)
    db.commit()
    manager = DownloadManager.get_instance()
    for task in tasks:
        manager.enqueue(task.id, task.url)
    return {"status": "ok", "retried": len(tasks)}


@router.post("/downloads/pause-all")
def pause_all_tasks(db: Session = Depends(get_db)):
    tasks = db.query(DownloadTask).filter(DownloadTask.status == "downloading").all()
    manager = DownloadManager.get_instance()
    for task in tasks:
        task.status = "paused"
        manager.set_task_paused(task.id, True)
    db.commit()
    return {"status": "ok"}


@router.post("/downloads/resume-all")
def resume_all_tasks(db: Session = Depends(get_db)):
    tasks = db.query(DownloadTask).filter(DownloadTask.status == "paused").all()
    manager = DownloadManager.get_instance()
    for task in tasks:
        if task.id in manager.task_events:
            task.status = "downloading"
            manager.set_task_paused(task.id, False)
        else:
            task.status = "pending"
            manager.enqueue(task.id, task.url)
    db.commit()
    return {"status": "ok"}


@router.post("/downloads/clear-all")
def clear_all_tasks(db: Session = Depends(get_db)):
    manager = DownloadManager.get_instance()
    tasks = db.query(DownloadTask.id).all()
    for (task_id,) in tasks:
        manager.cancel_task(task_id)
    db.query(DownloadTask).delete(synchronize_session=False)
    db.commit()
    manager.clear_controls()

    logs_dir = PROJECT_ROOT / "task_logs"
    if logs_dir.exists():
        for log_path in logs_dir.glob("*.log"):
            try:
                log_path.unlink()
            except OSError:
                pass
    return {"status": "ok"}


@router.post("/downloads/clear-completed")
def clear_completed_tasks(db: Session = Depends(get_db)):
    # Only "completed" tasks finished cleanly; "completed_with_errors",
    # "error" and "failed" are kept so the user can inspect or restart them.
    task_ids = [
        task_id
        for (task_id,) in db.query(DownloadTask.id)
        .filter(DownloadTask.status == "completed")
        .all()
    ]
    if task_ids:
        db.query(DownloadTask).filter(DownloadTask.id.in_(task_ids)).delete(
            synchronize_session=False
        )
        db.commit()

    logs_dir = PROJECT_ROOT / "task_logs"
    for task_id in task_ids:
        try:
            (logs_dir / f"{task_id}.log").unlink(missing_ok=True)
        except OSError:
            pass
    return {"status": "ok", "cleared": len(task_ids)}


@router.get("/downloads/{task_id}/logs")
def get_task_logs(task_id: str):
    if not LOG_ID_PATTERN.fullmatch(task_id):
        raise HTTPException(status_code=400, detail="Invalid task ID")
    log_path = PROJECT_ROOT / "task_logs" / f"{task_id}.log"
    if not log_path.exists():
        return {"logs": "No logs found for this task yet."}
    try:
        with log_path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            handle.seek(max(0, size - 1024 * 1024))
            return {"logs": handle.read().decode("utf-8", errors="replace")}
    except OSError as exc:
        return {"logs": f"Error reading logs: {exc}"}


@router.post("/downloads/{task_id}/open")
def open_task_folder(task_id: str, db: Session = Depends(get_db)):
    task = db.query(DownloadTask).filter(DownloadTask.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    output_path = _safe_output_path(task)
    if not output_path.is_dir():
        raise HTTPException(status_code=404, detail="Output folder does not exist")
    _open_directory(output_path)
    return {"status": "ok"}


@router.delete("/downloads/{task_id}")
async def delete_task(
    task_id: str,
    delete_files: bool = False,
    db: Session = Depends(get_db),
):
    task = db.query(DownloadTask).filter(DownloadTask.id == task_id).first()
    if not task:
        return {"status": "ok"}

    def deletion_path(row):
        # A pending movie can still have the shared "Fetching metadata..."
        # placeholder. Only older finished records need a title-based path.
        if not delete_files or (not row.output_path and row.status not in {"completed", "completed_with_errors"}):
            return None
        return _safe_output_path(row, deleting=True)

    deletion_path(task)
    # Release the SQLite connection while the worker closes files. Extraction
    # may publish the actual output directory during that interval.
    db.rollback()
    manager = DownloadManager.get_instance()
    stopped = await manager.cancel_task_and_wait(task_id, timeout=30)
    if not stopped:
        raise HTTPException(
            status_code=409,
            detail=(
                "The task is still closing active files. "
                "Wait a moment and try deleting it again."
            ),
        )

    task = db.query(DownloadTask).filter(DownloadTask.id == task_id).first()
    if not task:
        return {"status": "ok"}
    output_path = deletion_path(task)
    if output_path is not None and output_path.exists():
        try:
            await asyncio.to_thread(_remove_tree_with_retries, output_path)
        except OSError as exc:
            if task.status in ACTIVE_STATUSES:
                task.status = "error"
                db.commit()
            raise HTTPException(
                status_code=409,
                detail=f"The task stopped, but its files could not be removed: {exc}",
            ) from exc

    log_path = PROJECT_ROOT / "task_logs" / f"{task.id}.log"
    try:
        log_path.unlink(missing_ok=True)
    except OSError:
        pass
    db.delete(task)
    db.commit()
    manager.forget_task(task_id)
    return {"status": "ok"}


@router.delete("/downloads/{task_id}/items/{chapter_name:path}")
def delete_task_item(task_id: str, chapter_name: str, db: Session = Depends(get_db)):
    task = db.query(DownloadTask).filter(DownloadTask.id == task_id).first()
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    safe_chapter = sanitize_component(chapter_name, fallback="Media")
    if safe_chapter != chapter_name:
        raise HTTPException(status_code=400, detail="Invalid chapter path")

    output_path = _safe_output_path(task, deleting=True)
    manager = DownloadManager.get_instance()
    manager.cancel_chapter(task_id, chapter_name)
    details = _parse_details(task.details)
    details.pop(chapter_name, None)
    cancelled = details.setdefault("_cancelled", [])
    if chapter_name not in cancelled:
        cancelled.append(chapter_name)
    task.details = json.dumps(details)
    db.commit()

    if output_path.exists():
        if chapter_name == "Media":
            for child in output_path.iterdir():
                if child.is_file():
                    child.unlink()
        else:
            target = resolve_within(output_path, chapter_name)
            if target.is_dir():
                shutil.rmtree(target)
    return {"status": "ok"}


@router.get("/plugins")
def get_plugins():
    manager = DownloadManager.get_instance()
    return {
        "plugins": [
            {"name": plugin.__name__, "urls": plugin.URLS, "homepage": plugin.homepage()}
            for plugin in manager.plugin_manager.registry
        ]
    }


class SettingsUpdate(BaseModel):
    image_download_dir: str = Field(validation_alias=AliasChoices("image_download_dir", "download_dir"))
    video_download_dir: str = Field(validation_alias=AliasChoices("video_download_dir", "download_dir"))
    dark_mode: bool
    use_playwright: bool
    max_concurrent_tasks: int = Field(default=3, ge=1, le=20)
    max_concurrent_items: int = Field(default=DEFAULT_SETTINGS["max_concurrent_items"], ge=1, le=50)
    max_global_items: int = Field(default=15, ge=1, le=200)
    max_concurrent_per_host: int = Field(default=DEFAULT_SETTINGS["max_concurrent_per_host"], ge=1, le=50)
    max_extract_concurrency: int = Field(default=DEFAULT_SETTINGS["max_extract_concurrency"], ge=1, le=50)
    video_max_concurrent_items: int = Field(default=DEFAULT_SETTINGS["video_max_concurrent_items"], ge=1, le=50)
    video_max_concurrent_per_host: int = Field(default=DEFAULT_SETTINGS["video_max_concurrent_per_host"], ge=1, le=50)
    video_range_connections: int = Field(default=DEFAULT_SETTINGS["video_range_connections"], ge=1, le=8)
    video_hls_fragments: int = Field(default=DEFAULT_SETTINGS["video_hls_fragments"], ge=1, le=16)
    request_timeout_seconds: int = Field(default=30, ge=5, le=300)
    ui_scale: float = Field(default=1.0, ge=0.5, le=1.5)

    @field_validator("image_download_dir", "video_download_dir")
    @classmethod
    def validate_directory(cls, value):
        if not value.strip():
            raise ValueError("Enter a download directory")
        return value.strip()


class OpenDownloadDirectoryRequest(BaseModel):
    directory: str = Field(min_length=1, max_length=4096)


@router.post("/settings/open-download-directory")
def open_download_directory(req: OpenDownloadDirectoryRequest):
    try:
        directory = (
            Path(os.path.expandvars(req.directory))
            .expanduser()
            .resolve(strict=False)
        )
        directory.mkdir(parents=True, exist_ok=True)
        if not directory.is_dir():
            raise OSError("Path is not a directory")
        _open_directory(directory)
    except (OSError, ValueError) as exc:
        raise HTTPException(
            status_code=400,
            detail=f"Could not open download directory: {exc}",
        ) from exc
    return {"status": "ok", "directory": str(directory)}


@router.get("/settings")
def api_get_settings():
    return {**get_settings(), "performance_presets": PERFORMANCE_PRESETS}


@router.post("/settings")
async def api_update_settings(req: SettingsUpdate):
    settings = save_settings(req.model_dump(exclude_unset=True))
    runtime = await DownloadManager.get_instance().apply_runtime_settings(settings)
    return {"status": "ok", "settings": settings, "runtime": runtime}
