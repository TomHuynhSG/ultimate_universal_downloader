import asyncio
import json
import shutil
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import patch

from backend.api.router import (
    OpenDownloadDirectoryRequest,
    SettingsUpdate,
    _ImageCache,
    _remove_tree_with_retries,
    open_download_directory,
)
from backend.core.config import DEFAULT_SETTINGS, get_settings, save_settings
from backend.core.downloader import (
    DownloadManager,
    _assign_unique_filenames,
    _buffered_output,
    _hls_progress_hook,
    _prepare_destination,
)
from backend.core.limits import ResizableLimiter
from backend.core.media import MediaProcessor
from backend.core.paths import (
    MAX_FILENAME_LENGTH,
    resolve_within,
    sanitize_component,
    unique_filename,
)
from backend.plugins.base import SourceUnavailable
from backend.plugins.manager import PluginManager
from backend.plugins.utils import bounded_map, resize_runtime_extraction_limit
from plugins.hitomi import HitomiExtractor
from plugins.luscious import LusciousExtractor
from plugins.sextb import SexTBExtractor
from plugins.twitter import TwitterExtractor


class DummyLogger:
    def __init__(self):
        self.messages = []

    def log(self, message):
        self.messages.append(message)


class FakeResponse:
    status_code = 200
    headers = {"content-type": "image/jpeg", "content-length": "6"}

    async def aiter_content(self, chunk_size=None):
        yield b"abc"
        yield b"def"


class FakeSession:
    @asynccontextmanager
    async def stream(self, *args, **kwargs):
        yield FakeResponse()


class UrlRecordingSession:
    def __init__(self):
        self.urls = []

    @asynccontextmanager
    async def stream(self, *args, **kwargs):
        self.urls.append(args[1])
        yield FakeResponse()


class StallingResponse:
    def __init__(self, status_code, headers, chunks, error=None):
        self.status_code = status_code
        self.headers = headers
        self.chunks = chunks
        self.error = error

    async def aiter_content(self, chunk_size=None):
        for chunk in self.chunks:
            yield chunk
        if self.error:
            raise self.error


class ResumingSession:
    def __init__(self):
        self.requests = []
        self.responses = iter(
            [
                StallingResponse(
                    200,
                    {"content-type": "image/jpeg", "content-length": "6"},
                    [b"abc"],
                    RuntimeError("retry:0:connection stalled"),
                ),
                StallingResponse(
                    206,
                    {
                        "content-type": "image/jpeg",
                        "content-length": "3",
                        "content-range": "bytes 3-5/6",
                    },
                    [b"def"],
                ),
            ]
        )

    @asynccontextmanager
    async def stream(self, *args, **kwargs):
        self.requests.append(kwargs)
        yield next(self.responses)


class LusciousSession:
    def __init__(self):
        self.head_urls = []

    async def get(self, *args, **kwargs):
        class Response:
            status_code = 200
            text = (
                '<html><h1>Fast album</h1><img '
                'src="https://ah-img.luscious.net/a/1/item.315x0.jpg"></html>'
            )

        return Response()

    async def head(self, url, **kwargs):
        self.head_urls.append(url)

        class Response:
            status_code = 200

        return Response()


class TwitterSession:
    """Serves one canned response per mirror host and records the call order."""

    def __init__(self, fx=None, vx=None):
        self.responses = {"fxtwitter": fx, "vxtwitter": vx}
        self.urls = []

    async def get(self, url, **kwargs):
        self.urls.append(url)
        host = "fxtwitter" if "fxtwitter" in url else "vxtwitter"
        status, payload = self.responses.get(host) or (403, None)

        class Response:
            status_code = status

            def json(self):
                if payload is None:
                    raise ValueError("mirror returned a challenge page, not JSON")
                return payload

        return Response()


class PathTests(unittest.TestCase):
    def test_default_download_directories_are_absolute_and_separate(self):
        self.assertTrue(Path(DEFAULT_SETTINGS["image_download_dir"]).is_absolute())
        self.assertTrue(Path(DEFAULT_SETTINGS["video_download_dir"]).is_absolute())
        self.assertNotEqual(DEFAULT_SETTINGS["image_download_dir"], DEFAULT_SETTINGS["video_download_dir"])

    def test_legacy_directory_migrates_and_settings_round_trip_independently(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            settings_file = root / "settings.json"
            settings_file.write_text(json.dumps({"download_dir": str(root)}), encoding="utf-8")
            with patch("backend.core.config.SETTINGS_FILE", settings_file):
                settings = get_settings()
                self.assertEqual(settings["image_download_dir"], str(root))
                self.assertEqual(settings["video_download_dir"], str(root))
                settings["video_download_dir"] = str(root / "temp" / ".." / "movies")
                save_settings(SettingsUpdate(**settings).model_dump())
                saved = get_settings()
                self.assertEqual(saved["image_download_dir"], str(root))
                self.assertEqual(saved["video_download_dir"], str(root / "movies"))
                self.assertNotIn("download_dir", saved)

    def test_settings_accept_legacy_requests_and_reject_blank_directories(self):
        settings = SettingsUpdate(download_dir="shared", dark_mode=True, use_playwright=True)
        self.assertEqual(settings.image_download_dir, "shared")
        self.assertEqual(settings.video_download_dir, "shared")
        for key in ("image_download_dir", "video_download_dir"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                SettingsUpdate(**{**DEFAULT_SETTINGS, key: "  "})

    def test_sanitize_rejects_dot_components(self):
        self.assertEqual(sanitize_component("..", fallback="safe"), "safe")

    def test_resolve_within_rejects_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                resolve_within(directory, "..", "outside")

    def test_unique_filename_keeps_counter_inside_budget(self):
        long_name = f"{'a' * MAX_FILENAME_LENGTH}.mp4"
        first = unique_filename(long_name, set())
        second = unique_filename(first, {first.lower()})

        self.assertNotEqual(first, second)
        self.assertTrue(second.endswith("_2.mp4"))
        self.assertLessEqual(len(second), MAX_FILENAME_LENGTH)

    def test_unique_filename_comparison_is_case_insensitive(self):
        self.assertEqual(unique_filename("Clip.mp4", {"clip.mp4"}), "Clip_2.mp4")


class UniqueTargetTests(unittest.TestCase):
    def test_truncated_names_are_separated_per_folder(self):
        stem = "b" * MAX_FILENAME_LENGTH
        items = [
            {"url": "https://cdn.example.com/one.mp4", "filename": f"{stem}_1.mp4"},
            {"url": "https://cdn.example.com/two.mp4", "filename": f"{stem}_2.mp4"},
            {
                "url": "https://cdn.example.com/three.mp4",
                "filename": f"{stem}_3.mp4",
                "folder": "Chapter 2",
            },
        ]

        _assign_unique_filenames(items)
        names = [item["filename"] for item in items]

        # The first two share a folder and truncate to the same head, so the
        # second must be renamed rather than overwrite the first.
        self.assertEqual(len(set(names[:2])), 2)
        # A different folder is a different destination, so it keeps the name.
        self.assertEqual(names[0], names[2])
        for name in names:
            self.assertLessEqual(len(name), MAX_FILENAME_LENGTH)

    def test_colliding_plain_urls_become_distinct_items(self):
        items = ["https://a.example.com/clip.mp4", "https://b.example.com/clip.mp4"]

        _assign_unique_filenames(items)

        self.assertEqual(
            items,
            [
                {"url": "https://a.example.com/clip.mp4", "filename": "clip.mp4"},
                {"url": "https://b.example.com/clip.mp4", "filename": "clip_2.mp4"},
            ],
        )

    def test_distinct_names_keep_their_own_destination(self):
        items = [
            {"url": "https://cdn.example.com/a.jpg"},
            {"url": "https://cdn.example.com/b.jpg"},
        ]

        _assign_unique_filenames(items)

        self.assertEqual(items[0]["filename"], "a.jpg")
        self.assertEqual(items[1]["filename"], "b.jpg")

    def test_hls_items_are_compared_by_their_converted_extension(self):
        items = [
            {
                "url": "https://cdn.example.com/stream.m3u8",
                "type": "hls",
                "filename": "clip.m3u8",
            },
            {"url": "https://cdn.example.com/clip.mp4"},
        ]

        _assign_unique_filenames(items)

        self.assertEqual(items[0]["filename"], "clip.mp4")
        self.assertEqual(items[1]["filename"], "clip_2.mp4")


class SettingsTests(unittest.TestCase):
    @patch("backend.api.router._open_directory")
    def test_open_download_directory_creates_and_opens_draft_path(self, open_directory):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "new-downloads"
            request = OpenDownloadDirectoryRequest(directory=str(target))
            result = open_download_directory(request)

            self.assertTrue(target.is_dir())
            open_directory.assert_called_once_with(target.resolve())
            self.assertEqual(result["directory"], str(target.resolve()))

    def test_remove_tree_retries_when_worker_removes_partial_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "task"
            target.mkdir()
            partial = target / "image.webp.part"
            partial.write_bytes(b"partial")
            real_rmtree = shutil.rmtree
            calls = 0

            def racing_rmtree(path):
                nonlocal calls
                calls += 1
                if calls == 1:
                    partial.unlink()
                    raise FileNotFoundError(partial)
                real_rmtree(path)

            with patch("backend.api.router.shutil.rmtree", side_effect=racing_rmtree):
                _remove_tree_with_retries(target, initial_delay=0)

            self.assertFalse(target.exists())
            self.assertEqual(calls, 2)


class ImageCacheTests(unittest.IsolatedAsyncioTestCase):
    async def test_thumbnail_fetches_are_shared_and_bounded(self):
        active = peak = 0

        async def fetch(url, referer):
            nonlocal active, peak
            active += 1
            peak = max(active, peak)
            await asyncio.sleep(0)
            active -= 1
            return url.encode(), "image/jpeg"

        with patch("backend.api.router.PROXY_MAX_CONCURRENT", 2), patch(
            "backend.api.router._fetch_proxy_image", side_effect=fetch
        ) as remote:
            cache = _ImageCache()
            urls = ["a", "a", "b", "c", "d", "a"]
            results = await asyncio.gather(*(cache.get(url, None) for url in urls))
            self.assertEqual([data.decode() for data, _ in results], urls)
            self.assertEqual(remote.await_count, 4)
            self.assertEqual(peak, 2)

    async def test_thumbnail_eviction_respects_size_recency_and_referer(self):
        with patch("backend.api.router.PROXY_CACHE_MAX_BYTES", 6), patch(
            "backend.api.router._fetch_proxy_image", return_value=(b"abc", "image/jpeg")
        ) as remote:
            cache = _ImageCache()
            await cache.get("a", "first")
            await cache.get("a", "second")
            await cache.get("a", "first")
            await cache.get("b", None)
            self.assertEqual(remote.await_count, 3)
            self.assertEqual(list(cache.entries), [("a", "first"), ("b", "")])
            with patch("backend.api.router.PROXY_CACHE_TTL_SECONDS", 0):
                await cache.get("a", "first")
            self.assertEqual(remote.await_count, 4)
            self.assertEqual(cache.size, 6)


class PluginManagerTests(unittest.TestCase):
    def test_domain_matching_is_hostname_aware(self):
        self.assertTrue(PluginManager._matches("https://hitomi.la/galleries/1.html", "hitomi.la"))
        self.assertFalse(PluginManager._matches("https://evil.example/?next=hitomi.la", "hitomi.la"))
        self.assertFalse(PluginManager._matches("file:///tmp/hitomi.la", "hitomi.la"))


class HitomiTests(unittest.IsolatedAsyncioTestCase):
    def test_resolver_uses_default_and_listed_shards(self):
        resolver = HitomiExtractor._parse_resolver(
            "var o = 0; switch (g) { case 3243: o = 1; break; } b: '123/'"
        )
        ordinary_hash = "0" * 64
        listed_hash = "0" * 61 + "abc"

        self.assertIn("https://w1.", HitomiExtractor._url_from_hash(ordinary_hash, resolver))
        self.assertIn("https://w2.", HitomiExtractor._url_from_hash(listed_hash, resolver))

    async def test_artist_collection_uses_artist_as_parent_folder(self):
        extractor = HitomiExtractor("https://hitomi.la/artist/liyoosa-english.html")
        self.assertEqual(await extractor._collection_title(None), "Liyoosa")


class LusciousTests(unittest.IsolatedAsyncioTestCase):
    @patch("plugins.luscious.MediaProcessor.can_convert_to_gif", return_value=True)
    async def test_uses_smaller_mp4_transport_but_outputs_gif(self, _converter):
        session = LusciousSession()
        extractor = LusciousExtractor("https://www.luscious.net/albums/fast_1/")

        media = await extractor.extract(session)

        gif_url = "https://ah-img.luscious.net/a/1/item.gif"
        mp4_url = "https://ah-img.luscious.net/a/1/item.mp4"
        self.assertEqual(len(media), 1)
        self.assertEqual(media[0]["url"], mp4_url)
        self.assertEqual(media[0]["filename"], "001.gif")
        self.assertEqual(media[0]["convert_to"], "gif")
        self.assertEqual(media[0]["fallback_url"], gif_url)
        self.assertEqual(session.head_urls, [gif_url, mp4_url])


class TwitterTests(unittest.IsolatedAsyncioTestCase):
    LONG_TEXT = (
        "Collab with a student of HCMUE ... Vibe hiền lành dễ "
        "thương mà cái vibe ấy kéo dài "
        "thêm rất nhiều chữ nữa cho đủ dài"
    )

    def _media(self, video_count):
        return [
            {
                "type": "video",
                "url": f"https://video.twimg.com/amplify_video/{index}/vid.mp4",
                "thumbnail_url": f"https://pbs.twimg.com/{index}.jpg",
            }
            for index in range(video_count)
        ]

    def _payload(self, video_count, text="", facet_links=()):
        """The nested FixTweet schema served by the primary mirror."""
        tweet = {
            "author": {"screen_name": "tranvietanh0810"},
            "text": text,
        }
        if video_count:
            tweet["media"] = {"all": self._media(video_count)}
        if facet_links:
            tweet["raw_text"] = {
                "facets": [
                    {"type": "url", "replacement": link} for link in facet_links
                ]
            }
        return {"code": 200, "message": "OK", "tweet": tweet}

    def _vx_payload(self, video_count, text=""):
        """The flat schema served by the fallback mirror."""
        return {
            "user_screen_name": "tranvietanh0810",
            "text": text,
            "media_extended": self._media(video_count),
        }

    async def test_every_video_of_a_post_keeps_its_own_file(self):
        session = TwitterSession(fx=(200, self._payload(2, self.LONG_TEXT)))
        extractor = TwitterExtractor(
            "https://x.com/tranvietanh0810/status/2070393711335489613"
        )

        media = await extractor.extract(session)
        names = [item["filename"] for item in media]

        self.assertEqual(len(media), 2)
        for name in names:
            self.assertLessEqual(len(name), MAX_FILENAME_LENGTH)
        self.assertTrue(names[0].endswith(" - 2070393711335489613_1.mp4"))
        self.assertTrue(names[1].endswith(" - 2070393711335489613_2.mp4"))

        # The engine must not have to rename anything: the plugin already fits
        # the filename budget without losing the per-video discriminator.
        _assign_unique_filenames(media)
        self.assertEqual([item["filename"] for item in media], names)

    async def test_single_video_has_no_positional_suffix(self):
        session = TwitterSession(fx=(200, self._payload(1, "short caption")))
        extractor = TwitterExtractor(
            "https://x.com/tranvietanh0810/status/2070393711335489613"
        )

        media = await extractor.extract(session)

        self.assertEqual(
            media[0]["filename"],
            "tranvietanh0810 - short caption - 2070393711335489613.mp4",
        )
        self.assertEqual(extractor.title, "X.com - tranvietanh0810")

    async def test_post_without_description_still_names_the_file(self):
        session = TwitterSession(fx=(200, self._payload(1)))
        extractor = TwitterExtractor(
            "https://x.com/tranvietanh0810/status/2070393711335489613"
        )

        media = await extractor.extract(session)

        self.assertEqual(
            media[0]["filename"],
            "tranvietanh0810 - 2070393711335489613.mp4",
        )

    async def test_post_without_video_reports_a_clear_failure(self):
        payload = self._payload(0)
        payload["tweet"]["media"] = {"all": [{"type": "image", "url": "https://x/y.jpg"}]}
        extractor = TwitterExtractor(
            "https://x.com/tranvietanh0810/status/2070393711335489613"
        )

        with self.assertRaisesRegex(Exception, "No video, gif, or broadcast"):
            await extractor.extract(TwitterSession(fx=(200, payload)))

    async def test_text_only_post_is_not_mistaken_for_a_mirror_outage(self):
        # A post that merely links a broadcast carries no "media" key at all,
        # which must read as an empty post rather than an unparseable payload.
        extractor = TwitterExtractor(
            "https://x.com/tranvietanh0810/status/2070393711335489613"
        )
        session = TwitterSession(fx=(200, self._payload(0)))

        with self.assertRaisesRegex(Exception, "No video, gif, or broadcast"):
            await extractor.extract(session)

        self.assertEqual(len(session.urls), 1)

    async def test_broadcast_link_is_downloaded_as_an_hls_item(self):
        # A broadcast replay never appears in the media array; the only trace
        # of it is the expanded /i/broadcasts/ link in the post body.
        payload = self._payload(
            0,
            "Kèo SOme sớm CN",
            facet_links=["https://x.com/i/broadcasts/1qxvveqnVMzxB"],
        )
        extractor = TwitterExtractor(
            "https://x.com/tranvietanh0810/status/2070393711335489613"
        )

        media = await extractor.extract(TwitterSession(fx=(200, payload)))

        self.assertEqual(len(media), 1)
        self.assertEqual(media[0]["type"], "hls")
        self.assertEqual(
            media[0]["url"], "https://x.com/i/broadcasts/1qxvveqnVMzxB"
        )
        # yt-dlp writes an mp4, and the name must carry no positional suffix.
        self.assertTrue(media[0]["filename"].endswith(" - 2070393711335489613.mp4"))

    async def test_attached_video_wins_over_a_broadcast_link(self):
        payload = self._payload(
            1,
            "short caption",
            facet_links=["https://x.com/i/broadcasts/1qxvveqnVMzxB"],
        )
        extractor = TwitterExtractor(
            "https://x.com/tranvietanh0810/status/2070393711335489613"
        )

        media = await extractor.extract(TwitterSession(fx=(200, payload)))

        self.assertEqual(len(media), 1)
        self.assertEqual(media[0]["type"], "video")
        self.assertIn("video.twimg.com", media[0]["url"])

    async def test_broadcast_link_in_flat_mirror_text_is_found(self):
        payload = self._vx_payload(0, "watch https://x.com/i/broadcasts/1qxvveqnVMzxB")
        extractor = TwitterExtractor(
            "https://x.com/tranvietanh0810/status/2070393711335489613"
        )

        media = await extractor.extract(
            TwitterSession(fx=(403, None), vx=(200, payload))
        )

        self.assertEqual(media[0]["type"], "hls")

    async def test_blocked_primary_mirror_falls_back_to_the_second(self):
        session = TwitterSession(
            fx=(403, None), vx=(200, self._vx_payload(1, "short caption"))
        )
        extractor = TwitterExtractor(
            "https://x.com/tranvietanh0810/status/2070393711335489613"
        )

        media = await extractor.extract(session)

        self.assertEqual(
            media[0]["filename"],
            "tranvietanh0810 - short caption - 2070393711335489613.mp4",
        )
        self.assertEqual(len(session.urls), 2)
        self.assertIn("fxtwitter", session.urls[0])
        self.assertIn("vxtwitter", session.urls[1])

    async def test_every_mirror_failing_names_each_reason(self):
        session = TwitterSession(fx=(403, None), vx=(500, None))
        extractor = TwitterExtractor(
            "https://x.com/tranvietanh0810/status/2070393711335489613"
        )

        with self.assertRaises(Exception) as caught:
            await extractor.extract(session)

        message = str(caught.exception)
        self.assertIn("fxtwitter: HTTP 403", message)
        self.assertIn("vxtwitter: HTTP 500", message)


class HlsFragmentTests(unittest.IsolatedAsyncioTestCase):
    """An HLS replay is latency-bound, so fragment concurrency must be tunable."""

    def _captured_options(self, fragment_concurrency=None):
        captured = {}

        class FakeYoutubeDL:
            def __init__(self, options):
                captured.update(options)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def download(self, urls):
                captured["_urls"] = urls

            def urlopen(self, request):
                raise AssertionError("Unexpected network request")

        with patch("backend.core.media.yt_dlp.YoutubeDL", FakeYoutubeDL):
            if fragment_concurrency is None:
                MediaProcessor.download_video("https://x/y.m3u8", "out.mp4")
            else:
                MediaProcessor.download_video(
                    "https://x/y.m3u8", "out.mp4", None, fragment_concurrency
                )
        return captured

    def test_fragment_concurrency_reaches_yt_dlp(self):
        options = self._captured_options(8)

        self.assertEqual(options["concurrent_fragment_downloads"], 8)

    def test_fragment_concurrency_defaults_to_serial(self):
        options = self._captured_options()

        self.assertEqual(options["concurrent_fragment_downloads"], 1)
        self.assertTrue(options["continuedl"])
        self.assertFalse(options["skip_unavailable_fragments"])

    def test_fragment_concurrency_never_drops_below_one(self):
        # A zero would stall the download outright rather than merely slow it.
        options = self._captured_options(0)

        self.assertEqual(options["concurrent_fragment_downloads"], 1)

    async def test_hls_hook_reports_fragments_and_separate_audio_on_event_loop(self):
        updates = []

        def report(received, expected):
            updates.append((received, round(received * 100 / expected)))

        hook = _hls_progress_hook(report)
        video = {"format_id": "video", "acodec": "none"}
        audio = {"format_id": "audio", "vcodec": "none"}
        with patch("backend.core.downloader.PROGRESS_INTERVAL_SECONDS", 0):
            for status, track, size, part in (
                ("downloading", video, 500, 2),
                ("finished", video, 1000, 4),
                ("downloading", audio, 100, 2),
                ("finished", audio, 200, 4),
            ):
                await asyncio.to_thread(hook, {
                    "status": status, "info_dict": track, "downloaded_bytes": size,
                    "fragment_count": 4, "fragment_index": part,
                })
        self.assertEqual(updates, [(500, 25), (1000, 50), (1100, 75), (1200, 99)])

    async def test_hls_reports_estimated_bytes_without_fragment_count(self):
        updates = []
        hook = _hls_progress_hook(lambda *args: updates.append(args))
        hook({"status": "downloading", "downloaded_bytes": 100, "total_bytes_estimate": 500})
        await asyncio.sleep(0)
        self.assertEqual(updates, [(100, 500)])

    async def test_hls_item_uses_the_per_host_limit_for_fragments(self):
        manager = DownloadManager()
        manager.host_limit = 6
        manager.host_semaphores = {}
        manager.global_item_semaphore = ResizableLimiter(2)
        manager.wait_until_runnable = lambda task_id: asyncio.sleep(0)
        manager.is_task_cancelled = lambda task_id: False
        manager.is_chapter_cancelled = lambda task_id, folder: False

        recorded = {}

        def fake_download_video(url, output_path, headers=None, fragment_concurrency=1, *, check_cancelled):
            check_cancelled()
            recorded["fragment_concurrency"] = fragment_concurrency
            Path(output_path).write_bytes(b"video")

        item = {
            "url": "https://x.com/i/broadcasts/1qxvveqnVMzxB",
            "type": "hls",
            "filename": "broadcast.mp4",
        }

        with tempfile.TemporaryDirectory() as directory:
            with patch(
                "backend.core.downloader.MediaProcessor.download_video",
                fake_download_video,
            ):
                status, size = await manager._download_item(
                    None,
                    "task",
                    "https://x.com/u/status/1",
                    directory,
                    0,
                    item,
                    DummyLogger(),
                )
            written = Path(directory) / "broadcast.mp4"
            self.assertTrue(written.is_file())

        self.assertEqual(status, "success")
        self.assertEqual(size, 5)
        # The engine must hand yt-dlp the per-host budget, not leave it serial.
        self.assertEqual(recorded["fragment_concurrency"], 6)


class AsyncPipelineTests(unittest.IsolatedAsyncioTestCase):
    async def test_buffered_writes_batch_chunks_and_flush_tail_on_failure(self):
        with patch("backend.core.downloader.WRITE_BUFFER_BYTES", 6), patch(
            "backend.core.downloader.aiofiles.open"
        ) as open_file:
            handle = open_file.return_value.__aenter__.return_value
            with self.assertRaisesRegex(RuntimeError, "interrupted"):
                async with _buffered_output("example.part", "wb") as write:
                    for chunk in (b"ab", b"cd", b"ef", b"g", b"h"):
                        await write(chunk)
                    raise RuntimeError("interrupted")
            self.assertEqual([call.args[0] for call in handle.write.await_args_list], [b"abcdef", b"gh"])

    def test_prepare_destination_checks_containment_and_skips_existing_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(ValueError):
                _prepare_destination(root, "..", "file.jpg", False)
            with self.assertRaises(ValueError):
                _prepare_destination(root, "album", "../file.jpg", False)
            target, partial, size = _prepare_destination(root, "album", "file.jpg", False)
            self.assertEqual(size, 0)
            partial.write_bytes(b"stale")
            _prepare_destination(root, "album", "file.jpg", False)
            self.assertFalse(partial.exists())
            target.write_bytes(b"existing")
            self.assertEqual(_prepare_destination(root, "album", "file.jpg", False)[2], 8)

    async def test_resizable_limiter_drains_and_wakes_waiters(self):
        limiter = ResizableLimiter(2)
        await limiter.acquire()
        await limiter.acquire()
        waiter = asyncio.create_task(limiter.acquire())
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())

        await limiter.resize(1)
        self.assertTrue(limiter.draining)
        await limiter.release()
        await asyncio.sleep(0)
        self.assertFalse(waiter.done())

        await limiter.resize(2)
        await asyncio.wait_for(waiter, timeout=1)
        self.assertEqual(limiter.active, 2)
        await limiter.release()
        await limiter.release()

    async def test_runtime_extraction_limit_resizes_active_pool(self):
        await resize_runtime_extraction_limit(1)
        gate = asyncio.Event()
        active = 0
        maximum = 0

        async def worker(value):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await gate.wait()
            active -= 1
            return value

        task = asyncio.create_task(
            bounded_map(range(4), worker, limit=4, runtime_limited=True)
        )
        for _ in range(100):
            if active == 1:
                break
            await asyncio.sleep(0)
        self.assertEqual(active, 1)

        await resize_runtime_extraction_limit(2)
        for _ in range(100):
            if active == 2:
                break
            await asyncio.sleep(0)
        self.assertEqual(active, 2)
        gate.set()
        self.assertEqual(await task, [0, 1, 2, 3])
        self.assertEqual(maximum, 2)

    async def test_nested_runtime_limited_maps_do_not_deadlock(self):
        await resize_runtime_extraction_limit(1)

        async def outer(value):
            return await bounded_map(
                [value, value + 1],
                lambda inner: asyncio.sleep(0, result=inner),
                limit=2,
                runtime_limited=True,
            )

        result = await asyncio.wait_for(
            bounded_map([1], outer, limit=1, runtime_limited=True),
            timeout=1,
        )
        self.assertEqual(result, [[1, 2]])

    async def test_manager_applies_all_runtime_limits(self):
        manager = DownloadManager()
        manager.loop = asyncio.get_running_loop()
        manager.task_semaphore = ResizableLimiter(3)
        manager.global_item_semaphore = ResizableLimiter(6)
        manager.host_semaphores["example.com"] = ResizableLimiter(3)
        manager.task_item_limiters["task"] = ResizableLimiter(3)
        settings = {
            **DEFAULT_SETTINGS,
            "max_concurrent_tasks": 1,
            "max_concurrent_items": 2,
            "max_global_items": 2,
            "max_concurrent_per_host": 1,
            "max_extract_concurrency": 1,
        }

        runtime = await manager.apply_runtime_settings(settings)

        self.assertEqual(manager.task_semaphore.limit, 1)
        self.assertEqual(manager.global_item_semaphore.limit, 2)
        self.assertEqual(manager.host_semaphores["example.com"].limit, 1)
        self.assertEqual(manager.task_item_limiters["task"].limit, 2)
        self.assertTrue(runtime["applied_live"])

    async def test_cancel_task_waits_for_pipeline_cleanup(self):
        manager = DownloadManager()
        manager.loop = asyncio.get_running_loop()
        task_id = "active-delete"

        async def pipeline():
            while not manager.is_task_cancelled(task_id):
                await asyncio.sleep(0)
            await asyncio.sleep(0.01)

        task = asyncio.create_task(pipeline())
        manager.running_tasks.add(task)
        manager.task_handles[task_id] = task
        task.add_done_callback(
            lambda completed: manager._task_finished(task_id, completed)
        )

        self.assertTrue(await manager.cancel_task_and_wait(task_id, timeout=1))
        self.assertTrue(task.done())

    async def test_bounded_map_limits_active_workers(self):
        active = 0
        maximum = 0

        async def worker(value):
            nonlocal active, maximum
            active += 1
            maximum = max(maximum, active)
            await asyncio.sleep(0.01)
            active -= 1
            return value * 2

        result = await bounded_map(range(20), worker, limit=3)
        self.assertEqual(result, [value * 2 for value in range(20)])
        self.assertEqual(maximum, 3)

    async def test_download_stream_is_atomic(self):
        manager = DownloadManager()
        manager.loop = asyncio.get_running_loop()
        manager.global_item_semaphore = asyncio.Semaphore(2)
        manager.host_limit = 2
        manager.host_semaphores = {}
        manager.task_events["test-task"] = asyncio.Event()
        manager.task_events["test-task"].set()
        logger = DummyLogger()

        with tempfile.TemporaryDirectory() as directory:
            result, size = await manager._download_item(
                FakeSession(),
                "test-task",
                "https://example.com/gallery",
                Path(directory),
                0,
                {"url": "https://cdn.example.com/image.jpg", "filename": "image.jpg"},
                logger,
            )
            target = Path(directory) / "image.jpg"
            self.assertEqual(result, "success")
            self.assertEqual(size, 6)
            self.assertEqual(target.read_bytes(), b"abcdef")
            self.assertFalse((Path(directory) / "image.jpg.part").exists())

    async def test_download_converts_transport_to_gif_atomically(self):
        manager = DownloadManager()
        manager.loop = asyncio.get_running_loop()
        manager.global_item_semaphore = asyncio.Semaphore(2)
        manager.host_limit = 2
        manager.host_semaphores = {}
        manager.task_events["test-task"] = asyncio.Event()
        manager.task_events["test-task"].set()
        logger = DummyLogger()

        def fake_convert(source, target):
            self.assertEqual(Path(source).read_bytes(), b"abcdef")
            Path(target).write_bytes(b"GIF89a")

        with tempfile.TemporaryDirectory() as directory, patch(
            "backend.core.downloader.MediaProcessor.convert_to_gif",
            side_effect=fake_convert,
        ):
            result, size = await manager._download_item(
                FakeSession(),
                "test-task",
                "https://example.com/gallery",
                Path(directory),
                0,
                {
                    "url": "https://cdn.example.com/image.mp4",
                    "filename": "image.gif",
                    "convert_to": "gif",
                },
                logger,
            )

            target = Path(directory) / "image.gif"
            self.assertEqual(result, "success")
            self.assertEqual(size, 6)
            self.assertEqual(target.read_bytes(), b"GIF89a")
            self.assertFalse((Path(directory) / "image.gif.part").exists())
            self.assertFalse(
                (Path(directory) / "image.converted.part.gif").exists()
            )

    async def test_failed_conversion_falls_back_to_original_gif(self):
        manager = DownloadManager()
        manager.loop = asyncio.get_running_loop()
        manager.global_item_semaphore = asyncio.Semaphore(2)
        manager.host_limit = 2
        manager.host_semaphores = {}
        manager.task_events["test-task"] = asyncio.Event()
        manager.task_events["test-task"].set()
        logger = DummyLogger()
        session = UrlRecordingSession()
        gif_url = "https://cdn.example.com/image.gif"

        with tempfile.TemporaryDirectory() as directory, patch(
            "backend.core.downloader.MediaProcessor.convert_to_gif",
            side_effect=RuntimeError("converter unavailable"),
        ):
            result, size = await manager._download_item(
                session,
                "test-task",
                "https://example.com/gallery",
                Path(directory),
                0,
                {
                    "url": "https://cdn.example.com/image.mp4",
                    "filename": "image.gif",
                    "convert_to": "gif",
                    "fallback_url": gif_url,
                },
                logger,
            )

            self.assertEqual(result, "success")
            self.assertEqual(size, 6)
            self.assertEqual(
                session.urls,
                ["https://cdn.example.com/image.mp4", gif_url],
            )
            self.assertEqual(
                (Path(directory) / "image.gif").read_bytes(), b"abcdef"
            )
            self.assertTrue(
                any("Downloading original GIF" in message for message in logger.messages)
            )

    async def test_download_retry_resumes_partial_stream(self):
        manager = DownloadManager()
        manager.loop = asyncio.get_running_loop()
        manager.global_item_semaphore = asyncio.Semaphore(2)
        manager.host_limit = 2
        manager.host_semaphores = {}
        manager.task_events["test-task"] = asyncio.Event()
        manager.task_events["test-task"].set()
        logger = DummyLogger()
        session = ResumingSession()

        with tempfile.TemporaryDirectory() as directory:
            result, size = await manager._download_item(
                session,
                "test-task",
                "https://example.com/gallery",
                Path(directory),
                0,
                {
                    "url": "https://cdn.example.com/image.jpg",
                    "filename": "image.jpg",
                },
                logger,
            )

            target = Path(directory) / "image.jpg"
            self.assertEqual(result, "success")
            self.assertEqual(size, 6)
            self.assertEqual(target.read_bytes(), b"abcdef")
            self.assertNotIn("Range", session.requests[0]["headers"])
            self.assertEqual(
                session.requests[1]["headers"]["Range"], "bytes=3-"
            )
            self.assertTrue(
                any(message.startswith("RESUMING:") for message in logger.messages)
            )


class CurlLikeResponse:
    """Mimics curl_cffi: leaving the stream awaits the background transfer."""

    def __init__(self, status_code, headers, chunks, hang_after=False, on_chunk=None):
        self.status_code = status_code
        self.headers = headers
        self.chunks = chunks
        self.hang_after = hang_after
        self.on_chunk = on_chunk
        self.quit_now = asyncio.Event()
        # Stands in for a transfer that only ends once curl gives up on it.
        self.astream_task = asyncio.create_task(asyncio.Event().wait())

    async def aiter_content(self, chunk_size=None):
        for chunk in self.chunks:
            yield chunk
            if self.on_chunk:
                self.on_chunk()
        if self.hang_after:
            await asyncio.Event().wait()
        self.astream_task.cancel()
        self.astream_task = None


class CurlLikeSession:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    @asynccontextmanager
    async def stream(self, *args, **kwargs):
        self.requests.append(kwargs)
        response = next(self.responses)
        try:
            yield response
        finally:
            if response.astream_task is not None:
                await response.astream_task


class TransferWatchdogTests(unittest.IsolatedAsyncioTestCase):
    def make_manager(self):
        manager = DownloadManager()
        manager.loop = asyncio.get_running_loop()
        manager.global_item_semaphore = asyncio.Semaphore(2)
        manager.host_limit = 2
        manager.host_semaphores = {}
        manager.task_events["test-task"] = asyncio.Event()
        manager.task_events["test-task"].set()
        manager.stall_timeout = 0.05
        return manager

    async def download(self, manager, session, directory, **kwargs):
        return await asyncio.wait_for(
            manager._download_item(
                session,
                "test-task",
                "https://x.com/user/status/1",
                Path(directory),
                0,
                {"url": "https://video.twimg.com/v.mp4", "filename": "v.mp4"},
                self.logger,
                **kwargs,
            ),
            timeout=5,
        )

    def setUp(self):
        self.logger = DummyLogger()

    async def test_silent_connection_is_dropped_and_resumed(self):
        manager = self.make_manager()
        session = CurlLikeSession(
            [
                CurlLikeResponse(
                    200,
                    {"content-type": "video/mp4", "content-length": "6"},
                    [b"abc"],
                    hang_after=True,
                ),
                CurlLikeResponse(
                    206,
                    {
                        "content-type": "video/mp4",
                        "content-length": "3",
                        "content-range": "bytes 3-5/6",
                    },
                    [b"def"],
                ),
            ]
        )
        progress = []

        with tempfile.TemporaryDirectory() as directory:
            result, size = await self.download(
                manager,
                session,
                directory,
                on_progress=lambda received, expected: progress.append((received, expected)),
            )
            self.assertEqual((result, size), ("success", 6))
            self.assertEqual((Path(directory) / "v.mp4").read_bytes(), b"abcdef")

        self.assertEqual(session.requests[1]["headers"]["Range"], "bytes=3-")
        self.assertEqual(progress, [(3, 6), (6, 6)])
        self.assertTrue(any("stalled" in message for message in self.logger.messages))
        # A stall that moved data forward must not use up a regular attempt.
        self.assertFalse(any(message.startswith("WARN: no data") for message in self.logger.messages))

    async def test_connection_that_never_delivers_fails_after_attempts(self):
        manager = self.make_manager()
        session = CurlLikeSession(
            CurlLikeResponse(
                200,
                {"content-type": "video/mp4", "content-length": "6"},
                [],
                hang_after=True,
            )
            for _ in range(3)
        )

        with tempfile.TemporaryDirectory() as directory, patch(
            "backend.core.downloader.asyncio.sleep", new=_instant_sleep
        ):
            result, size = await self.download(manager, session, directory)
            self.assertEqual((result, size), ("failed", 0))
            self.assertFalse((Path(directory) / "v.mp4.part").exists())
        self.assertEqual(len(session.requests), 3)

    async def test_crawling_connection_is_replaced_without_losing_the_tail(self):
        manager = self.make_manager()
        manager.low_speed_window = 0
        manager.low_speed_rate = 10**12
        session = CurlLikeSession(
            [
                CurlLikeResponse(
                    200,
                    {"content-type": "video/mp4", "content-length": "6"},
                    [b"abc", b"def"],
                ),
                # The crawl verdict must not fire after the final chunk, or the
                # resume would request a range past the end of the file.
                CurlLikeResponse(
                    206,
                    {
                        "content-type": "video/mp4",
                        "content-length": "3",
                        "content-range": "bytes 3-5/6",
                    },
                    [b"def"],
                ),
            ]
        )

        with tempfile.TemporaryDirectory() as directory:
            result, size = await self.download(manager, session, directory)
            self.assertEqual((result, size), ("success", 6))
            self.assertEqual((Path(directory) / "v.mp4").read_bytes(), b"abcdef")
        self.assertEqual(len(session.requests), 2)
        self.assertEqual(session.requests[1]["headers"]["Range"], "bytes=3-")

    async def test_pause_drops_connection_and_resumes_from_partial(self):
        manager = self.make_manager()
        manager.stall_timeout = 5
        event = manager.task_events["test-task"]

        async def resume_once_paused():
            while not any(m.startswith("PAUSED:") for m in self.logger.messages):
                await asyncio.sleep(0.01)
            event.set()

        def pause_then_resume():
            # The silent connection is only noticed by the poll, not by a chunk.
            event.clear()
            self.resumer = asyncio.create_task(resume_once_paused())

        session = CurlLikeSession(
            [
                CurlLikeResponse(
                    200,
                    {"content-type": "video/mp4", "content-length": "6"},
                    [b"abc"],
                    hang_after=True,
                    on_chunk=pause_then_resume,
                ),
                CurlLikeResponse(
                    206,
                    {
                        "content-type": "video/mp4",
                        "content-length": "3",
                        "content-range": "bytes 3-5/6",
                    },
                    [b"def"],
                ),
            ]
        )

        with tempfile.TemporaryDirectory() as directory:
            result, size = await self.download(manager, session, directory)
            self.assertEqual((result, size), ("success", 6))
            self.assertEqual((Path(directory) / "v.mp4").read_bytes(), b"abcdef")
        self.assertEqual(session.requests[1]["headers"]["Range"], "bytes=3-")
        self.assertTrue(any(message.startswith("PAUSED:") for message in self.logger.messages))


async def _instant_sleep(_delay, result=None):
    """Skip retry backoff so failure-path tests stay fast."""
    return result


class PriorityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.statuses = {}
        self.releases = {}
        self.started = []
        manager = DownloadManager()
        manager.loop = asyncio.get_running_loop()
        manager.task_semaphore = ResizableLimiter(1)
        self.manager = manager

        async def fake_process(task_id, _url):
            self.started.append(task_id)
            self.statuses[task_id] = "downloading"
            manager.task_events.setdefault(task_id, asyncio.Event()).set()
            await self.releases.setdefault(task_id, asyncio.Event()).wait()
            self.statuses[task_id] = "completed"

        def fake_snapshot(task_id):
            if task_id not in self.statuses:
                return None
            return {"id": task_id, "url": f"https://x.com/{task_id}", "status": self.statuses[task_id]}

        def fake_set_statuses(task_ids, status, only_from):
            for task_id in task_ids:
                if self.statuses.get(task_id) in only_from:
                    self.statuses[task_id] = status

        manager._process_single_task = fake_process
        self.patches = [
            patch("backend.core.downloader._task_snapshot", side_effect=fake_snapshot),
            patch("backend.core.downloader._set_statuses", side_effect=fake_set_statuses),
        ]
        for active_patch in self.patches:
            active_patch.start()
        manager.dispatcher_task = asyncio.create_task(manager._dispatcher())

    async def asyncTearDown(self):
        for release in self.releases.values():
            release.set()
        await self.manager.stop()
        for active_patch in self.patches:
            active_patch.stop()

    def enqueue(self, task_id):
        self.statuses[task_id] = "pending"
        self.manager._enqueue_item((task_id, f"https://x.com/{task_id}"))

    async def settle(self):
        for _ in range(20):
            await asyncio.sleep(0)

    async def test_prioritized_pending_task_starts_and_pauses_others(self):
        self.enqueue("a")
        self.enqueue("b")
        self.enqueue("c")
        await self.settle()
        self.assertEqual(self.started, ["a"])

        self.assertTrue(await self.manager.prioritize_task("c"))
        await self.settle()
        self.assertEqual(self.started, ["a", "c"])
        self.assertTrue(self.manager.is_task_paused("a"))
        self.assertEqual(self.statuses["a"], "paused")
        self.assertEqual(self.manager.priority_task_id, "c")

        # Finishing "a" frees its slot, but nothing new may start meanwhile.
        self.releases.setdefault("a", asyncio.Event()).set()
        await self.settle()
        self.assertEqual(self.started, ["a", "c"])

        self.releases.setdefault("c", asyncio.Event()).set()
        await self.settle()
        self.assertIsNone(self.manager.priority_task_id)
        # "b" runs next, and the stale queue entry for "c" never re-runs it.
        self.assertEqual(self.started, ["a", "c", "b"])
        self.releases.setdefault("b", asyncio.Event()).set()
        await self.settle()
        self.assertEqual(self.started, ["a", "c", "b"])

    async def test_tasks_paused_by_priority_resume_but_manual_pauses_stay(self):
        self.manager.task_semaphore = ResizableLimiter(3)
        self.enqueue("a")
        self.enqueue("b")
        await self.settle()
        self.manager._set_task_paused("b", True)
        self.statuses["b"] = "paused"

        self.enqueue("c")
        self.assertTrue(await self.manager.prioritize_task("c"))
        await self.settle()
        self.assertTrue(self.manager.is_task_paused("a"))

        self.releases.setdefault("c", asyncio.Event()).set()
        await self.settle()
        self.assertFalse(self.manager.is_task_paused("a"))
        self.assertEqual(self.statuses["a"], "downloading")
        self.assertTrue(self.manager.is_task_paused("b"))
        self.assertEqual(self.statuses["b"], "paused")

    async def test_pausing_the_prioritized_task_releases_the_others(self):
        self.enqueue("a")
        await self.settle()
        self.enqueue("c")
        self.assertTrue(await self.manager.prioritize_task("c"))
        await self.settle()
        self.assertTrue(self.manager.is_task_paused("a"))

        self.manager._set_task_paused("c", True)
        await self.settle()
        self.assertIsNone(self.manager.priority_task_id)
        self.assertFalse(self.manager.is_task_paused("a"))

    async def test_finished_task_cannot_be_prioritized(self):
        self.statuses["done"] = "completed"
        self.assertFalse(await self.manager.prioritize_task("done"))
        self.assertIsNone(self.manager.priority_task_id)


class AutoRetryExtractor:
    title = "Auto Retry Album"

    def __init__(self, calls):
        self.calls = calls

    async def extract(self, _session):
        self.calls.append("extract")
        return ["https://cdn.example/001.jpg", "https://cdn.example/002.jpg"]


class AutoRetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="uud-auto-retry-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.task_id = "auto-retry"
        self.url = "https://example.com/album"
        self.row = {
            "id": self.task_id,
            "url": self.url,
            "title": None,
            "thumbnail": None,
            "status": "pending",
            "progress": 0.0,
            "details": "{}",
            "output_path": None,
        }
        self.calls = []
        # Results for item 2, one per pass; the last one repeats.
        self.second_item_results = ["success"]
        manager = DownloadManager()
        manager.loop = asyncio.get_running_loop()
        manager.task_semaphore = ResizableLimiter(1)
        manager.global_item_semaphore = ResizableLimiter(4)
        manager.plugin_manager.get_extractor = (
            lambda _url, progress_callback=None: AutoRetryExtractor(self.calls)
        )
        self.manager = manager

        async def fake_download_item(
            _session, _task_id, _url, _output, index, _item, _logger, on_progress=None
        ):
            if index == 0:
                return "success", 10
            passes = self.calls.count("extract")
            results = self.second_item_results
            result = results[min(passes, len(results)) - 1]
            return result, 10 if result == "success" else 0

        manager._download_item = fake_download_item

        self.updates = []

        def fake_update(task_id, **fields):
            if task_id != self.task_id:
                return None
            self.updates.append(fields)
            self.row.update(fields)
            return self.row["status"]

        @asynccontextmanager
        async def fake_session(**_kwargs):
            yield FakeSession()

        class QuietLogger(DummyLogger):
            def __init__(self, _task_id):
                super().__init__()

            async def start(self):
                pass

            async def close(self):
                pass

        self.patches = [
            patch(
                "backend.core.downloader._task_snapshot",
                side_effect=lambda task_id: dict(self.row)
                if task_id == self.task_id
                else None,
            ),
            patch("backend.core.downloader._update_task", side_effect=fake_update),
            patch(
                "backend.core.downloader.get_settings",
                return_value={
                    **DEFAULT_SETTINGS,
                    "image_download_dir": str(self.root / "images"),
                    "video_download_dir": str(self.root / "videos"),
                },
            ),
            patch("backend.core.downloader.AsyncSession", fake_session),
            patch("backend.core.downloader.TaskLogger", QuietLogger),
        ]
        for active_patch in self.patches:
            active_patch.start()
        manager.dispatcher_task = asyncio.create_task(manager._dispatcher())

    async def asyncTearDown(self):
        await self.manager.stop()
        for active_patch in self.patches:
            active_patch.stop()

    async def run_to_completion(self):
        self.manager._enqueue_item((self.task_id, self.url))
        await asyncio.wait_for(self.manager.queue.join(), timeout=10)

    def details(self):
        return json.loads(self.row["details"])

    def video_extractor(self):
        extractor = SexTBExtractor("https://sextb.net/test")
        self.manager.plugin_manager.get_extractor = lambda *args, **kwargs: extractor
        return extractor

    async def test_progress_publishes_metadata_during_extraction_and_final_title_wins(self):
        observed = []
        cover = "https://cdn.example/cover.jpg"

        def plugin(url, progress_callback=None):
            extractor = SexTBExtractor(url, progress_callback)

            async def extract(session):
                extractor.title = "Early title"
                extractor.thumbnail = cover
                await extractor.report_progress(completed=1, total=2)
                observed.append((self.row["status"], self.row["title"], self.row["thumbnail"]))
                extractor.title = "Final title"
                return [{"url": "https://cdn.example/movie.mp4", "type": "video"}]

            extractor.extract = extract
            return extractor

        self.manager.plugin_manager.get_extractor = plugin
        await self.run_to_completion()
        self.assertEqual(observed, [("extracting", "Early title", cover)])
        self.assertEqual(self.row["title"], "Final title")
        self.assertEqual(self.row["status"], "completed")

    async def test_video_metadata_retry_recovers_with_a_fresh_session(self):
        extractor = self.video_extractor()
        items = [{"url": "https://cdn.example/movie.mp4", "type": "video"}]
        with (
            patch("backend.core.downloader.METADATA_RETRY_DELAY", 0),
            patch.object(extractor, "extract", side_effect=[TimeoutError(), items]) as extract,
        ):
            await self.run_to_completion()
        self.assertEqual(extract.await_count, 2)
        first, second = extract.await_args_list
        self.assertIsNot(first.args[0], second.args[0])
        self.assertEqual(self.row["status"], "completed")
        self.assertEqual(self.details()["_auto_retries"], 0)
        self.assertEqual(extractor.retry_index, 0)

    async def test_video_metadata_failure_stops_after_second_attempt(self):
        with (
            patch("backend.core.downloader.METADATA_RETRY_DELAY", 0),
            patch.object(self.video_extractor(), "extract", side_effect=[
                RuntimeError("HTTP 503"), RuntimeError("Second lookup failed"),
            ]) as extract,
        ):
            await self.run_to_completion()
        self.assertEqual(extract.await_count, 2)
        self.assertEqual(self.row["status"], "error")
        self.assertEqual(self.details()["_meta"]["message"], "Second lookup failed")
        self.assertEqual(self.details()["_auto_retries"], 0)
        self.assertFalse(list(self.root.iterdir()))

    async def test_video_missing_metadata_retries_and_keeps_unavailable_status(self):
        with (
            patch("backend.core.downloader.METADATA_RETRY_DELAY", 0),
            patch.object(self.video_extractor(), "extract", side_effect=SourceUnavailable(
                "No player data", retryable=True
            )) as extract,
        ):
            await self.run_to_completion()
        self.assertEqual(extract.await_count, 2)
        self.assertEqual(self.row["status"], "failed")
        self.assertEqual(self.details()["_meta"]["phase"], "unavailable")
        self.assertEqual(self.details()["_auto_retries"], 0)

    async def test_removed_video_does_not_retry(self):
        with patch.object(self.video_extractor(), "extract", side_effect=SourceUnavailable("Removed")) as extract:
            await self.run_to_completion()
        extract.assert_awaited_once()
        self.assertEqual(self.row["status"], "failed")

    async def test_invalid_video_url_does_not_retry(self):
        extractor = self.video_extractor()
        extractor.url = "https://sextb.net/"
        with patch.object(extractor, "extract", wraps=extractor.extract) as extract:
            await self.run_to_completion()
        extract.assert_awaited_once()
        self.assertEqual(self.row["status"], "error")
        self.assertIn("movie page URL", self.details()["_meta"]["message"])

    async def test_empty_video_metadata_waits_for_resume_before_retry(self):
        paused = asyncio.Event()

        async def lookup(session):
            if not paused.is_set():
                self.manager._set_task_paused(self.task_id, True)
                paused.set()
                return []
            return [{"url": "https://cdn.example/movie.mp4", "type": "video"}]

        with (
            patch("backend.core.downloader.METADATA_RETRY_DELAY", 0),
            patch.object(self.video_extractor(), "extract", side_effect=lookup) as extract,
        ):
            self.manager._enqueue_item((self.task_id, self.url))
            await asyncio.wait_for(paused.wait(), timeout=2)
            await asyncio.sleep(0)
            extract.assert_awaited_once()
            self.manager._set_task_paused(self.task_id, False)
            await asyncio.wait_for(self.manager.queue.join(), timeout=2)
        self.assertEqual(extract.await_count, 2)
        self.assertEqual(self.row["status"], "completed")

    async def test_cancellation_interrupts_video_metadata_retry_delay(self):
        failed = asyncio.Event()

        async def lookup(session):
            failed.set()
            raise TimeoutError()

        with (
            patch("backend.core.downloader.METADATA_RETRY_DELAY", 60),
            patch.object(self.video_extractor(), "extract", side_effect=lookup) as extract,
        ):
            self.manager._enqueue_item((self.task_id, self.url))
            await asyncio.wait_for(failed.wait(), timeout=2)
            self.assertTrue(await self.manager.cancel_task_and_wait(self.task_id, timeout=1))
        extract.assert_awaited_once()
        self.assertFalse(self.manager._cancel_scopes)
        self.assertFalse(list(self.root.iterdir()))

    async def test_album_network_failure_does_not_retry_metadata(self):
        with patch.object(AutoRetryExtractor, "extract", side_effect=TimeoutError()) as extract:
            await self.run_to_completion()
        extract.assert_awaited_once()
        self.assertEqual(self.row["status"], "error")

    async def test_mixed_album_stays_in_image_directory_even_when_video_is_first(self):
        del self.manager._download_item  # Use the real writer with an offline session.
        items = [
            {"url": "https://cdn.example/clip.WEBM?download=1", "folder": "Chapter 1"},
            "https://cdn.example/photo.jpg",
        ]
        with patch.object(AutoRetryExtractor, "extract", return_value=items):
            await self.run_to_completion()

        images = self.root / "images" / AutoRetryExtractor.title
        self.assertEqual(self.row["status"], "completed")
        self.assertEqual(self.row["output_path"], str(images))
        self.assertTrue((images / "photo.jpg").is_file())
        self.assertTrue((images / "Chapter 1" / "clip.WEBM").is_file())
        self.assertFalse((self.root / "videos").exists())

    async def test_mixed_album_uses_each_profile_and_counts_converted_gifs_as_images(self):
        items = [
            "https://cdn.example/clip.mp4",
            {"url": "https://cdn.example/stream", "type": "hls"},
            "https://cdn.example/picture.jpg",
            {"url": "https://cdn.example/animation.mp4", "filename": "a.gif", "convert_to": "gif"},
        ]
        await self.manager.apply_runtime_settings({
            **DEFAULT_SETTINGS, "max_concurrent_items": 1, "video_max_concurrent_items": 2,
        })
        active = {}

        async def download(_session, task_id, _url, _output, index, _item, _logger, on_progress):
            active[index] = (
                self.manager.task_item_limiters[task_id].active,
                self.manager.video_task_limiters[task_id].active,
            )
            await asyncio.sleep(0)
            return "success", 1

        self.manager._download_item = download
        with patch.object(AutoRetryExtractor, "extract", return_value=items):
            await self.run_to_completion()
        self.assertEqual(active[0], (0, 1))
        self.assertEqual(active[1], (0, 2))
        self.assertEqual(active[2], (1, 2))
        self.assertEqual(active[3], (1, 0))
        self.assertNotIn(self.task_id, self.manager.video_task_limiters)

    async def test_converted_gif_uses_image_directory(self):
        del self.manager._download_item
        items = [{"url": "https://cdn.example/animation.mp4", "filename": "animation.gif", "convert_to": "gif"}]
        with patch.object(AutoRetryExtractor, "extract", return_value=items), patch.object(
            MediaProcessor, "convert_to_gif", side_effect=shutil.copyfile
        ):
            await self.run_to_completion()
        self.assertTrue((self.root / "images" / AutoRetryExtractor.title / "animation.gif").is_file())

    async def test_video_only_album_uses_video_directory_and_keeps_title(self):
        del self.manager._download_item
        items = [
            "https://cdn.example/clip.WEBM?download=1",
            {"url": "https://cdn.example/stream", "type": "video"},
            {"url": "https://cdn.example/source", "filename": "movie.mp4"},
        ]
        with patch.object(AutoRetryExtractor, "extract", return_value=items):
            await self.run_to_completion()
        videos = self.root / "videos" / AutoRetryExtractor.title
        self.assertEqual(self.row["status"], "completed")
        self.assertEqual(self.row["output_path"], str(videos))
        self.assertCountEqual([path.name for path in videos.iterdir()], ["clip.WEBM", "002.mp4", "movie.mp4"])
        self.assertFalse((self.root / "images").exists())

    async def test_sextb_hls_writes_directly_to_video_directory(self):
        del self.manager._download_item
        extractor = SexTBExtractor("https://sextb.net/test")
        extractor.title = "SexTB - TEST"
        self.manager.plugin_manager.get_extractor = lambda *args, **kwargs: extractor
        items = [{"url": "https://cdn.example/master.m3u8", "type": "hls", "filename": "TEST.mp4"}]

        def write_video(url, path, *args, **kwargs):
            Path(path).write_bytes(b"video")

        with patch.object(extractor, "extract", return_value=items), patch.object(
            MediaProcessor, "download_video", side_effect=write_video
        ):
            await self.run_to_completion()

        videos = self.root / "videos"
        self.assertEqual(self.row["status"], "completed")
        self.assertEqual(self.row["output_path"], str(videos))
        self.assertEqual(list(videos.iterdir()), [videos / "TEST.mp4"])
        self.assertFalse((self.root / "images").exists())

    async def test_delete_during_source_lookup_waits_for_browser_cleanup(self):
        started = asyncio.Event()
        closed = asyncio.Event()

        async def extract(session):
            try:
                started.set()
                await asyncio.Event().wait()
            finally:
                await asyncio.sleep(0)
                closed.set()

        with patch.object(AutoRetryExtractor, "extract", side_effect=extract):
            self.manager._enqueue_item((self.task_id, self.url))
            await asyncio.wait_for(started.wait(), timeout=2)
            self.assertTrue(await self.manager.cancel_task_and_wait(self.task_id, timeout=1))
        self.assertTrue(closed.is_set())
        self.assertFalse(self.manager._cancel_scopes)
        self.assertFalse(list(self.root.iterdir()))

    async def test_unavailable_source_finishes_without_retry_or_output_directory(self):
        with patch.object(AutoRetryExtractor, "extract", side_effect=SourceUnavailable(
            "No sources available. Try again later."
        )) as extract:
            await self.run_to_completion()
        extract.assert_awaited_once()
        self.assertEqual(self.row["status"], "failed")
        self.assertEqual(self.row["title"], AutoRetryExtractor.title)
        self.assertEqual(self.details()["_meta"]["phase"], "unavailable")
        self.assertIn("Try again later", self.details()["_meta"]["message"])
        self.assertEqual(self.details()["_auto_retries"], 0)
        self.assertFalse(list(self.root.iterdir()))

    async def test_task_with_failed_items_is_retried_and_can_recover(self):
        self.second_item_results = ["failed", "success"]

        await self.run_to_completion()

        self.assertEqual(self.calls, ["extract", "extract"])
        self.assertEqual(self.row["status"], "completed")
        self.assertEqual(self.details()["Media"]["failed"], 0)
        self.assertEqual(self.details()["_auto_retries"], 1)

    async def test_task_can_recover_on_its_second_retry(self):
        self.second_item_results = ["failed", "failed", "success"]

        await self.run_to_completion()

        self.assertEqual(self.calls, ["extract"] * 3)
        self.assertEqual(self.row["status"], "completed")
        self.assertEqual(self.details()["_auto_retries"], 2)

    async def test_task_that_keeps_failing_gives_up_after_two_retries(self):
        self.second_item_results = ["failed"]

        await self.run_to_completion()

        self.assertEqual(self.calls, ["extract"] * 3)
        self.assertEqual(self.row["status"], "completed_with_errors")
        self.assertEqual(self.details()["Media"]["failed"], 1)
        self.assertEqual(self.details()["_auto_retries"], 2)

    async def test_retry_runs_before_tasks_already_queued(self):
        self.second_item_results = ["failed", "success"]
        started = []
        process = self.manager._process_single_task

        async def recording_process(task_id, url):
            started.append(task_id)
            return await process(task_id, url)

        self.manager._process_single_task = recording_process
        self.manager._enqueue_item((self.task_id, self.url))
        self.manager._enqueue_item(("queued-next", "https://example.com/other"))
        await asyncio.wait_for(self.manager.queue.join(), timeout=10)

        self.assertEqual(started, [self.task_id, self.task_id, "queued-next"])
        self.assertEqual(self.row["status"], "completed")

    async def test_clean_task_is_not_retried(self):
        # A short task should finalize without waiting for a progress tick or
        # writing a redundant intermediate snapshot.
        with patch("backend.core.downloader.PROGRESS_INTERVAL_SECONDS", 60):
            await self.run_to_completion()

        self.assertEqual(self.calls, ["extract"])
        self.assertEqual(
            [update.get("status") for update in self.updates],
            ["extracting", "downloading", "completed"],
        )
        self.assertEqual(self.row["status"], "completed")
        self.assertEqual(self.details()["_auto_retries"], 0)

    async def test_stopping_task_joins_item_workers(self):
        started = asyncio.Event()
        stopped = asyncio.Event()

        async def blocking_item(*args, **kwargs):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.manager._download_item = blocking_item
        self.manager._enqueue_item((self.task_id, self.url))
        await asyncio.wait_for(started.wait(), timeout=5)
        await self.manager.stop()
        self.assertTrue(stopped.is_set())
        self.assertNotIn(self.task_id, self.manager.task_item_limiters)


if __name__ == "__main__":
    unittest.main()
