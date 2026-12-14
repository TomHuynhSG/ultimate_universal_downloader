import gc
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import yt_dlp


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
            "no_warnings": True,
            "noplaylist": True,
            "overwrites": True,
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
            options["skip_unavailable_fragments"] = False
            options.update(socket_timeout=12, retries=2, fragment_retries=2)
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
        if height is None:
            _download_hls(options, url, check_cancelled)
            return

        # yt-dlp also creates .ytdl and per-fragment files next to the output.
        # Isolate the entire set so a different mirror never resumes those bytes.
        with tempfile.TemporaryDirectory(prefix=".uud-", dir=Path(output_path).parent) as work:
            staged = Path(work) / "video.mp4"
            options["outtmpl"] = str(staged)
            code = _download_hls(options, url, check_cancelled)
            if code or not staged.is_file() or staged.stat().st_size == 0:
                raise RuntimeError("HLS download did not produce a complete video")
            os.replace(staged, output_path)


def _download_until_cancelled(downloader, url, check_cancelled):
    # A stalled fragment can be retried without a single progress callback.
    # Guard requests only on the instance owned by this transfer.
    urlopen = downloader.urlopen

    def open_if_active(*args, **kwargs):
        check_cancelled()
        return urlopen(*args, **kwargs)

    check_cancelled()
    downloader.urlopen = open_if_active
    try:
        return downloader.download([url])
    finally:
        del downloader.urlopen


def _download_hls(options, url, check_cancelled):
    downloader = None
    try:
        with yt_dlp.YoutubeDL(options) as downloader:
            if check_cancelled is not None:
                return _download_until_cancelled(downloader, url, check_cancelled)
            return downloader.download([url])
    except Exception as exc:
        if os.name != "nt":
            raise
        # A worker interrupted by a progress hook can leave open fragments
        # in traceback cycles. Windows requires them closed before cleanup.
        error = exc.with_traceback(None)
    del downloader
    gc.collect()
    raise error
