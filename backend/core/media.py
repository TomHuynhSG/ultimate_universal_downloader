import gc
import os
import shutil
import subprocess
import threading
import time
from io import BytesIO
from pathlib import Path

import yt_dlp
from yt_dlp.downloader.fragment import FragmentFD
from yt_dlp.downloader.hls import HlsFD
from yt_dlp.networking import Response
from yt_dlp.networking.exceptions import HTTPError

from backend.core.streams import RETRYABLE_STATUSES, image_length, retry_delay


HLS_RETRY_DELAYS = (0.25, 0.75, 1.5)
HLS_RETRYABLE_STATUSES = RETRYABLE_STATUSES | {404}
MAX_HLS_COOLDOWN = 30
MAX_PLACEHOLDER_BYTES = 64 * 1024


class HlsRequestError(RuntimeError):
    """Stop this group of workers without entering yt-dlp's fatal close path."""

    def __init__(self, status, delay):
        self.status = status
        self.delay = delay
        super().__init__(f"HLS request failed (HTTP {status})")

    @property
    def can_resume(self):
        return self.status in HLS_RETRYABLE_STATUSES and self.delay <= MAX_HLS_COOLDOWN


class IncompleteHls(RuntimeError):
    """The source serves a bare image where a video segment should be."""

    def __init__(self):
        super().__init__("HLS source is missing video segments")


def _append_video(self, ctx, frag_content):
    """Drop the image some mirrors put before each segment, which hides the video from FFmpeg."""
    size = image_length(frag_content)
    if size and size == len(frag_content):
        raise IncompleteHls()
    FragmentFD._append_fragment(self, ctx, frag_content[size:])


# yt-dlp has no option for this. Unwrap complete fragments instead of responses,
# so byte offsets still match the server when an interrupted one resumes.
HlsFD._append_fragment = _append_video


class _HlsRequests:
    """Retry a missing segment in place and bound how far peers run ahead."""

    def __init__(self, urlopen, options, check_cancelled):
        self.urlopen = urlopen
        self.check_cancelled = check_cancelled
        self.hooks = options.get("progress_hooks", ())
        self.workers = options["concurrent_fragment_downloads"]
        self.condition = threading.Condition()
        self.recovering = 0
        self.ahead = 0
        self.cooldown = 0
        self.failure = None

    def _check(self):
        if self.check_cancelled:
            self.check_cancelled()
        if self.failure:
            error, *args = self.failure
            raise error(*args)

    def _wait_for_turn(self, deadline=None):
        # yt-dlp submits the entire playlist to its pool. While one worker
        # retries, let peers prefetch a small window instead of the whole film.
        with self.condition:
            while True:
                self._check()
                remaining = max(self.cooldown, deadline or 0) - time.monotonic()
                if remaining > 0:
                    self.condition.wait(min(remaining, 0.1))
                elif deadline is not None or not self.recovering:
                    return
                elif self.ahead:
                    self.ahead -= 1
                    return
                else:
                    self.condition.wait(0.1)

    def _reject_placeholder(self, response):
        """Stop every worker at the first bare image instead of fetching the whole film."""
        size = response.headers.get("Content-Length") or ""
        if (
            response.status != 200
            or not (response.headers.get("Content-Type") or "").lower().startswith("image/")
            or not size.isdecimal() or int(size) > MAX_PLACEHOLDER_BYTES
        ):
            return response
        body = response.read()
        response.close()
        if body and image_length(body) == len(body):
            with self.condition:
                self.failure = (IncompleteHls,)
                self.condition.notify_all()
            raise IncompleteHls()
        return Response(BytesIO(body), response.url, response.headers, response.status)

    def __call__(self, request, *args, **kwargs):
        self._wait_for_turn()
        retries = 0
        try:
            while True:
                try:
                    return self._reject_placeholder(self.urlopen(request, *args, **kwargs))
                except HTTPError as exc:
                    status = exc.status
                    # Leave range negotiation (416) and redirects to yt-dlp.
                    if getattr(request, "method", "GET") != "GET" or status < 400 or status == 416:
                        raise
                    after = retry_delay(exc.response.headers, 0)
                    exc.close()

                # On fatal HTTPError, yt-dlp can close the shared output from
                # a worker while the ordered writer is still appending to it.
                # A separate exception leaves the last committed journal intact.
                with self.condition:
                    self._check()
                    error = HlsRequestError(status, after)
                    if not error.can_resume or retries >= len(HLS_RETRY_DELAYS):
                        self.failure = (HlsRequestError, status, after)
                        self.condition.notify_all()
                        raise error
                    if not retries:
                        if not self.recovering:
                            self.ahead = self.workers * 2
                        self.recovering += 1
                    delay = max(after, HLS_RETRY_DELAYS[retries])
                    deadline = time.monotonic() + delay
                    if status == 429 or after:
                        self.ahead = 0
                        self.cooldown = max(self.cooldown, deadline)
                    retries += 1
                if retries == 1:
                    for hook in self.hooks:
                        hook({"status": "retrying", "http_status": status})
                self._wait_for_turn(deadline)
        finally:
            if retries:
                with self.condition:
                    self.recovering -= 1
                    self.condition.notify_all()


class MediaProcessor:
    @staticmethod
    def extract_info(url):
        options = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "noplaylist": True,
        }
        with yt_dlp.YoutubeDL(options) as downloader:
            return downloader.extract_info(url, download=False)

    @staticmethod
    def can_convert_to_gif():
        return shutil.which("ffmpeg") is not None

    @staticmethod
    def convert_to_gif(input_path, output_path):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            raise RuntimeError("FFmpeg is not installed or available on PATH")

        input_path = Path(input_path)
        output_path = Path(output_path)
        command = [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(input_path),
            "-filter_complex",
            (
                "[0:v]split[a][b];"
                "[a]palettegen=stats_mode=diff[p];"
                "[b][p]paletteuse=dither=sierra2_4a"
            ),
            "-loop",
            "0",
            str(output_path),
        ]
        run_options = {
            "capture_output": True,
            "text": True,
            "timeout": 600,
        }
        if os.name == "nt":
            run_options["creationflags"] = subprocess.CREATE_NO_WINDOW
        try:
            result = subprocess.run(command, **run_options)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("FFmpeg GIF conversion timed out") from exc
        if result.returncode:
            detail = (result.stderr or "").strip()[-500:]
            raise RuntimeError(f"FFmpeg GIF conversion failed: {detail}")
        if not output_path.is_file() or output_path.stat().st_size <= 0:
            raise RuntimeError("FFmpeg produced an empty GIF")

    @staticmethod
    def download_video(
        url, output_path, headers=None, fragment_concurrency=1, *, height=None,
        progress_hook=None, check_cancelled=None,
    ):
        """Download into a private staging directory owned by the caller."""
        # An HLS replay arrives as thousands of small fragments fetched one
        # round-trip at a time, so the transfer is latency-bound rather than
        # bandwidth-bound: yt-dlp's default of one fragment at a time leaves
        # most of the link idle. The caller sizes this from the per-host limit
        # because every fragment targets the same CDN hostname.
        options = {
            "outtmpl": output_path,
            "format": "bestvideo+bestaudio/best",
            "merge_output_format": "mp4",
            "quiet": True,
            "noprogress": True,
            "no_warnings": True,
            "noplaylist": True,
            "overwrites": True,
            "continuedl": True,
            "skip_unavailable_fragments": False,
            "fragment_retries": 2,
            "retries": 2,
            "concurrent_fragment_downloads": max(1, int(fragment_concurrency)),
            # yt-dlp starts its buffer growth over for every fragment. Reduce
            # tiny reads and progress formatting while retaining adaptive sizing
            # and per-read cancellation hooks.
            "buffersize": 64 * 1024,
            "progress_delta": 0.25,
        }
        if height is not None:
            # Keep separate audio renditions and let the task retry a different
            # source if a fragment is missing or this quality disappears.
            height = int(height)
            options["format"] = f"bestvideo[height={height}]+bestaudio/best[height={height}]"
            options["socket_timeout"] = 12
        if check_cancelled is not None:
            def on_progress(event):
                check_cancelled()
                if progress_hook is not None:
                    progress_hook(event)

            options["progress_hooks"] = [on_progress]
            options["socket_timeout"] = 12
        elif progress_hook is not None:
            options["progress_hooks"] = [progress_hook]
        if headers:
            options["http_headers"] = headers
        code = _download_hls(options, url, check_cancelled)
        if code:
            raise RuntimeError("HLS download did not finish successfully")


def _download_hls(options, url, check_cancelled):
    downloader = None
    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            if check_cancelled is not None:
                check_cancelled()
            # A stalled fragment can retry without a single progress callback.
            # Guard requests only on the instance owned by this transfer.
            downloader.urlopen = _HlsRequests(downloader.urlopen, options, check_cancelled)
            try:
                return downloader.download([url])
            finally:
                del downloader.urlopen
    except Exception as exc:
        if os.name != "nt":
            raise
        # A worker interrupted by a progress hook can leave open fragments
        # in traceback cycles. Windows requires them closed before cleanup.
        error = exc.with_traceback(None)
    del downloader
    gc.collect()
    raise error
