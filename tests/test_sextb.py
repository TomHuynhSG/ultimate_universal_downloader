import asyncio
import tempfile
import unittest
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from bs4 import BeautifulSoup
from playwright.async_api import TimeoutError as PlaywrightTimeout

from backend.core.downloader import _assign_unique_filenames, _item_filename
from backend.core.media import MediaProcessor
from backend.plugins.base import SourceUnavailable
from backend.plugins.manager import PluginManager
from plugins.sextb import (
    F4_CONSOLE_FIX,
    SexTBExtractor,
    _NoPlayableSource,
    _PlayerRefused,
    _movie_candidates,
    _movie_name,
    _movie_slug,
    _playlist_variant,
    _probe,
    _sources,
)


PAGE = """
<h1 class="film-info-title"><span>SNOS-234-RM</span>[LTX] Movie</h1>
<meta property="og:image" content="/poster.jpg">
<div class="episode-list">
  <button class="btn-player episode active" data-id="11">F4</button>
  <button class="btn-player episode" data-id="12">SW</button>
  <button class="btn-player episode" data-id="12">SW</button>
  <button class="btn-player episode" data-id="13" disabled>FL</button>
  <button class="btn-player episode disabled" data-id="16">DD</button>
  <button class="btn-player episode" data-id="17" aria-disabled="true">FL</button>
  <button class="btn-player episode" data-id="0">DD</button>
  <button class="btn-player vip" data-id="14">VIP 1</button>
  <button class="btn-player episode" data-id="15">ST</button>
</div>
<iframe id="IframeTrailer" data-src="https://example.org/trailer"></iframe>
"""
MASTER = """#EXTM3U
#EXT-X-STREAM-INF:BANDWIDTH=1000000,RESOLUTION=640x360
360.m3u8
#EXT-X-STREAM-INF:RESOLUTION=1280x720,BANDWIDTH=2500000
720.m3u8
#EXT-X-STREAM-INF:BANDWIDTH=4500000,RESOLUTION=1920x1080
1080.m3u8
"""


CHALLENGE = SimpleNamespace(status=403, headers={"cf-mitigated": "challenge"})


class SexTBTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch("plugins.sextb._sample_rate", return_value=100_000))

    def test_routing_movie_codes_and_opaque_slugs(self):
        manager = PluginManager()
        manager.load_plugins()
        for slug in ("mide-083-rm", "fsdss-483-rm", "unh7t5mn", "wuxdw8gly", "sero-0159-rm"):
            url = f"https://sextb.net/{slug}?ref=test"
            self.assertEqual(manager.get_extractor(url).__class__.__name__, "SexTBExtractor")
            self.assertEqual(_movie_slug(url), slug)
        self.assertIsNone(manager.get_extractor("https://notsextb.net/test"))
        for url in ("https://sextb.cc/finh-077-rm", "https://www.sextb.cc/e/finh-077-rm?ref=test"):
            self.assertEqual(manager.get_extractor(url).__class__.__name__, "SexTBExtractor")
            self.assertEqual(_movie_slug(url), "finh-077-rm")
        for url in (
            "https://sextb.net/", "https://sextb.net/../test", "https://sextb.net.example.org/a",
            "https://sextb.cc.example.org/a", "https://user@sextb.cc/test", "https://sextb.cc:123/a",
        ):
            with self.assertRaises(ValueError):
                _movie_slug(url)

    def test_only_unique_available_public_buttons_are_candidates(self):
        self.assertEqual(_sources(BeautifulSoup(PAGE, "html.parser")), {"11": "F4", "12": "SW", "15": "ST"})

    async def test_resolution_wins_across_mirrors_and_source_order_breaks_ties(self):
        page = MagicMock()
        page.goto = AsyncMock()
        page.is_closed.return_value = False
        page.locator.return_value.count = AsyncMock(return_value=5)
        button = page.locator.return_value.first
        button.wait_for = AsyncMock()
        button.count = AsyncMock(return_value=1)
        button.get_attribute = AsyncMock(return_value="episode active")
        buttons = "".join(
            f'<button class="episode" data-id="{index}">{label}</button>'
            for index, label in enumerate(["DD", "F4", "ST", "FL", "SW"], 1)
        )
        session = AsyncMock()
        session.get.return_value = SimpleNamespace(
            status_code=200, text=f'<div class="episode-list">{buttons}</div>'
        )
        visited = []
        plugin = SexTBExtractor("https://sextb.net/test", lambda info: visited.append(info["source"]))

        async def use_page(session, slug, sources, timeout):
            return await plugin._select_source(page, session, slug, sources, timeout)

        async def candidates(*args):
            label = visited[-1]
            for height in options.get(label, ()):
                yield {"url": f"https://example.org/{label}.mp4", "height": height}
            raise TimeoutError()

        order = ["F4", "SW", "FL", "ST", "DD"]
        cases = [
            ({"SW": [1080], "FL": [720], "ST": [720]}, "FL", 720, order),
            ({"SW": [480, 720], "FL": [720]}, "SW", 720, order),
            ({"SW": [1080], "DD": [480], "F4": [720]}, "F4", 720, order),
            ({"SW": [720], "FL": [720], "F4": [720]}, "F4", 720, order),
            ({"SW": [480], "ST": [1080], "DD": [1080]}, "ST", 1080, order),
            ({"SW": [360], "FL": [480], "DD": [480]}, "FL", 480, order),
        ]
        with (
            patch("plugins.sextb.get_settings", return_value={"request_timeout_seconds": 5}),
            patch.object(plugin, "_from_player", use_page),
            patch("plugins.sextb._movie_candidates", candidates),
        ):
            for options, winner, height, expected_order in cases:
                with self.subTest(options=options):
                    visited.clear()
                    item, = await plugin.extract(session)
                    self.assertEqual(visited, expected_order)
                    self.assertEqual(item["url"], f"https://example.org/{winner}.mp4")
                    self.assertEqual(item["height"], height)
                    self.assertTrue(all(c["height"] == height for c in item["alternatives"]))
                    self.assertEqual(item["filename"], "test.mp4")

    def test_playlist_selects_highest_lower_rendition_and_skips_4k(self):
        lower = MASTER.replace("1280x720", "854x480").replace("1920x1080", "3840x2160")
        self.assertEqual(_playlist_variant(lower), (480, "720.m3u8"))
        self.assertEqual(_playlist_variant("#EXTM3U\n#EXT-X-STREAM-INF:RESOLUTION=3840x2160\n4k.m3u8"), (None, None))

    async def test_opaque_slug_uses_movie_code_and_returns_one_file(self):
        plugin = SexTBExtractor("https://sextb.net/unh7t5mn")
        session = AsyncMock()
        session.get.return_value = SimpleNamespace(status_code=200, text=PAGE)
        item = {"url": "https://example.org/master.m3u8", "type": "hls", "height": 720}
        with patch("plugins.sextb.get_settings", return_value={"request_timeout_seconds": 10}), patch.object(
            plugin, "_from_player", return_value=[item]
        ) as player:
            result = await plugin.extract(session)
        player.assert_awaited_once_with(session, "unh7t5mn", {"11": "F4", "12": "SW", "15": "ST"}, 10)
        self.assertEqual(list(player.await_args.args[2].values()), ["F4", "SW", "ST"])
        self.assertEqual(plugin.thumbnail, "https://sextb.net/poster.jpg")
        self.assertEqual(plugin.title, "SNOS-234-RM [LTX] Movie")
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["filename"], "SNOS-234-RM [LTX] Movie.mp4")

    async def test_page_title_survives_player_lookup_and_filename_cleanup(self):
        title = "ABC-123-RM Decensored [LTX AI Uncensored] [Reducing Mosaic] A Long Title"
        html = PAGE + f'<meta property="og:title" content="{title}">'
        plugin = SexTBExtractor("https://sextb.cc/opaque123")
        session = AsyncMock()
        session.get.return_value = SimpleNamespace(status_code=200, text=html)
        seen = []

        async def player(*args):
            seen.append(plugin.title)
            return [{"url": "https://example.org/movie.mp4", "height": 720}]

        with patch("backend.plugins.preview.fetch_document", return_value=(
            "https://sextb.net/opaque123", html.encode()
        )), patch("plugins.sextb.get_settings", return_value={"request_timeout_seconds": 10}), patch.object(
            plugin, "_from_player", player
        ):
            preview, _ = await plugin.preview()
            item, = await plugin.extract(session)
        self.assertEqual((preview, seen, plugin.title), (title, [title], title))
        self.assertEqual(item["filename"], "ABC-123-RM [LTX] A Long Title.mp4")

    async def test_missing_page_preserves_previous_full_title(self):
        plugin = SexTBExtractor("https://sextb.net/opaque123")
        plugin.preview_title = "ABC-123-RM A Long Title"
        session = AsyncMock()
        session.get.return_value = SimpleNamespace(status_code=404)
        with self.assertRaises(SourceUnavailable):
            await plugin.extract(session)
        self.assertEqual(plugin.title, plugin.preview_title)

    async def test_automatic_retry_starts_with_another_mirror(self):
        plugin = SexTBExtractor("https://sextb.cc/unh7t5mn")
        plugin.retry_index = 1
        session = AsyncMock()
        session.get.return_value = SimpleNamespace(status_code=200, text=PAGE)
        settings = {"request_timeout_seconds": 10}
        with patch("plugins.sextb.get_settings", return_value=settings), patch.object(
            plugin, "_from_player", return_value=[{"url": "https://example.org/movie.mp4", "height": 480}]
        ) as player:
            items = await plugin.extract(session)
        session.get.assert_awaited_once_with("https://sextb.net/unh7t5mn", timeout=10, allow_redirects=False)
        self.assertEqual(list(player.await_args.args[2].values()), ["SW", "ST", "F4"])
        self.assertEqual(items[0]["filename"], "SNOS-234-RM [LTX] Movie.mp4")

    def test_only_specified_edition_labels_are_removed_anywhere_in_title(self):
        for html in (
            '<meta property="og:title" content="MIDE-083-RM [LTX] [Reducing Mosaic] Movie [English Subtitle]">',
            '<h1>MIDE-083-RM [english subtitle][LTX] Movie [Reducing  Mosaic]<br>Translation</h1>',
            '<h1>MIDE-083-RM [LTX] [Uncensored L**ked] Movie</h1>',
        ):
            with self.subTest(html=html):
                soup = BeautifulSoup(html, "html.parser")
                self.assertEqual(_movie_name(soup, "mide-083-rm")[1], "MIDE-083-RM [LTX] Movie.mp4")

    def test_filename_shortens_each_bracketed_ltx_label(self):
        html = (
            "<h1>JUR-040 Decensored [LTX AI Uncensored] Movie [LTX AI Uncensored] "
            "Decensored [LTX AI Uncensored]</h1>"
        )
        soup = BeautifulSoup(html, "html.parser")
        self.assertEqual(_movie_name(soup, "3vxu4ycdq")[1], "JUR-040 [LTX] Movie [LTX] [LTX].mp4")

    def test_gvh_filename_preserves_ltx_and_description(self):
        description = "Sex Appeal PA Chairman And Evil Brat Student Council Eimi Fukada"
        html = f'<meta property="og:title" content="GVH-025-RM [LTX] [Reducing Mosaic] {description}">'
        code, name = _movie_name(BeautifulSoup(html, "html.parser"), "gvh-025-rm")
        self.assertEqual(code, "GVH-025-RM")
        self.assertEqual(name, f"GVH-025-RM [LTX] {description}.mp4")

    def test_actress_prefix_uses_credit_order_and_preserves_title(self):
        description = (
            "Reverse PtoM Sex With Uncle Who Fills Pussy Dripping With Love Juice "
            "With Thick Cunnilingus And Insatiable Cock Hoshimiya Ichika"
        )
        html = """
            <script type="application/ld+json">
            {"@graph":[{"@type":"VideoObject","actor":[
                {"@type":"Person","name":"Ichika Hoshimiya"}
            ]}]}
            </script>
        """ + f'<meta property="og:title" content="JUR-374-RM [LTX] [Reducing Mosaic] {description}">'
        code, name = _movie_name(BeautifulSoup(html, "html.parser"), "1j5vftclr")
        self.assertEqual(code, "JUR-374-RM")
        self.assertEqual(name, f"[Ichika Hoshimiya] JUR-374-RM [LTX] {description}.mp4")

    async def test_multiple_credits_and_unavailable_movie_skip_browser(self):
        html = """
            <script type="application/ld+json">
            {"@graph":[{"@type":"VideoObject","actor":[
                {"name":"Aya Kisaki"}, {"name":"Reon Otowa"}, {"name":"Akari Asagiri"}
            ]}]}
            </script>
            <i class="favorite-actress" data-name="aya kisaki"></i>
            <h1>SW-168-RM [LTX] [Reducing Mosaic] Movie</h1>
            <div class="episode-list"><div class="coming-soon">Updating links</div></div>
        """
        soup = BeautifulSoup(html, "html.parser")
        code, filename = _movie_name(soup, "sw-168-rm")
        self.assertEqual(code, "SW-168-RM")
        self.assertEqual(filename, "[Aya Kisaki, Reon Otowa, Akari Asagiri] SW-168-RM [LTX] Movie.mp4")
        plugin = SexTBExtractor("https://sextb.net/sw-168-rm")
        session = AsyncMock()
        session.get.return_value = SimpleNamespace(status_code=200, text=html)
        with patch.object(plugin, "_from_player") as player:
            with self.assertRaisesRegex(SourceUnavailable, "updating this movie"):
                await plugin.extract(session)
        player.assert_not_awaited()
        session.get.assert_awaited_once()

    def test_large_cast_preserves_whole_names_and_movie_code(self):
        credits = "".join(
            f'<i class="favorite-actress" data-name="Credit {index}"></i>' for index in range(50)
        )
        soup = BeautifulSoup(f"<h1>ABC-123 Movie</h1>{credits}", "html.parser")
        filename = _movie_name(soup, "abc-123")[1]
        self.assertLessEqual(len(filename), 220)
        self.assertRegex(filename, r"^\[Credit 0(?:, Credit \d+)+, \.\.\.\] ABC-123.*\.mp4$")

    def test_actress_fallback_uses_movie_credit_and_ignores_unrelated_links(self):
        html = """
            <script type="application/ld+json">invalid</script>
            <a href="/actress/other">Other</a>
            <h1>ABC-123 Movie</h1>
            <i class="favorite-actress" data-name="First   Last"></i>
            <i class="favorite-actress" data-name="Another Name"></i>
        """
        soup = BeautifulSoup(html, "html.parser")
        self.assertEqual(_movie_name(soup, "abc-123")[1], "[First Last, Another Name] ABC-123 Movie.mp4")

    async def test_subtitled_edition_keeps_its_own_filename(self):
        plugin = SexTBExtractor("https://sextb.net/start-333-sub")
        session = AsyncMock()
        description = (
            "A careful life with Suzu, who has just started dating, and sometimes slow, "
            "sometimes passionately and at the mercy of her passionate, powerful girlfriend Honjo Suzu"
        )
        session.get.return_value = SimpleNamespace(
            status_code=200,
            text=PAGE + f'<meta property="og:title" content="START-333-SUB [English Subtitle] {description}">',
        )
        with patch("plugins.sextb.get_settings", return_value={"request_timeout_seconds": 10}), patch.object(
            plugin, "_from_player", return_value=[{"url": "https://example.org/movie.mp4", "height": 720}]
        ):
            result = await plugin.extract(session)
        expected = f"START-333-SUB {description}.mp4"
        self.assertEqual(result[0]["filename"], expected)
        _assign_unique_filenames(result)
        self.assertEqual(_item_filename(0, result[0]), expected)

    async def test_missing_sources_and_disabled_playwright(self):
        plugin = SexTBExtractor("https://sextb.net/unh7t5mn")
        session = AsyncMock()
        with patch("plugins.sextb.get_settings", return_value={
            "request_timeout_seconds": 10, "use_playwright": False
        }):
            session.get.return_value = SimpleNamespace(status_code=200, text="<html></html>")
            with self.assertRaisesRegex(RuntimeError, "public movie sources"):
                await plugin.extract(session)
            session.get.return_value = SimpleNamespace(status_code=200, text=PAGE)
            with self.assertRaisesRegex(RuntimeError, "Enable Playwright"):
                await plugin.extract(session)

    async def test_missing_and_failed_sources_fall_through(self):
        page = MagicMock()
        page.goto = AsyncMock()
        page.locator.return_value.count = AsyncMock(side_effect=[0, 3, 3])
        page.query_selector = AsyncMock(return_value=None)
        button = page.locator.return_value.first
        button.wait_for = AsyncMock()
        button.count = AsyncMock(side_effect=[0, 1, 1, 0])
        button.get_attribute = AsyncMock(return_value="episode")
        button.click = AsyncMock()
        plugin = SexTBExtractor("https://sextb.net/test")
        expected = {"url": "https://example.org/720.mp4", "height": 720}

        async def candidates(*args):
            if button.click.await_count == 1:
                raise TimeoutError()
            yield expected

        with patch("plugins.sextb._movie_candidates", candidates):
            result = await plugin._select_source(
                page, None, "test", {"1": "F4", "2": "DD", "3": "ST", "4": "SW"}, 10
            )
        self.assertEqual(result, [{**expected, "source": "ST"}])
        self.assertEqual(button.click.await_count, 2)
        self.assertEqual(page.goto.await_count, 2)

    async def test_stuck_switch_reloads_and_selects_requested_source_directly(self):
        plugin = SexTBExtractor("https://sextb.net/test")
        page = MagicMock()
        page.goto = AsyncMock()
        page.query_selector = AsyncMock(return_value=None)
        servers = MagicMock()
        servers.first.wait_for = AsyncMock()
        servers.count = AsyncMock(return_value=2)
        sw, fl, active = MagicMock(), MagicMock(), MagicMock()
        sw.first.count = AsyncMock(return_value=1)
        fl.first.count = AsyncMock(return_value=1)
        sw.first.get_attribute = AsyncMock(return_value="episode active")
        fl.first.get_attribute = AsyncMock(return_value="episode")
        fl.first.click = AsyncMock()
        active.first.wait_for = AsyncMock(side_effect=[PlaywrightTimeout("still SW"), None])
        page.locator.side_effect = {
            ".e-servers .episode": servers,
            '.e-servers .episode[data-id="1"]': sw,
            '.e-servers .episode[data-id="2"]': fl,
            '.e-servers .episode[data-id="2"].active': active,
        }.__getitem__
        item = {"url": "https://example.org/fl.m3u8", "height": 720}
        attempts = []

        async def candidates(*args):
            attempts.append(page.goto.await_count)
            if len(attempts) == 1:
                raise TimeoutError()
            yield item

        with patch("plugins.sextb._movie_candidates", candidates):
            result = await plugin._select_source(page, None, "test", {"1": "SW", "2": "FL"}, 30)
        self.assertEqual(attempts, [1, 2])
        self.assertEqual(result, [{**item, "source": "FL"}])
        self.assertEqual(fl.first.click.await_count, 2)
        self.assertEqual(active.first.wait_for.await_count, 2)
        sw.first.get_attribute.assert_awaited_once()

    async def test_failed_switch_reload_preserves_earlier_candidate(self):
        plugin = SexTBExtractor("https://sextb.net/test")
        page = MagicMock()
        page.goto = AsyncMock(side_effect=[None, PlaywrightTimeout("reload timed out")])
        page.is_closed.return_value = False
        page.query_selector = AsyncMock(return_value=None)
        page.locator.return_value.count = AsyncMock(return_value=2)
        button = page.locator.return_value.first
        button.wait_for = AsyncMock(side_effect=[None, PlaywrightTimeout("still SW")])
        button.count = AsyncMock(return_value=1)
        button.get_attribute = AsyncMock(side_effect=["episode active", "episode"])
        button.click = AsyncMock()
        item = {"url": "https://example.org/sw.m3u8", "height": 720}

        async def candidates(*args):
            yield item

        with patch("plugins.sextb._movie_candidates", candidates):
            result = await plugin._select_source(page, None, "test", {"1": "SW", "2": "FL"}, 30)
        self.assertEqual(page.goto.await_count, 2)
        self.assertEqual(result, [{**item, "source": "SW"}])

    async def test_empty_player_retries_primary_sources_in_independent_contexts(self):
        plugin = SexTBExtractor("https://sextb.net/test")
        sources = {"1": "SW", "2": "FL", "3": "F4", "4": "DD"}
        with (
            patch("plugins.sextb.async_playwright") as playwright,
            patch.object(plugin, "_select_source") as select,
        ):
            browser = MagicMock()
            playwright.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
            pages = [MagicMock() for _ in range(4)]
            for page in pages:
                page.is_closed.return_value = False
                page.add_init_script = AsyncMock()
                page.close = AsyncMock()
            browser.new_page = AsyncMock(side_effect=pages)
            browser.close = AsyncMock()
            item = {"source": "FL", "url": "https://example.org/fl.m3u8", "height": 720}
            select.side_effect = [
                _NoPlayableSource("empty", detail="timeout"),
                _NoPlayableSource("SW failed"),
                [item],
                SourceUnavailable("F4 page unavailable", retryable=True),
            ]
            result = await plugin._from_player(None, "test", sources, 30)
        self.assertEqual(result, [item])
        self.assertEqual(select.await_args_list[0].args, (pages[0], None, "test", sources, 30))
        for index, label in enumerate(("SW", "FL", "F4"), 1):
            self.assertEqual(select.await_args_list[index].args, (
                pages[index], None, "test", {str(index): label}, 18
            ))
        for page in pages:
            page.add_init_script.assert_awaited_once_with(F4_CONSOLE_FIX)
            page.close.assert_awaited_once()
        browser.close.assert_awaited_once()

    async def test_exhausted_player_retry_does_not_trigger_another_metadata_lookup(self):
        plugin = SexTBExtractor("https://sextb.net/test")
        with (
            patch("plugins.sextb.async_playwright") as playwright,
            patch.object(plugin, "_select_source", side_effect=_NoPlayableSource("empty", retryable=True)) as select,
        ):
            browser = MagicMock()
            playwright.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
            browser.new_page = AsyncMock(return_value=MagicMock(add_init_script=AsyncMock()))
            browser.close = AsyncMock()
            with self.assertRaises(SourceUnavailable) as error:
                await plugin._from_player(None, "test", {"1": "SW"}, 30)
        self.assertEqual(select.await_count, 2)
        self.assertFalse(error.exception.retryable)

    async def test_refused_and_damaged_mirrors_are_reported_without_fresh_attempts(self):
        plugin = SexTBExtractor("https://sextb.net/test")
        visited = []
        plugin.progress_callback = lambda info: visited.append(info["source"])
        page = MagicMock()
        page.goto = AsyncMock()
        page.add_init_script = AsyncMock()
        page.close = AsyncMock()
        page.is_closed.return_value = False
        page.locator.return_value.count = AsyncMock(return_value=3)
        button = page.locator.return_value.first
        button.wait_for = AsyncMock()
        button.count = AsyncMock(return_value=1)
        button.get_attribute = AsyncMock(return_value="episode active")
        playable = False

        async def candidates(*args):
            if visited[-1] == "F4":
                raise _PlayerRefused("does not allow automated browsers", retryable=True)
            if visited[-1] == "SW" or playable:
                yield {"url": f"https://example.org/{visited[-1]}.m3u8", "type": "hls", "height": 720}
            else:
                raise TimeoutError()

        async def has_gaps(session, item, timeout):
            return "SW" in item["url"]

        with (
            patch("plugins.sextb.async_playwright") as playwright,
            patch("plugins.sextb._movie_candidates", candidates),
            patch("plugins.sextb._has_gaps", has_gaps),
        ):
            browser = MagicMock()
            playwright.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
            browser.new_page = AsyncMock(return_value=page)
            browser.close = AsyncMock()
            sources = {"1": "F4", "2": "SW", "3": "FL"}
            with self.assertRaises(SourceUnavailable) as error:
                await plugin._from_player(None, "test", sources, 30)
            self.assertEqual(visited, ["F4", "SW", "FL", "FL"])
            self.assertIn("F4 does not allow automated browsers", str(error.exception))
            self.assertIn("SW is missing parts of the video", str(error.exception))
            # The damaged 720p copy must not cut FL's time short.
            self.assertIn("FL no playlist or MP4 after 30s", error.exception.detail)
            self.assertFalse(error.exception.retryable)

            playable = True
            result = await plugin._from_player(None, "test", sources, 30)
        self.assertEqual([item["source"] for item in result], ["FL"])

    async def test_browser_check_is_asked_once_and_remembered_or_reported(self):
        page = MagicMock()
        for name in ("add_init_script", "bring_to_front", "close"):
            setattr(page, name, AsyncMock())
        page.is_closed.return_value = False
        page.goto = AsyncMock(side_effect=[CHALLENGE, None, CHALLENGE])
        passed = {"name": "cf_clearance", "value": "passed", "domain": ".sextb.net", "path": "/"}
        page.context.cookies = AsyncMock(return_value=[passed, {"name": "session", "value": "ignored"}])
        page.context.add_cookies = AsyncMock()
        button = page.locator.return_value.first
        button.wait_for = AsyncMock()
        button.count = AsyncMock(return_value=1)
        button.get_attribute = AsyncMock(return_value="episode active")
        item = {"url": "https://example.org/f4.m3u8", "height": 720}

        async def candidates(*args):
            yield item

        with (
            patch("plugins.sextb.async_playwright") as playwright,
            patch("plugins.sextb._movie_candidates", candidates),
            patch("plugins.sextb._clearance", []),
        ):
            browser = MagicMock()
            playwright.return_value.__aenter__.return_value.chromium.launch = AsyncMock(return_value=browser)
            browser.new_page = AsyncMock(return_value=page)
            browser.close = AsyncMock()

            async def find():
                return await SexTBExtractor("https://sextb.net/test")._from_player(None, "test", {"1": "F4"}, 30)

            self.assertEqual(await find(), [{**item, "source": "F4"}])
            self.assertEqual(button.wait_for.await_args_list[0].kwargs["timeout"], 90_000)
            page.context.add_cookies.assert_not_awaited()
            # The next movie starts with the cookie and is not asked again.
            self.assertEqual(await find(), [{**item, "source": "F4"}])
            page.context.add_cookies.assert_awaited_once_with([passed])
            page.bring_to_front.assert_awaited_once()

            # Nobody answered: say so instead of reopening the same check.
            browser.new_page.reset_mock()
            button.wait_for.side_effect = PlaywrightTimeout("still checking")
            with self.assertRaisesRegex(SourceUnavailable, "Verify you are human") as error:
                await find()
            self.assertFalse(error.exception.retryable)
            browser.new_page.assert_awaited_once()

    async def test_browser_check_is_skipped_when_a_mirror_already_works(self):
        page = MagicMock()
        page.goto = AsyncMock(side_effect=[None, CHALLENGE])
        page.bring_to_front = AsyncMock()
        page.query_selector = AsyncMock(return_value=None)
        page.locator.return_value.count = AsyncMock(return_value=2)
        button = page.locator.return_value.first
        button.wait_for = AsyncMock(side_effect=[None, PlaywrightTimeout("still F4")])
        button.count = AsyncMock(return_value=1)
        button.get_attribute = AsyncMock(side_effect=["episode active", "episode"])
        button.click = AsyncMock()
        item = {"url": "https://example.org/f4.m3u8", "height": 720}

        async def candidates(*args):
            yield item

        with patch("plugins.sextb._movie_candidates", candidates):
            result = await SexTBExtractor("https://sextb.net/test")._select_source(
                page, None, "test", {"1": "F4", "2": "SW", "3": "FL"}, 30
            )
        self.assertEqual(result, [{**item, "source": "F4"}])
        self.assertEqual(page.goto.await_count, 2)
        page.bring_to_front.assert_not_awaited()

    async def test_time_spent_on_browser_check_does_not_use_the_mirror_deadline(self):
        page = MagicMock()
        page.goto = AsyncMock(side_effect=[None, CHALLENGE])
        page.bring_to_front = AsyncMock()
        page.context.cookies = AsyncMock(return_value=[])
        page.query_selector = AsyncMock(return_value=None)
        page.locator.return_value.count = AsyncMock(return_value=2)
        button = page.locator.return_value.first
        button.count = AsyncMock(return_value=1)
        button.get_attribute = AsyncMock(side_effect=["episode active", "episode", "episode"])
        button.click = AsyncMock()
        # Initial page, failed switch, the user's check, reloaded page, switch.
        steps = iter([None, PlaywrightTimeout("still SW"), "check", None, None])

        async def wait_for(**kwargs):
            step = next(steps)
            if step == "check":
                await asyncio.sleep(0.7)
            elif step:
                raise step

        button.wait_for = wait_for
        item = {"url": "https://example.org/fl.m3u8", "height": 720}
        attempts = []

        async def candidates(*args):
            attempts.append(args)
            if len(attempts) == 1:
                raise TimeoutError()
            yield item

        with (
            patch("plugins.sextb._movie_candidates", candidates),
            patch("plugins.sextb._clearance", []),
        ):
            result = await SexTBExtractor("https://sextb.net/test")._select_source(
                page, None, "test", {"1": "SW", "2": "FL"}, 0.5
            )
        self.assertEqual(result, [{**item, "source": "FL"}])
        page.bring_to_front.assert_awaited_once()

    async def test_player_that_rejects_automation_stops_waiting(self):
        frame = MagicMock()
        frame.is_detached.return_value = False
        frame.url = "https://example.org/embed"
        frame.locator.return_value.evaluate_all = AsyncMock(return_value=[])
        frame.get_by_text.return_value.count = AsyncMock(return_value=1)
        with patch("plugins.sextb._player_frame", return_value=frame):
            with self.assertRaises(_PlayerRefused):
                await asyncio.wait_for(anext(_movie_candidates(MagicMock(), None, [], 10)), timeout=2)

    async def test_playlist_arriving_during_covered_play_click_is_used(self):
        old_frame = MagicMock()
        frame = MagicMock()
        frame.is_detached.return_value = False
        frame.url = "https://example.org/embed"
        frame.locator.return_value.evaluate_all = AsyncMock(return_value=[])
        frame.get_by_text.return_value.count = AsyncMock(return_value=0)
        play = frame.locator.return_value.first
        play.is_visible = AsyncMock(return_value=True)
        master = "https://example.org/master.m3u8"
        request = AsyncMock()
        request.all_headers.return_value = {
            "referer": "https://example.org/", "origin": "https://example.org",
            "user-agent": "Media client", "cookie": "ignored", "authorization": "ignored",
        }
        playlists = [(old_frame, "https://example.org/old.m3u8", None)]

        async def covered_button(**kwargs):
            playlists.append((frame, master, request))
            raise PlaywrightTimeout("overlay intercepts pointer events")

        play.click = AsyncMock(side_effect=covered_button)
        item = {"url": master, "height": 720, "type": "hls"}
        with (
            patch("plugins.sextb._player_frame", side_effect=[old_frame, frame, frame]),
            patch("plugins.sextb._probe", return_value=item) as probe,
            patch("plugins.sextb.PLAY_GRACE_SECONDS", 0),
            patch("plugins.sextb.asyncio.sleep", new=AsyncMock()),
        ):
            result = await asyncio.wait_for(
                anext(_movie_candidates(MagicMock(), None, playlists, 10, old_frame)), timeout=2
            )
        self.assertEqual(result, item)
        old_frame.locator.assert_not_called()
        play.click.assert_awaited_once()
        self.assertIn("button.player-start", frame.locator.call_args.args[0])
        probe.assert_awaited_once_with(
            None, master, "https://example.org/", 10,
            player_headers={"Origin": "https://example.org", "User-Agent": "Media client"},
        )

    async def test_player_accepts_plain_text_master_but_ignores_unrelated_text(self):
        plugin = SexTBExtractor("https://sextb.net/test")
        page = MagicMock()
        page.goto = AsyncMock()
        button = page.locator.return_value.first
        button.wait_for = AsyncMock()
        button.count = AsyncMock(return_value=1)
        button.get_attribute = AsyncMock(return_value="episode active")
        frame = MagicMock()
        request = AsyncMock()
        master = "https://cdn.example/movie/playlist.txt?expires=123"

        async def candidates(page, session, playlists, timeout, previous):
            observe = page.on.call_args.args[1]
            for url in ("https://cdn.example/file.txt", master):
                observe(SimpleNamespace(
                    status=200, url=url, frame=frame, request=request, from_service_worker=False,
                    headers={"content-type": "text/plain; charset=utf-8"},
                ))
            self.assertEqual(playlists, [(frame, master, request)])
            yield {"url": master, "type": "hls", "height": 720}

        with patch("plugins.sextb._movie_candidates", candidates):
            items = await plugin._select_source(page, None, "test", {"1": "F4"}, 10)
        self.assertEqual(items[0]["source"], "F4")

    async def test_probe_checks_public_master_and_preserves_referer(self):
        async def chunks():
            yield MASTER[:50].encode()
            yield MASTER[50:].encode()

        @asynccontextmanager
        async def stream(*args, **kwargs):
            self.assertEqual(kwargs["headers"], {"Referer": "https://example.org/player"})
            yield SimpleNamespace(status_code=200, aiter_content=chunks)

        url = "https://example.org/master.m3u8"
        session = SimpleNamespace(stream=stream)
        with patch("plugins.sextb._public_media", return_value=True):
            item = await _probe(session, url, "https://example.org/player", 10)
        self.assertEqual(item["url"], url)
        self.assertEqual(item["height"], 720)
        self.assertEqual(item["type"], "hls")
        self.assertEqual(item["_variant_url"], "https://example.org/720.m3u8")
        self.assertEqual(_playlist_variant(MASTER.replace("1280x720", "854x480")), (1080, "1080.m3u8"))
        self.assertEqual(_playlist_variant("<html>720p</html>"), (None, None))
        for url in ("file:///movie", "http://127.0.0.1/a", "http://user@host/a"):
            self.assertIsNone(await _probe(None, url, "https://example.org/player", 10))

    async def test_direct_mp4_probe_rejects_html_and_inaccessible_files(self):
        url = "https://example.org/video.mp4"
        referer = "https://example.org/player"
        session = AsyncMock()
        session.head.side_effect = [
            SimpleNamespace(status_code=403, headers={}),
            SimpleNamespace(status_code=200, headers={"content-type": "text/html"}),
            SimpleNamespace(status_code=200, headers={"content-type": "video/mp4"}),
        ]
        with patch("plugins.sextb._public_media", return_value=True):
            self.assertIsNone(await _probe(session, url, referer, 10, mp4_height=720))
            self.assertIsNone(await _probe(session, url, referer, 10, mp4_height=720))
            self.assertEqual(
                await _probe(session, url, referer, 10, mp4_height=1080),
                {"url": url, "referer": referer, "height": 1080},
            )

    def test_master_download_selects_exact_height_with_audio(self):
        with tempfile.TemporaryDirectory() as folder, patch("backend.core.media.yt_dlp.YoutubeDL") as downloader:
            def download(urls):
                Path(downloader.call_args.args[0]["outtmpl"]).write_bytes(b"video")
                return 0

            downloader.return_value.__enter__.return_value.download.side_effect = download
            output = Path(folder) / "out.mp4"
            MediaProcessor.download_video("https://example.org/master.m3u8", output, height=720)
            self.assertEqual(output.read_bytes(), b"video")
        self.assertEqual(
            downloader.call_args.args[0]["format"],
            "bestvideo[height=720]+bestaudio/best[height=720]",
        )
        self.assertFalse(downloader.call_args.args[0]["skip_unavailable_fragments"])
        self.assertEqual(downloader.call_args.args[0]["fragment_retries"], 2)
