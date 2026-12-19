import asyncio
import json
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from backend.api.router import (
    DownloadRequest, DownloadSyncRequest, add_download, delete_task_item, sync_downloads,
)
from backend.core.downloader import DownloadManager, MAX_PREVIEWS, _save_preview
from backend.database.models import Base, DownloadTask
from backend.plugins.base import BaseExtractor
from backend.plugins.preview import PREVIEW_BYTES, fetch_document, preview_fields, preview_label
from plugins.allmanga import AllMangaExtractor
from plugins.ehentai import EHentaiExtractor
from plugins.eightmuses import EightMusesExtractor
from plugins.hitomi import HitomiExtractor
from plugins.nhentai import NHentaiExtractor
from plugins.twitter import TwitterExtractor


class QueuePreviewTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        engine = create_engine(f"sqlite:///{root / 'queue.db'}")
        self.addCleanup(engine.dispose)
        Base.metadata.create_all(engine)
        self.sessions = sessionmaker(bind=engine, expire_on_commit=False)
        self.enterContext(patch("backend.core.downloader.SessionLocal", self.sessions))
        self.manager = DownloadManager()
        self.enterContext(patch.object(DownloadManager, "get_instance", return_value=self.manager))
        self.fetch = self.enterContext(patch("backend.plugins.preview.fetch_document"))
        self.started = []
        self.busy = asyncio.Event()
        self.release = asyncio.Event()

        async def process(task_id, url):
            self.started.append(task_id)
            self.busy.set()
            await self.release.wait()

        self.manager._process_single_task = process
        with patch("backend.core.downloader.get_settings", return_value={
            "max_concurrent_tasks": 1, "max_concurrent_items": 1,
            "max_global_items": 1, "max_concurrent_per_host": 1,
        }):
            await self.manager.start()
        self.addAsyncCleanup(self.manager.stop)
        self.first = self.add("first")
        await asyncio.wait_for(self.busy.wait(), 2)

    def add(self, slug):
        with self.sessions() as db:
            return add_download(DownloadRequest(url=f"https://example.com/{slug}"), db)

    async def wait_for_previews(self):
        await asyncio.sleep(0)  # enqueue() hands work to the manager loop.
        async with asyncio.timeout(3):
            while self.manager._preview_tasks:
                await asyncio.gather(*self.manager._preview_tasks.values(), return_exceptions=True)
                await asyncio.sleep(0)  # Let done callbacks retire already-finished lookups.

    async def test_pending_card_syncs_before_slot_is_free_and_order_is_unchanged(self):
        self.fetch.return_value = ("https://example.com/book/", b"""
            <title>Generic</title><meta property="og:title" content="One &amp; Two">
            <meta property="og:image" content="../cover.jpg">
        """)
        task = self.add("new-book")
        self.assertEqual(task["title"], "example.com - new book")
        await self.wait_for_previews()
        self.assertEqual(self.started, [self.first["id"]])
        self.fetch.assert_awaited_once_with(task["url"])
        request = DownloadSyncRequest(versions={
            row["id"]: row["updated_at"] for row in [self.first, task]
        })
        with self.sessions() as db:
            changed, = sync_downloads(request, db)["changed"]
            self.assertEqual(changed["id"], task["id"])
            self.assertEqual(changed["title"], "One & Two")
            self.assertEqual(changed["thumbnail"], "https://example.com/cover.jpg")
            self.assertEqual((changed["status"], changed["progress"], changed["details"]), ("pending", 0, {}))
            self.assertIsNone(db.get(DownloadTask, task["id"]).output_path)
            with self.assertRaises(HTTPException):
                delete_task_item(task["id"], "Media", db)
        self.release.set()
        await asyncio.wait_for(self.manager.queue.join(), 2)
        self.assertEqual(self.started, [self.first["id"], task["id"]])

    async def test_startup_repairs_only_abbreviated_paused_titles_without_resuming(self):
        await self.manager.stop()
        with self.sessions.begin() as db:
            db.get(DownloadTask, self.first["id"]).status = "completed"
            for task_id, status, title in [
                ("old", "paused", "SexTB - ABC-123-RM"),
                ("full", "paused", "ABC-123-RM A Long Title"),
                ("finished", "completed", "SexTB - ABC-123-RM"),
                ("other", "paused", "Example Album"),
            ]:
                db.add(DownloadTask(
                    id=task_id, status=status, title=title, progress=37,
                    url="https://example.com/album" if task_id == "other" else "https://sextb.cc/opaque123",
                    thumbnail="https://example.com/original.jpg", output_path="videos",
                ))
        self.fetch.return_value = ("https://sextb.net/opaque123", b"""
            <meta property="og:title" content="ABC-123-RM A Long Title">
            <meta property="og:image" content="/new.jpg">
        """)
        await self.manager.start()
        await self.wait_for_previews()
        self.fetch.assert_awaited_once_with("https://sextb.net/opaque123")
        self.assertEqual(self.started, [self.first["id"]])
        with self.sessions() as db:
            row = db.get(DownloadTask, "old")
            self.assertEqual(row.title, "ABC-123-RM A Long Title")
            self.assertEqual((row.status, row.progress, row.output_path), ("paused", 37, "videos"))
            self.assertEqual(row.thumbnail, "https://example.com/original.jpg")
            self.assertEqual(db.get(DownloadTask, "finished").title, "SexTB - ABC-123-RM")

    async def test_preview_limit_and_failures_do_not_block_downloads(self):
        active = peak = 0
        full = asyncio.Event()
        resume = asyncio.Event()

        async def lookup(url):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            if active == MAX_PREVIEWS:
                full.set()
            await resume.wait()
            active -= 1
            raise TimeoutError()

        self.fetch.side_effect = lookup
        tasks = [self.add(str(n)) for n in range(MAX_PREVIEWS * 2 + 1)]
        await asyncio.wait_for(full.wait(), 2)
        resume.set()
        await self.wait_for_previews()
        self.assertEqual(peak, MAX_PREVIEWS)
        self.assertEqual(self.fetch.await_count, len(tasks))
        with self.sessions() as db:
            self.assertTrue(all(row.status == "pending" for row in db.query(DownloadTask)))
        self.release.set()
        await asyncio.wait_for(self.manager.queue.join(), 2)
        self.assertEqual(self.started, [row["id"] for row in [self.first, *tasks]])

    async def test_dispatch_cancels_slow_lookup_and_stale_write_is_ignored(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def lookup(url):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.fetch.side_effect = lookup
        task = self.add("slow")
        await asyncio.wait_for(started.wait(), 2)
        self.release.set()
        await asyncio.wait_for(self.manager.queue.join(), 2)
        await asyncio.wait_for(cancelled.wait(), 2)
        with self.sessions.begin() as db:
            db.get(DownloadTask, task["id"]).status = "extracting"
        _save_preview(task["id"], task["title"], {"title": "Late"})
        with self.sessions.begin() as db:
            row = db.get(DownloadTask, task["id"])
            self.assertEqual(row.title, task["title"])
            db.delete(row)
        _save_preview(task["id"], task["title"], {"title": "Deleted"})
        with self.sessions() as db:
            self.assertIsNone(db.get(DownloadTask, task["id"]))


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_page_fallbacks_and_unsafe_images(self):
        url = "https://example.com/view?viewkey=abc"
        self.assertEqual(preview_label(url), "example.com - abc")
        with patch("backend.plugins.preview.fetch_document", return_value=(
            url, b'<h1>Book</h1><div class="cover"><img data-src="//cdn.example.com/a.jpg"></div>'
        )):
            self.assertEqual(await BaseExtractor(url).preview(), ("Book", "https://cdn.example.com/a.jpg"))
        for unsafe in ("data:image/png,abc", "file:///private", "https://user@example.com/a.jpg"):
            self.assertEqual(preview_fields("Book", unsafe), {"title": "Book"})

    async def test_only_reads_a_prefix_and_checks_redirects_before_following(self):
        async def chunks():
            yield b"a" * (PREVIEW_BYTES + 1)
            self.fail("Read past the preview budget")

        calls = []
        response = SimpleNamespace(status_code=200, headers={}, aiter_content=chunks)

        @asynccontextmanager
        async def stream(method, url, **kwargs):
            self.assertFalse(kwargs["allow_redirects"])
            calls.append(url)
            yield response

        url = "https://example.com/book"
        addresses = [(None, None, None, None, ("1.1.1.1", 443))]
        with patch("backend.plugins.preview.AsyncSession") as session, patch(
            "backend.core.streams.socket.getaddrinfo", return_value=addresses
        ):
            session.return_value.__aenter__.return_value.stream = stream
            _, body = await fetch_document(url)
            self.assertEqual(len(body), PREVIEW_BYTES)
            response.headers = {"content-type": "application/javascript; charset=UTF-8"}
            with self.assertRaises(ValueError):
                await fetch_document(url)
            _, body = await fetch_document(url, limit=4, content_types=("application/javascript",))
            self.assertEqual(body, b"aaaa")
            calls.clear()
            response.status_code = 302
            response.headers = {"location": "http://localhost/private"}
            with self.assertRaises(ValueError):
                await fetch_document(url)
            self.assertEqual(calls, [url])

    async def test_metadata_only_plugins(self):
        with patch("plugins.twitter.fetch_document", return_value=("", json.dumps({
            "code": 200, "tweet": {"author": {"screen_name": "author"}, "media": {"all": [
                {"type": "video", "thumbnail_url": "https://example.com/post.jpg"}
            ]}},
        }))) as fetch:
            result = await TwitterExtractor("https://x.com/author/status/123").preview()
            self.assertEqual(result, ("X.com - author", "https://example.com/post.jpg"))
            self.assertEqual(fetch.await_count, 1)
        with patch("plugins.allmanga.fetch_document", return_value=("", json.dumps({
            "data": {"manga": {"name": "Series", "thumbnail": "/s.jpg"}},
        }))) as fetch:
            result = await AllMangaExtractor("https://allmanga.to/manga/abc").preview()
            self.assertEqual(result, ("Series", "https://aln.youtube-anime.com/s.jpg"))
            self.assertNotIn("chapters", fetch.await_args.kwargs["payload"]["query"])

    async def test_hitomi_reads_gallery_metadata_instead_of_page_html(self):
        image_hash = "0" * 61 + "abc"
        gallery = "var galleryinfo = " + json.dumps({
            "title": "Book", "artists": [{"artist": "some one"}], "files": [{"hash": image_hash, "name": "1.jpg"}],
        })
        cover = f"https://tn.gold-usergeneratedcontent.net/webpbigtn/c/ab/{image_hash}.webp"
        origin = HitomiExtractor.ASSET_ORIGIN
        with patch("plugins.hitomi.fetch_document", return_value=("", gallery.encode())) as fetch:
            for url in ("https://hitomi.la/manga/book-english-12.html", "https://hitomi.la/reader/12.html#1"):
                self.assertEqual(await HitomiExtractor(url).preview(), ("Book by Some One (12)", cover))
                self.assertEqual(fetch.await_args.args, (f"{origin}/galleries/12.js",))
        collection = HitomiExtractor("https://hitomi.la/artist/some%20one-english.html")
        with patch("plugins.hitomi.fetch_document", side_effect=[
            ("", (12).to_bytes(4, "big")), ("", gallery.encode()),
        ]) as fetch:
            self.assertEqual(await collection.preview(), ("Some One", cover))
            self.assertEqual([call.args[0] for call in fetch.await_args_list], [
                f"{origin}/artist/some%20one-english.nozomi", f"{origin}/galleries/12.js",
            ])
        with patch("plugins.hitomi.fetch_document", side_effect=ValueError("Preview unavailable")):
            self.assertEqual(await collection.preview(), ("Some One", None))

    async def test_gallery_metadata_does_not_fetch_pages(self):
        gallery = {"id": 1, "title": {"english": "Book"}, "thumbnail": {"path": "a.jpg"},
                   "pages": [{"path": "page.jpg"}]}
        body = json.dumps({"body": json.dumps(gallery)})
        html = f'<script type="application/json" data-url="/api/v2/galleries/1">{body}</script>'
        plugin = NHentaiExtractor("https://nhentai.net/g/1/")
        with patch("backend.plugins.preview.fetch_document", return_value=(plugin.url, html.encode())):
            self.assertEqual(await plugin.preview(), ("Book (1)", "https://t.nhentai.net/a.jpg"))
        session = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(text=html)))
        self.assertEqual(await plugin.extract(session), ["https://i.nhentai.net/page.jpg"])
        plugin = EightMusesExtractor("https://8muses.io/g/1")
        with patch("backend.plugins.preview.fetch_document", return_value=(
            plugin.url, b'<script type="application/ld+json">{"name":"Book","numberOfPages":3}</script>'
        )):
            self.assertEqual(await plugin.preview(), ("Book (1)", "https://8muses.io/api/legacy-media/1/1?variant=thumbnail"))
        plugin = EHentaiExtractor("https://e-hentai.org/g/1/token/")
        with patch("backend.plugins.preview.fetch_document", return_value=(
            plugin.url, b'<h1 id="gn">Book</h1><div id="gd1"><div style="background:transparent url(/cover.jpg)"></div></div>'
        )):
            self.assertEqual(await plugin.preview(), ("Book (1)", "https://e-hentai.org/cover.jpg"))
