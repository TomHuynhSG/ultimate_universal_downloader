"""Select a public SexTB movie by resolution, sampled speed and mirror preference."""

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
from backend.core.streams import open_stream
from backend.plugins.base import BaseExtractor, SourceUnavailable


EPISODES = ".episode-list .episode[data-id], .e-servers .episode[data-id]"
MAX_PLAYLIST_BYTES = 512 * 1024
SAMPLE_BYTES = 128 * 1024
SAMPLE_SECONDS = 5
COMPARABLE_RATE = 0.8
PLAY_GRACE_SECONDS = 1.5
SOURCE_ORDER = {"SW": 0, "FL": 1, "ST": 2, "DD": 3}
PRIMARY_SOURCES = {"SW", "FL"}
EDITION_LABELS = re.compile(
    r"\[\s*(?:Reducing\s+Mosaic|English\s+Subtitle|Uncensored\s+L\*\*ked)\s*\]", re.I
)


class _NoPlayableSource(SourceUnavailable):
    """The player loaded, but none of the listed mirrors returned a stream."""


def _movie_slug(url):
    parsed = urlsplit(url)
    match = re.fullmatch(r"/(?:e/)?([a-zA-Z0-9_-]+)/?", parsed.path)
    if (
        parsed.scheme not in {"http", "https"}
        or parsed.hostname not in {"sextb.net", "www.sextb.net"}
        or parsed.username is not None
        or not match
    ):
        raise ValueError("Use a SexTB movie page URL.")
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
    if not text.lstrip("\ufeff \r\n").startswith("#EXTM3U"):
        return None, None
    variants = []
    height = None
    for line in map(str.strip, text.splitlines()):
        if line.startswith("#EXT-X-STREAM-INF:"):
            match = re.search(r"\bRESOLUTION=\d+x(\d{1,4})(?:,|\s|$)", line, re.I)
            height = int(match[1]) if match else None
        elif height and line and not line.startswith("#"):
            if height <= 1080:
                variants.append((height, line))
            height = None
    return max(variants, key=lambda pair: _quality_key(pair[0]), default=(None, None))


async def _playlist(session, url, referer, timeout):
    async with open_stream(
        session, "GET", url, headers={"Referer": referer}, timeout=timeout, allow_redirects=False
    ) as response:
        if response.status_code != 200:
            return ""
        data = bytearray()
        async for chunk in response.aiter_content():
            if len(data) + len(chunk) > MAX_PLAYLIST_BYTES:
                return ""
            data.extend(chunk)
    return data.decode("utf-8-sig", errors="replace")


async def _sample_urls(session, item, timeout):
    if item.get("type") != "hls":
        return [item["url"]]
    variant = item.get("_variant_url")
    if not variant or not await _public_media(variant):
        return []
    playlist = await _playlist(session, variant, item["referer"], timeout)
    if not playlist.startswith("#EXTM3U"):
        return []
    # The opening segment can be cached and much faster than the rest.
    segments = [line for line in map(str.strip, playlist.splitlines()) if line and not line.startswith("#")]
    if not segments:
        return []
    return list(dict.fromkeys(urljoin(variant, line) for line in (segments[0], segments[len(segments) // 2])))


async def _sample_rate(session, item, timeout):
    """Time bounded media prefixes in memory under one transfer deadline."""
    received = 0
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(min(timeout, SAMPLE_SECONDS)):
            urls = await _sample_urls(session, item, timeout)
        headers = {"Referer": item["referer"], "Range": f"bytes=0-{SAMPLE_BYTES - 1}"}
        started = loop.time()
        async with asyncio.timeout(min(timeout, SAMPLE_SECONDS)):
            for url in urls:
                if not await _public_media(url):
                    return None
                async with open_stream(
                    session, "GET", url, headers=headers, timeout=timeout, allow_redirects=False
                ) as response:
                    content_type = response.headers.get("content-type", "").lower()
                    if response.status_code not in (200, 206) or content_type.startswith(
                        ("text/html", "application/json")
                    ):
                        return None
                    remaining = SAMPLE_BYTES
                    async for chunk in response.aiter_content():
                        count = min(len(chunk), remaining)
                        received += count
                        remaining -= count
                        if not remaining:
                            break
    except Exception:
        # Some otherwise usable servers reject ranges or cut a sample short.
        if not received:
            return None
    return int(received / max(loop.time() - started, 0.001)) if received else None


async def _rank_sources(session, candidates, timeout):
    """Sample serially so mirrors do not compete for the same connection."""
    for item in candidates:
        if len(candidates) > 1:
            item["sample_bps"] = await _sample_rate(session, item, timeout)
        item.pop("_variant_url", None)
    if len(candidates) <= 1:
        return candidates
    ranked = []
    pending = list(candidates)
    while pending:
        fastest = max(item["sample_bps"] or 0 for item in pending)
        selected = next(
            item for item in pending if (item["sample_bps"] or 0) >= fastest * COMPARABLE_RATE
        )
        pending.remove(selected)
        ranked.append(selected)
    return ranked


async def _probe(session, url, referer, timeout, *, mp4_height=None):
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

    height, variant = _playlist_variant(await _playlist(session, url, referer, timeout))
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
            for owner, url in list(playlists):
                if owner != frame or url in tried:
                    continue
                tried.add(url)
                item = await _probe(session, url, frame.url, timeout)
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

                # Some players preload their playlist while a play control is
                # covered. Never discard those responses on an optional click.
                if loop.time() >= play_after[frame]:
                    play = frame.locator(
                        ".vjs-big-play-button, .jw-display-icon-display, "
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
    URLS = ["sextb.net"]
    flat_directory = True

    async def extract(self, session):
        slug = _movie_slug(self.url)
        page_url = f"https://sextb.net/{slug}"
        settings = get_settings()
        timeout = settings["request_timeout_seconds"]
        self.title = f"SexTB - {slug}"
        response = await session.get(page_url, timeout=timeout, allow_redirects=False)
        if response.status_code in {404, 410}:
            raise SourceUnavailable("This movie page is unavailable on SexTB. Check the link.")
        if response.status_code != 200:
            raise RuntimeError(f"SexTB movie page returned HTTP {response.status_code}")
        soup = BeautifulSoup(response.text, "html.parser")
        identifier, filename = _movie_name(soup, slug)
        self.title = sanitize_component(f"SexTB - {identifier}", fallback=slug)
        poster = soup.select_one('meta[property="og:image"][content]')
        if poster:
            thumbnail = urljoin(page_url, poster["content"])
            if _web_url(thumbnail):
                self.thumbnail = thumbnail

        sources = _sources(soup)
        if not sources:
            if soup.select_one(".episode-list .coming-soon"):
                raise SourceUnavailable("SexTB is updating this movie's links. Try again later.")
            raise SourceUnavailable("SexTB did not list any public movie sources on this page.")
        # Unlisted mirrors keep their page order after the preferred ones.
        order = sorted(
            sources.items(), key=lambda pair: SOURCE_ORDER.get(pair[1].upper(), len(SOURCE_ORDER))
        )
        start = self.retry_index % len(order)
        sources = dict(order[start:] + order[:start])
        if not settings.get("use_playwright", True):
            raise RuntimeError("Enable Playwright fallback in Settings to load the SexTB player.")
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
                        return await self._select_source(page, session, slug, mirrors, budget)
                    finally:
                        if not page.is_closed():
                            await page.close()

                try:
                    return await check_mirrors(sources, timeout)
                except _NoPlayableSource as first:
                    # Switching embeds can leave a player unresponsive. Give
                    # the two most reliable providers one fresh context.
                    retry = {k: v for k, v in sources.items() if v.upper() in PRIMARY_SOURCES}
                    if not retry:
                        raise
                    try:
                        return await check_mirrors(retry, min(timeout, 18))
                    except SourceUnavailable as last:
                        detail = f"{first.detail}. Fresh player: {last.detail or last}"
                        raise SourceUnavailable(str(first), detail=detail) from last
            finally:
                await browser.close()

    async def _select_source(self, page, session, slug, sources, timeout):
        playlists = []

        def observe(response):
            if response.status != 200 or len(playlists) >= 24 or response.from_service_worker:
                return
            if (
                ".m3u8" in urlsplit(response.url).path.lower()
                or "mpegurl" in response.headers.get("content-type", "").lower()
            ):
                playlists.append((response.frame, response.url))

        page.on("response", observe)

        async def load_player():
            playlists.clear()
            response = await page.goto(
                f"https://sextb.net/e/{slug}", wait_until="domcontentloaded", timeout=timeout * 1000
            )
            try:
                await page.locator(".e-servers .episode").first.wait_for(
                    state="attached", timeout=timeout * 1000
                )
            except PlaywrightError as exc:
                status = f" (HTTP {response.status})" if response else ""
                if page.is_closed():
                    raise RuntimeError("SexTB player was closed.") from exc
                raise SourceUnavailable(f"SexTB public player unavailable{status}. Try again later.") from exc

        await load_player()
        failures = []
        candidates = []
        for index, (episode, label) in enumerate(sources.items()):
            await self.report_progress(completed=index, total=len(sources), source=label)
            best = None
            # Spend less time on nonresponsive backups once 720p is available.
            budget = timeout
            if any(c["height"] == 720 for c in candidates):
                budget = min(timeout, 12 if label.upper() in PRIMARY_SOURCES else 6)
            try:
                if index and not await page.locator(".e-servers .episode").count():
                    await load_player()
                button = page.locator(f'.e-servers .episode[data-id="{episode}"]').first
                if not await button.count():
                    failures.append(f"{label} missing")
                    continue
                async with asyncio.timeout(budget) as attempt:
                    previous = None
                    if "active" not in (await button.get_attribute("class") or "").split():
                        previous = await _player_frame(page)
                        if previous == page.main_frame:
                            previous = None
                        playlists.clear()
                        await button.click()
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
                failures.append(f"{label} source button unavailable")
            except PlaywrightError as exc:
                if page.is_closed():
                    raise RuntimeError("SexTB player was closed.") from exc
                reason = str(exc).splitlines()[0]
                failures.append(f"{label} {re.sub(r'https?://[^ ]+', '[URL]', reason)[:140]}")
            except Exception as exc:
                if page.is_closed():
                    raise RuntimeError("SexTB player was closed.") from exc
                failures.append(f"{label} {type(exc).__name__}")
            if best and not any(c["url"] == best["url"] for c in candidates):
                candidates.append({**best, "source": label})
        if candidates:
            height = max((item["height"] for item in candidates), key=_quality_key)
            return [item for item in candidates if item["height"] == height]
        raise _NoPlayableSource(
            "None of the listed SexTB sources provided an accessible video at 1080p or below.",
            detail=", ".join(failures),
        )
