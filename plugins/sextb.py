"""Select a public SexTB movie by media validity, resolution and mirror preference."""

import asyncio
import ipaddress
import json
import re
import socket
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from playwright.async_api import (
    Error as PlaywrightError,
    TimeoutError as PlaywrightTimeout,
    async_playwright,
)

from backend.core.config import get_settings
from backend.core.paths import MAX_MOVIE_FILENAME_LENGTH, sanitize_component, sanitize_filename
from backend.core.streams import image_length, open_stream
from backend.plugins.base import BaseExtractor, InvalidVideoURL, SourceUnavailable
from backend.plugins.hls import hls_headers, playlist_variants, read_playlist as _playlist
from backend.plugins.preview import page_preview, parse_page
from backend.plugins.utils import bounded_map


EPISODES = ".episode-list .episode[data-id], .e-servers .episode[data-id]"
SAMPLE_BYTES = 128 * 1024
SAMPLE_SECONDS = 5
SPOT_CHECKS = 16
SPOT_CHECK_BYTES = 4 * 1024
SPOT_CHECK_SECONDS = 10
COMPARABLE_RATE = 0.8
PLAY_GRACE_SECONDS = 1.5
SWITCH_TIMEOUT_MS = 5000
VERIFY_SECONDS = 90
SOURCE_ORDER = {"F4": 0, "SW": 1, "FL": 2, "ST": 3, "DD": 4}
PRIMARY_SOURCES = {"SW", "FL", "F4"}
MOVIE_HOSTS = ("sextb.net", "sextb.cc")
# F4 times console.table to detect open developer tools. The call is also slow
# under Playwright with no tools open, so skip it, and only on F4's own pages.
F4_CONSOLE_FIX = r"""
if (/(^|\.)f4[a-z]+\.[a-z]+$/.test(location.hostname)) console.table = () => {};
"""
EDITION_LABELS = re.compile(
    r"\[\s*(?:Reducing\s+Mosaic|English\s+Subtitle|Uncensored\s+L\*\*ked)\s*\]", re.I
)
# Cookie from a browser check the user completed. Never written to disk.
_clearance = []


class _NoPlayableSource(SourceUnavailable):
    """The player loaded, but none of the listed mirrors returned a stream."""


class _NeedsVerification(SourceUnavailable):
    """Cloudflare wants a person to confirm the browser before showing the player."""


class _PlayerRefused(SourceUnavailable):
    """The player loaded, but declined to run in an automated browser."""


class _InvalidSegment(Exception):
    """A mirror returned a placeholder in place of an HLS segment."""


def _movie_slug(url):
    parsed = urlsplit(url)
    match = re.fullmatch(r"/(?:e/)?([a-zA-Z0-9_-]+)/?", parsed.path)
    if (
        parsed.scheme not in {"http", "https"}
        or (parsed.hostname or "").removeprefix("www.") not in MOVIE_HOSTS
        or not _web_url(url)
        or not match
    ):
        raise InvalidVideoURL("Use a SexTB movie page URL.")
    return match.group(1)


def _web_url(url):
    try:
        parts = urlsplit(url)
        return (
            parts.scheme in {"http", "https"}
            and bool(parts.hostname)
            and parts.username is None
            and parts.port in {None, 80, 443}
            and not re.search(r"[\\\s]", url)
        )
    except ValueError:
        return False


def _movie_credits(soup):
    # Preserve the order from the movie's cast, not unrelated links on the page.
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.get_text())
        except json.JSONDecodeError:
            continue
        entries = data.get("@graph", data) if isinstance(data, dict) else data
        for entry in entries if isinstance(entries, list) else [entries]:
            if not isinstance(entry, dict) or entry.get("@type") != "VideoObject":
                continue
            actors = entry.get("actor", [])
            for actor in actors if isinstance(actors, list) else [actors]:
                yield actor.get("name") if isinstance(actor, dict) else actor
            break
    for credit in soup.select(".favorite-actress[data-name]"):
        yield credit["data-name"]


def _cast_prefix(soup, identifier):
    names = {}
    for credit in _movie_credits(soup):
        if isinstance(credit, str):
            name = sanitize_component(" ".join(credit.split()), fallback="", max_length=80)
            if name:
                names.setdefault(name.casefold(), name)
    # Keep the brackets and movie code intact even for unusually large casts.
    budget = MAX_MOVIE_FILENAME_LENGTH - len(f"[] {identifier}.mp4")
    cast = ", ".join(names.values())
    if len(cast) > budget:
        cast = cast[:budget - 5].rsplit(", ", 1)[0] + ", ..."
    return f"[{cast}] " if cast else ""


def _movie_name(soup, slug):
    # The heading may repeat the title in another language after a line break.
    metadata = soup.select_one('meta[property="og:title"][content]')
    name = metadata["content"].strip() if metadata else ""
    if not name:
        heading = soup.select_one("h1.film-info-title, h1")
        if heading:
            for br in heading.select("br"):
                br.replace_with("\n")
            name = heading.get_text(" ", strip=False).strip().split("\n", 1)[0]
    name = " ".join(EDITION_LABELS.sub(" ", name).split())
    code = re.match(r"[a-z0-9]+-\d+(?:-(?:RM|SUB))*\b", name, re.I)
    identifier = code.group().upper() if code else slug
    description = name[code.end():] if code else name
    description = description.strip(" -")
    stem = f"{_cast_prefix(soup, identifier)}{identifier} {description}".strip()
    stem = stem.replace("Decensored [LTX AI Uncensored]", "[LTX]")
    stem = stem.replace("[LTX AI Uncensored]", "[LTX]")
    return identifier, sanitize_filename(f"{stem}.mp4", max_length=MAX_MOVIE_FILENAME_LENGTH)


async def _public_media(url):
    if not _web_url(url):
        return False
    try:
        addresses = await asyncio.get_running_loop().getaddrinfo(
            urlsplit(url).hostname, None, type=socket.SOCK_STREAM
        )
        return bool(addresses) and all(
            ipaddress.ip_address(address[4][0]).is_global for address in addresses
        )
    except (OSError, ValueError):
        return False


def _sources(soup):
    """Use the actual page order and omit account-only and disabled buttons."""
    sources = {}
    for button in soup.select(EPISODES):
        label = button.get_text(" ", strip=True)
        episode = button["data-id"]
        if (
            episode.isdecimal() and episode.strip("0")
            and label
            and not label.upper().startswith("VIP")
            and not button.has_attr("disabled")
            and button.get("aria-disabled") != "true"
            and not {"disabled", "vip"}.intersection(button.get("class", []))
        ):
            sources.setdefault(episode, label)
    return sources


def _quality_key(height):
    # Prefer 720p. Among the remaining options up to 1080p, higher wins.
    return height == 720, height


def _playlist_variant(text):
    variants = ((h, uri) for h, uri in playlist_variants(text) if h and h <= 1080)
    return max(variants, key=lambda pair: _quality_key(pair[0]), default=(None, None))


async def _segments(session, item, timeout):
    variant = item.get("_variant_url")
    if not variant or not await _public_media(variant):
        return []
    playlist = await _playlist(
        session, variant, item["referer"], timeout, player_headers=item.get("player_headers")
    )
    if not playlist.startswith("#EXTM3U"):
        return []
    return [
        urljoin(variant, line) for line in map(str.strip, playlist.splitlines())
        if line and not line.startswith("#")
    ]


async def _sample_urls(session, item, timeout):
    if item.get("type") != "hls":
        return [item["url"]]
    segments = await _segments(session, item, timeout)
    # The opening segment can be cached and much faster than the rest.
    return list(dict.fromkeys((segments[0], segments[len(segments) // 2]))) if segments else []


def _media_prefix(sample):
    """Recognize MPEG-TS packet boundaries or an ISO BMFF box in a bounded sample."""
    if len(sample) >= 3 * 188 and sample[0] == sample[188] == sample[376] == 0x47:
        return True
    return (
        len(sample) >= 16
        and 8 <= int.from_bytes(sample[:4], "big") <= len(sample)
        and sample[4:8] in (b"ftyp", b"styp", b"sidx", b"moof", b"emsg")
    )


async def _read_prefix(session, url, item, timeout, limit):
    """Read up to limit bytes of a media file, or None if the server sends something else."""
    headers = hls_headers(item["referer"], item.get("player_headers"))
    headers["Range"] = f"bytes=0-{limit - 1}"
    async with open_stream(
        session, "GET", url, headers=headers, timeout=timeout, allow_redirects=False
    ) as response:
        content_type = response.headers.get("content-type", "").lower()
        if response.status_code not in (200, 206) or content_type.startswith(
            ("text/html", "application/json")
        ):
            return None
        sample = bytearray()
        async for chunk in response.aiter_content():
            sample.extend(chunk[:limit - len(sample)])
            if len(sample) == limit:
                break
    return sample


async def _has_gaps(session, item, timeout):
    """Spot-check the whole film for segments that are only an image.

    A mirror can lose half of its segments this way while its playlist, its
    opening and most individual samples still look valid.
    """
    async def is_gap(url):
        if not await _public_media(url):
            return False
        sample = await _read_prefix(session, url, item, timeout, SPOT_CHECK_BYTES)
        # A full prefix may just be a larger image in front of the video.
        return bool(sample) and len(sample) < SPOT_CHECK_BYTES and image_length(sample) == len(sample)

    try:
        async with asyncio.timeout(min(timeout, SPOT_CHECK_SECONDS)):
            segments = await _segments(session, item, timeout)
            step = max(1, len(segments) / SPOT_CHECKS)
            picks = [segments[int(n * step)] for n in range(min(SPOT_CHECKS, len(segments)))]
            results = await bounded_map(picks, is_gap, limit=4, return_exceptions=True)
    except Exception:
        # A slow or failed check says nothing about the content. The download
        # itself still stops at the first missing segment.
        return False
    return any(result is True for result in results)


async def _sample_rate(session, item, timeout):
    """Time bounded media prefixes in memory under one transfer deadline."""
    received = 0
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(min(timeout, SAMPLE_SECONDS)):
            urls = await _sample_urls(session, item, timeout)
        started = loop.time()
        async with asyncio.timeout(min(timeout, SAMPLE_SECONDS)):
            for url in urls:
                if not await _public_media(url):
                    return None
                sample = await _read_prefix(session, url, item, timeout, SAMPLE_BYTES)
                if sample is None:
                    return None
                # F4 labels MPEG-TS as image/png. Some other mirrors prepend
                # a PNG or WebP to the packets or send just that image.
                wrapper = image_length(sample)
                if wrapper:
                    if not _media_prefix(sample[wrapper:]):
                        raise _InvalidSegment
                    item["fallback_only"] = True
                elif not _media_prefix(sample):
                    # An opaque or encrypted segment can still work in
                    # yt-dlp, but its byte count cannot verify the mirror.
                    return None
                received += len(sample)
    except _InvalidSegment:
        raise
    except Exception:
        # An interrupted second sample shouldn't promote a fast first one.
        return None
    return int(received / max(loop.time() - started, 0.001)) if received else None


async def _rank_sources(session, candidates, timeout):
    """Sample serially so mirrors do not compete for the same connection."""
    pending = []
    verified_height = None
    for item in sorted(candidates, key=lambda c: _quality_key(c["height"]), reverse=True):
        if verified_height and item["height"] != verified_height:
            break
        if len(candidates) > 1 or item.get("type") == "hls":
            try:
                item["sample_bps"] = await _sample_rate(session, item, timeout)
            except _InvalidSegment:
                continue
            if not item["sample_bps"]:
                item["fallback_only"] = True
            if not item.get("fallback_only"):
                verified_height = item["height"]
        item.pop("_variant_url", None)
        pending.append(item)
    if not pending:
        raise SourceUnavailable("SexTB mirrors returned placeholder images instead of video. Try again later.")
    # Keep alternatives at the same resolution. Prefer a confirmed stream
    # over a higher-priority resolution that only advertised a playlist.
    height = verified_height or next(
        (item["height"] for item in pending if item.get("sample_bps")), pending[0]["height"]
    )
    pending = [item for item in pending if item["height"] == height]
    ranked = []
    while pending:
        # F4 sustained a full transfer even when other mirrors sampled faster.
        verified = [c for c in pending if not c.get("fallback_only")]
        pool = [c for c in verified if c.get("source", "").upper() == "F4"] or verified or pending
        fastest = max(item.get("sample_bps") or 0 for item in pool)
        selected = next(
            item for item in pool if (item.get("sample_bps") or 0) >= fastest * COMPARABLE_RATE
        )
        pending.remove(selected)
        ranked.append(selected)
    return ranked


async def _probe(session, url, referer, timeout, *, mp4_height=None, player_headers=None):
    """Check that the core can access this rendition without browser state."""
    if not await _public_media(url) or not _web_url(referer):
        return None
    headers = {"Referer": referer}
    item = {"url": url, "referer": referer}
    if mp4_height is not None:
        response = await session.head(url, headers=headers, timeout=timeout, allow_redirects=False)
        if response.status_code == 200 and response.headers.get("content-type", "").lower().startswith(
            ("video/mp4", "application/octet-stream")
        ):
            return {**item, "height": mp4_height}
        return None

    if player_headers:
        item["player_headers"] = player_headers
    height, variant = _playlist_variant(
        await _playlist(session, url, referer, timeout, player_headers=player_headers)
    )
    if height:
        return {**item, "type": "hls", "height": height, "_variant_url": urljoin(url, variant)}
    return None


async def _player_frame(page):
    iframe = await page.query_selector("#player iframe")
    if iframe:
        return await iframe.content_frame()
    if await page.query_selector("#player video"):
        return page.main_frame
    return None


async def _movie_candidates(page, session, playlists, timeout, previous=None):
    """Yield verified options as they appear in the selected player."""
    tried = set()
    play_after = {}
    loop = asyncio.get_running_loop()
    while True:
        frame = await _player_frame(page)
        # Switching servers is asynchronous. The old iframe can still be
        # visible for several seconds after the new button has been clicked.
        if frame and frame != previous and not frame.is_detached() and _web_url(frame.url):
            play_after.setdefault(frame, loop.time() + PLAY_GRACE_SECONDS)
            for owner, url, request in list(playlists):
                if owner != frame or url in tried:
                    continue
                tried.add(url)
                # Chromium can omit Origin from request.headers. Retain only
                # these playback fields, never browser cookies or credentials.
                request_headers = await request.all_headers()
                referer = request_headers.get("referer") or frame.url
                player_headers = {
                    name: request_headers[name.lower()]
                    for name in ("User-Agent", "Origin") if name.lower() in request_headers
                }
                item = await _probe(session, url, referer, timeout, player_headers=player_headers)
                if item:
                    yield item

            try:
                selector = "#player video" if frame == page.main_frame else "video"
                videos = await frame.locator(selector).evaluate_all(
                    "vs => vs.map(v => ({src:v.currentSrc, height:v.videoHeight, duration:v.duration}))"
                )
                for media in videos:
                    url = media["src"]
                    if (
                        0 < media["height"] <= 1080 and (media["duration"] or 0) >= 300
                        and _web_url(url) and url not in tried
                    ):
                        tried.add(url)
                        item = await _probe(session, url, frame.url, timeout, mp4_height=media["height"])
                        if item:
                            yield item

                # F4 shows this notice instead of a video. Waiting won't help.
                if await frame.get_by_text("Developer tools are not allowed").count():
                    raise _PlayerRefused("does not allow automated browsers", retryable=True)

                # Some players preload their playlist while a play control is
                # covered. Never discard those responses on an optional click.
                if loop.time() >= play_after[frame]:
                    play = frame.locator(
                        "button.player-start, .vjs-big-play-button, .jw-display-icon-display, "
                        "button[aria-label='Play'], .plyr__control--overlaid"
                    ).first
                    if await play.is_visible():
                        play_after[frame] = float("inf")
                        await play.click(timeout=750)
            except PlaywrightTimeout:
                pass
            except PlaywrightError as exc:
                if not frame.is_detached() and "context was destroyed" not in str(exc).lower():
                    raise
        await asyncio.sleep(0.35)


class SexTBExtractor(BaseExtractor):
    URLS = list(MOVIE_HOSTS)
    flat_directory = True
    retry_metadata = True

    def __init__(self, url, progress_callback=None):
        super().__init__(url, progress_callback)
        # Mirrors that answered but cannot supply this movie, by episode ID.
        self.unusable = {}

    def needs_title_refresh(self, title):
        return bool(re.fullmatch(r"SexTB - [\w-]+", title or ""))

    async def preview(self):
        return await page_preview(f"https://sextb.net/{_movie_slug(self.url)}")

    async def extract(self, session):
        slug = _movie_slug(self.url)
        page_url = f"https://sextb.net/{slug}"
        settings = get_settings()
        timeout = settings["request_timeout_seconds"]
        if self.title == "Unknown Album":
            self.title = self.preview_title or f"SexTB - {slug}"
        response = await session.get(page_url, timeout=timeout, allow_redirects=False)
        if response.status_code in {404, 410}:
            raise SourceUnavailable("This movie page is unavailable on SexTB. Check the link.")
        if response.status_code != 200:
            raise RuntimeError(f"SexTB movie page returned HTTP {response.status_code}")
        soup = BeautifulSoup(response.text, "html.parser")
        # Use the same display metadata as the queue. Filename rules strip
        # edition labels and add cast credits, which belong only on disk.
        title, poster = parse_page(soup)
        identifier, filename = _movie_name(soup, slug)
        if title:
            self.title = " ".join(title.split())
        elif self.needs_title_refresh(self.title):
            self.title = f"SexTB - {identifier}"
        if poster:
            thumbnail = urljoin(page_url, poster)
            if _web_url(thumbnail):
                self.thumbnail = thumbnail

        sources = _sources(soup)
        if not sources:
            if soup.select_one(".episode-list .coming-soon"):
                raise SourceUnavailable("SexTB is updating this movie's links. Try again later.")
            raise SourceUnavailable("SexTB did not list any public movie sources on this page.", retryable=True)
        # Unlisted mirrors keep their page order after the preferred ones.
        order = sorted(
            sources.items(), key=lambda pair: SOURCE_ORDER.get(pair[1].upper(), len(SOURCE_ORDER))
        )
        start = self.retry_index % len(order)
        sources = dict(order[start:] + order[:start])
        if not settings.get("use_playwright", True):
            raise SourceUnavailable("Enable Playwright fallback in Settings to load the SexTB player.")
        candidates = await self._from_player(session, slug, sources, timeout)
        item, *alternatives = await _rank_sources(session, candidates, timeout)
        item["alternatives"] = alternatives
        item["filename"] = filename
        item["long_filename"] = True
        return [item]

    async def _from_player(self, session, slug, sources, timeout):
        async with async_playwright() as playwright:
            # Use a temporary public browser context. Interactive checks and
            # player controls stay with the user, with no saved profile.
            browser = await playwright.chromium.launch(headless=False, args=["--mute-audio"])
            try:
                async def check_mirrors(mirrors, budget):
                    page = await browser.new_page(accept_downloads=False)
                    page.on("popup", lambda popup: popup.close())
                    try:
                        await page.add_init_script(F4_CONSOLE_FIX)
                        if _clearance:
                            await page.context.add_cookies(_clearance)
                        return await self._select_source(page, session, slug, mirrors, budget)
                    finally:
                        if not page.is_closed():
                            await page.close()

                try:
                    return await check_mirrors(sources, timeout)
                except _NoPlayableSource as first:
                    # Replaying the same sequence can strand every retry on
                    # the same embed. Start each primary mirror independently.
                    candidates = {}
                    failures = []
                    for episode, label in sources.items():
                        if label.upper() not in PRIMARY_SOURCES or episode in self.unusable:
                            continue
                        try:
                            items = await check_mirrors({episode: label}, min(timeout, 18))
                        except SourceUnavailable as exc:
                            if isinstance(exc, _NeedsVerification) and candidates:
                                break
                            if not isinstance(exc, _NoPlayableSource) and not exc.retryable:
                                raise
                            failures.append(exc.detail or f"{label} {exc}")
                            continue
                        for item in items:
                            candidates.setdefault(item["url"], item)
                    if candidates:
                        return list(candidates.values())
                    if not failures and not self.unusable:
                        raise
                    message, detail = str(first), first.detail
                    if self.unusable:
                        message = f"No complete SexTB video available: {', '.join(self.unusable.values())}."
                    if failures:
                        detail = f"{detail}. Fresh players: {', '.join(failures)}"
                    raise SourceUnavailable(message, detail=detail) from first
            finally:
                await browser.close()

    async def _select_source(self, page, session, slug, sources, timeout):
        playlists = []

        def observe(response):
            if response.status != 200 or len(playlists) >= 24 or response.from_service_worker:
                return
            path = urlsplit(response.url).path.lower()
            content_type = response.headers.get("content-type", "").lower()
            # F4 serves its HLS master as plain text. _probe still checks
            # the playlist signature and resolution before accepting it.
            if (
                ".m3u8" in path or "mpegurl" in content_type
                or (path.endswith("/playlist.txt") and content_type.startswith("text/plain"))
            ):
                playlists.append((response.frame, response.url, response.request))

        page.on("response", observe)
        failures = []
        candidates = []

        async def wait_for_person(attempt):
            """Leave Cloudflare's check to the user, outside the mirror's own deadline."""
            if candidates:
                raise _NeedsVerification("SexTB asked for a browser check.")
            loop = asyncio.get_running_loop()
            remaining = attempt.when() - loop.time() if attempt else 0
            if attempt:
                attempt.reschedule(None)
            await page.bring_to_front()
            try:
                await page.locator(".e-servers .episode").first.wait_for(
                    state="attached", timeout=VERIFY_SECONDS * 1000
                )
            except PlaywrightTimeout as exc:
                raise _NeedsVerification(
                    "SexTB asked for a browser check that was not completed. Retry, then tick "
                    "\"Verify you are human\" in the browser window."
                ) from exc
            # Later attempts and movies use new contexts. Keep only this
            # cookie, in memory, so the user is not asked again for each one.
            _clearance[:] = [
                cookie for cookie in await page.context.cookies("https://sextb.net")
                if cookie["name"] == "cf_clearance"
            ]
            if attempt:
                attempt.reschedule(loop.time() + remaining)

        async def load_player(timeout_ms, attempt=None):
            playlists.clear()
            response = None
            try:
                response = await page.goto(
                    f"https://sextb.net/e/{slug}", wait_until="domcontentloaded", timeout=timeout_ms
                )
                if response and response.headers.get("cf-mitigated") == "challenge":
                    await wait_for_person(attempt)
                await page.locator(".e-servers .episode").first.wait_for(
                    state="attached", timeout=timeout_ms
                )
            except PlaywrightError as exc:
                status = f" (HTTP {response.status})" if response else ""
                if page.is_closed():
                    raise SourceUnavailable("SexTB player was closed.") from exc
                raise SourceUnavailable(
                    f"SexTB public player unavailable{status}. Try again later.", retryable=True
                ) from exc

        async def activate(selector):
            button = page.locator(selector).first
            if "active" in (await button.get_attribute("class", timeout=SWITCH_TIMEOUT_MS) or "").split():
                return None
            previous = await _player_frame(page)
            playlists.clear()
            await button.click(timeout=SWITCH_TIMEOUT_MS)
            # A click can complete while the previous server stays selected.
            # SexTB marks the button active after installing the new embed.
            await page.locator(f"{selector}.active").first.wait_for(
                state="attached", timeout=SWITCH_TIMEOUT_MS
            )
            return previous if previous != page.main_frame else None

        await load_player(timeout * 1000)
        for index, (episode, label) in enumerate(sources.items()):
            await self.report_progress(completed=index, total=len(sources), source=label)
            best = None
            # Spend less time on nonresponsive backups once 720p is available.
            budget = timeout
            if any(c["height"] == 720 for c in candidates):
                budget = min(timeout, 12 if label.upper() in PRIMARY_SOURCES else 6)
            try:
                if index and not await page.locator(".e-servers .episode").count():
                    await load_player(timeout * 1000)
                selector = f'.e-servers .episode[data-id="{episode}"]'
                if not await page.locator(selector).first.count():
                    failures.append(f"{label} missing")
                    continue
                async with asyncio.timeout(budget) as attempt:
                    try:
                        previous = await activate(selector)
                    except PlaywrightTimeout:
                        # Retry the requested mirror directly, without replaying
                        # earlier switches or extending this mirror's deadline.
                        await load_player(SWITCH_TIMEOUT_MS, attempt)
                        previous = await activate(selector)
                    async for item in _movie_candidates(page, session, playlists, timeout, previous):
                        if best is None:
                            deadline = asyncio.get_running_loop().time() + PLAY_GRACE_SECONDS
                            attempt.reschedule(min(attempt.when(), deadline))
                        if best is None or _quality_key(item["height"]) > _quality_key(best["height"]):
                            best = item
                        if best["height"] == 720:
                            break
            except TimeoutError:
                if not best:
                    reason = "no verified resolution" if playlists else "no playlist or MP4"
                    failures.append(f"{label} {reason} after {budget}s")
            except PlaywrightTimeout:
                failures.append(f"{label} source did not activate")
            except _PlayerRefused as exc:
                self.unusable[episode] = f"{label} {exc}"
                failures.append(self.unusable[episode])
            except _NeedsVerification:
                # A working mirror is enough. Only ask when there is none.
                if not candidates:
                    raise
                break
            except SourceUnavailable as exc:
                if not exc.retryable:
                    raise
                failures.append(f"{label} {exc}")
            except PlaywrightError as exc:
                if page.is_closed():
                    raise SourceUnavailable("SexTB player was closed.") from exc
                reason = str(exc).splitlines()[0]
                failures.append(f"{label} {re.sub(r'https?://[^ ]+', '[URL]', reason)[:140]}")
            except Exception as exc:
                if page.is_closed():
                    raise SourceUnavailable("SexTB player was closed.") from exc
                failures.append(f"{label} {type(exc).__name__}")
            # Reject a damaged mirror here, before it shortens the time given
            # to the remaining ones or prevents the fresh player attempts.
            if best and await _has_gaps(session, best, timeout):
                self.unusable[episode] = f"{label} is missing parts of the video"
                failures.append(self.unusable[episode])
                best = None
            if best and not any(c["url"] == best["url"] for c in candidates):
                candidates.append({**best, "source": label})
        if candidates:
            return candidates
        raise _NoPlayableSource(
            "None of the listed SexTB sources provided an accessible video at 1080p or below.",
            detail=", ".join(failures),
            retryable=True,
        )
