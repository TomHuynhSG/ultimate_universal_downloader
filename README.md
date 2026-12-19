# Ultimate Universal Downloader (UUD)

UUD is a Windows-oriented desktop media downloader with a React interface, FastAPI backend, persistent task queue, and pluggable site extractors. It is designed for large galleries and collections without allowing one task or host to exhaust memory, network connections, or SQLite writes.

![Ultimate Universal Downloader dashboard](screenshots/main-app.jpg)

## Highlights

- **Bounded concurrency:** separate limits for active tasks, extraction work, items per task, all downloads, and each remote host.
- **Resilient downloads:** streamed asynchronous writes batched at 256 KiB, retries with backoff, atomic `.part` replacement, delta downloads, and pause/cancel support.
- **Persistent state:** SQLite WAL mode, batched progress snapshots, recovery of interrupted tasks, and task/subfolder status tracking.
- **Responsive UI:** incremental polling, memoized task cards, lazy thumbnails, incremental history rendering, ETA, logs, and partial-failure indicators.
- **Direct-first extraction:** plugins use HTTP/JSON metadata whenever possible. Playwright is an optional compatibility fallback for sites that genuinely require JavaScript execution.
- **Safer filesystem and API behavior:** validated URLs, hostname-aware plugin routing, path containment, Windows-safe names, and guarded file deletion.

Built-in extractors currently cover AllManga, AllPornComic, aShemaleTube, Boyfriend.tv, E-Hentai, EightMuses, HentaiFox, HentaiRead, Hitomi, Luscious, MangaHere, NHentai, NovelCrow, Pornhub, SexTB, SpankBang, WeebCentral, and X/Twitter. Sites change frequently, so extractor support is best effort.

Open **Plugins** and click a plugin name to visit its website in your browser. Each row also lists the URL patterns the plugin accepts.

If a network error or missing player data interrupts a video metadata lookup, UUD waits two seconds and tries once more with a fresh connection. This includes X/Twitter. The task log records the retry, which leaves the download retry count unchanged. Invalid links and confirmed removals stop immediately.

See the [plugin compatibility report](PLUGIN_AUDIT.md) for the sample checks and known limitations. HentaiRead accepts both `hentairead.moe/hentai/<slug>` and direct reader links such as `hentairead.moe/hentai/<slug>/translated/p/1`. EightMuses accepts `comics.8muses.com/porn/album/<path>` and `8muses.io/g/<id>`.

### Faster video downloads

Direct videos of **8 MiB or larger** can use spare download workers to fetch different parts of a file simultaneously. With the default settings a single movie can use up to five connections. The engine caps each direct video at eight and counts each request against the task, global, and per-host limits. Set **Ranges per direct video** to **1** to use a single connection. Parallel downloads help most when the server limits each connection separately.

When spare workers are available, UUD requests the first 256 KiB. If the server returns the whole file, UUD keeps that stream. To split the file, the server must return the requested byte range, the total length, and a strong ETag or Last-Modified date. UUD checks each block against that version and writes blocks in order. A short read triggers a request for the missing bytes. Inconsistent ranges or a changed version trigger a fresh single-stream download.

UUD reduces parallelism when connections fail. After HTTP 429 or 503 it retries with one connection and gradually adds workers after successful blocks. It accepts Retry-After delays in seconds or as HTTP dates, with a five-minute maximum. The dashboard shows the current range or fragment limit, bytes restored, transfer speed and estimated time remaining.

HLS playlists already contain fragments. UUD uses yt-dlp's parallel fragment downloader with a 64 KiB initial read buffer and reports progress in the dashboard. The direct-video size threshold does not apply to HLS.

### Pausing and recovering videos

**Direct videos.** When the server supports versioned ranges, keep the `.part` file and the adjacent `.uud-….resume` file together. UUD saves the contiguous prefix's length and SHA-256 digest after the first range, periodically during the transfer (16 MiB or 8 seconds), and when paused. The resume record contains a fingerprint of the source and version, without the URL or its query parameters.

On restart, UUD checks the source, file version, length and opening bytes, then verifies the saved prefix on disk. This can take a moment for large videos. A refreshed signed URL can resume the same path with a matching strong ETag. Unverified trailing bytes are downloaded again. A mismatched or corrupt checkpoint starts a fresh download. Successful completion removes the checkpoint. If retries run out, **Restart** can reuse a matching checkpoint.

**HLS videos.** UUD retries temporary HTTP errors, including fragment 404s, up to three times in place. Other workers can fetch a limited number of upcoming fragments during recovery. If the error persists, UUD releases the download slots, waits at least two seconds and reopens the same source once with up to half the previous connections (minimum one). A server asking for more than 30 seconds of backoff ends this source attempt. Pauses and same-source recovery retain completed fragments during the session. Switching mirrors or restarting the app starts a new HLS transfer. If a required fragment stays unavailable, the source fails without publishing an incomplete video.

### aShemaleTube, Boyfriend.tv, Pornhub, and SpankBang video pages

Paste a single public video link. These plugins select **720p**, then **1080p**, then the highest remaining resolution. At the same resolution they prefer direct MP4 over HLS. Pornhub and SpankBang can switch to a listed HLS backup at the same resolution if the MP4 transfer fails or stalls.

| Video link | Filename in the **Video download directory** |
| --- | --- |
| `https://www.ashemaletube.com/videos/<id>/<slug>/` | `<title> <id> - ashemaletube.mp4` |
| `https://www.boyfriend.tv/videos/<id>/<slug>/` | `<title> <id> - boyfriend.mp4` |
| `https://www.pornhub.com/view_video.php?viewkey=<key>` | `<title> <key> - pornhub.mp4` |
| `https://spankbang.com/<id>/video/<title>` | `<title> <id> - spankbang.mp4` |

Long titles are shortened to preserve the ID and site name. Existing downloads keep their filenames. When removing a task, choose **Keep downloaded files** because the directory is shared.

The aShemaleTube and Boyfriend.tv players can serve HLS playlists at URLs ending in `.mp4`. UUD uses yt-dlp for HLS. Keep FFmpeg on PATH to remux TS segments into MP4 without re-encoding.

Pornhub, Boyfriend.tv, and aShemaleTube read the public player data without a browser. If SpankBang requests a browser check, enable **Allow Playwright fallback** and install Chromium with `playwright install chromium`. Complete the prompt in the temporary browser window before the configured request timeout expires. The plugin closes the window when it finishes reading the page.

### SexTB movie pages

Task cards keep the page title through extraction, pausing, and completion. At startup, UUD checks older paused SexTB cards that show only a code and tries to restore the title from the movie page. The download stays paused. Completed history and saved filenames stay unchanged.

SexTB saves the MP4 directly in the **Video download directory** without creating a movie folder. To remove the task, choose **Keep downloaded files**. Delete the MP4 manually in Explorer if needed. The app protects shared download folders from automatic deletion.

Paste a single `https://sextb.net/<movie-slug>` or `https://sextb.cc/<movie-slug>` link. Both use the movie page and player on `sextb.net`. Enable **Allow Playwright fallback** and install Chromium with `playwright install chromium`. This plugin opens a temporary visible Chromium window for the site's public player. Leave it open during extraction. If the player asks for manual confirmation, use the window before the configured request timeout expires. No browser profile is saved.

The plugin checks all listed public sources, skipping disabled and VIP buttons. It prefers **720p**, followed by **1080p**, then the highest available lower resolution. Once it finds 720p, it limits additional checks to 12 seconds each for F4, SW and FL and 6 seconds each for other sources. If the player loads but yields no video, it checks the listed F4, SW and FL sources once more in a fresh player. Install FFmpeg on PATH for streams with separate audio and video.

F4 serves its HLS playlist as `playlist.txt`. The plugin checks the playlist contents and uses the player's Referer, Origin and User-Agent for that mirror's media requests. It does not copy browser cookies or authorization headers.

The plugin samples up to 128 KiB from the first and middle HLS segments, even when only one HLS source is available. Both samples must contain recognizable MPEG-TS packets or MP4 container data to earn a speed score. The plugin rejects standalone PNG placeholders. If no mirror at the preferred resolution supplies recognizable media without a PNG prefix, the plugin checks the next resolution. Direct files get one 128 KiB sample when there are multiple candidates.

At the chosen resolution, **F4 gets first priority** when its samples succeed without PNG prefixes, even if another mirror samples faster. Automatic retries rotate the order of player checks and keep this preference. Other verified mirrors rank by sample speed, with **SW → FL → ST → DD** breaking ties within 20% of the fastest on the first attempt. Unmeasured sources remain available as backups.

Samples run one source at a time with a five-second media transfer budget per source. The task log shows the combined rate.

Small samples include connection startup, so sustained rates can differ. A rate below 64 KiB/s for 30 seconds can trigger a switch to another verified mirror at the same resolution. Mirrors marked **fallback only** in the log can take over after a transfer failure. HLS requests retry interrupted fragments and avoid switching for low speed once progress reaches 90%. Switching starts at zero to keep different encodes separate. The final filename stays the same.

Movies are saved as `[Actress 1, Actress 2] <code> <description>.mp4`. Names appear once in credit order. The plugin omits the prefix when no names are available and shortens unusually long casts at a name boundary to keep the movie code intact. It removes `[Reducing Mosaic]`, `[English Subtitle]`, and `[Uncensored L**ked]` from the title and preserves code suffixes such as `-RM` and `-SUB`.

When the page still lists no public sources after the retry, the dashboard shows **Source unavailable** and the queue moves on without opening the player. Use **Restart** to check again later. HLS progress uses completed fragments when available, so it can differ slightly from the terminal's byte estimate. The app reserves 100% for the finished file.

## Architecture

```text
React/Vite UI
    │ adaptive REST polling
FastAPI API ── SQLite task state (WAL)
    │
bounded task dispatcher
    │
site extractor ── direct HTTP/metadata ── optional Playwright fallback
    │
bounded item queue ── global limit ── per-host limit
    │
stream to .part ── validate ── atomic rename
```

The main components are:

- `main.py`: starts Uvicorn and the pywebview desktop window.
- `backend/api/`: task, settings, plugin, log, and image-proxy endpoints.
- `backend/core/`: queueing, downloading, media handling, configuration, and safe paths.
- `backend/plugins/`: the extractor contract, loader, and concurrency helpers.
- `plugins/`: one independent extractor module per supported site.
- `frontend/src/`: React application and styling.
- `tests/`: Python regression tests for core safety and concurrency behavior.

The dashboard sends task IDs, update timestamps and the current priority ID to `POST /api/downloads/sync`. The response includes the ordered IDs of up to 250 tasks and full records for new or changed tasks. Returning to a visible window refreshes the list immediately. The original `GET /api/downloads` endpoint remains available for full listings.

New cards appear immediately with a label from the URL. While a task waits, UUD looks up its title and cover in the background. Up to three lookups run at once, each with an eight-second timeout and a 512 KiB page limit (4 MiB for Hitomi gallery metadata, which lists every page). If the site requires a browser or lacks preview data, the card may keep its initial label until extraction. When a download slot opens, extraction starts immediately and supplies the final metadata.

The thumbnail proxy caches up to 128 images or 64 MiB of image data, whichever limit it reaches first. It shares concurrent requests for the same URL and referer and allows up to six simultaneous thumbnail fetches, separate from media downloads.

## Installation and Development

On Windows, run `Install_UUD.bat`, then `Start_UUD.bat`. Manual setup:

```powershell
pip install -r requirements.txt
playwright install chromium   # optional browser fallback
cd frontend
npm install
npm run build
cd ..
python main.py
```

Useful development commands:

```powershell
python -m uvicorn backend.app:app --reload
python -m unittest discover -s tests -v
python -m compileall -q main.py backend plugins tests
cd frontend
npm run dev
node --test tests/downloadSync.test.js
npm run lint
npm run build
```

## Configuration

In **Settings**, enter the **Image download directory** and **Video download directory**, then choose **Save**. Each **Open** button creates the folder if needed and opens it in Explorer, even before you save. If a task contains both images and videos, the entire task goes in the image directory with its usual album and chapter folders.

The app stores these paths in the project-level `settings.json`. Existing installations start with the previous `download_dir` in both fields. Changing a path leaves existing files in place. New installations use separate subfolders on the signed-in user's Desktop, respecting Windows Desktop redirection.

| Setting | Default | Purpose |
| --- | ---: | --- |
| `image_download_dir` | Desktop/Images | Image galleries, mixed tasks, converted GIFs and other non-video files |
| `video_download_dir` | Desktop/Videos | Video-only tasks, including HLS downloads |
| `max_concurrent_tasks` | 3 | Tasks that can extract or download at once |
| `max_global_items` | 15 | Download slots shared by images, direct video ranges and HLS fragments |
| `request_timeout_seconds` | 30 | Timeout for extraction and direct HTTP requests, in seconds |
| `max_concurrent_items` | 6 | Image downloads per task |
| `max_concurrent_per_host` | 4 | Image downloads per hostname |
| `max_extract_concurrency` | 4 | Parallel page lookups in supported gallery plugins |
| `video_max_concurrent_items` | 6 | Video connections per task, including ranges and HLS fragments |
| `video_max_concurrent_per_host` | 6 | Video connections per hostname across tasks |
| `video_range_connections` | 5 | Parallel byte ranges per direct video, up to 8 |
| `video_hls_fragments` | 6 | Concurrent fragment workers per HLS video, up to 16 |

### Performance presets

In **Settings**, choose profiles for **Images** and **Videos** independently, then select **Save**. Editing individual values shows **Custom**. The profiles leave **Shared limits** unchanged. In a mixed album each file follows its own profile, and converted GIFs use the image profile.

| Profile | Images per task | Images per host | Page lookups | Video slots per task | Video slots per host | Direct ranges per video | HLS fragments per video |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Gentle | 2 | 1 | 1 | 1 | 1 | 1 | 1 |
| Balanced | 6 | 4 | 4 | 6 | 6 | 5 | 6 |
| Fast | 10 | 8 | 6 | 10 | 10 | 8 | 10 |

Start with **Balanced** for both. Choose **Gentle** for sites that throttle requests, reset connections or return incomplete galleries. **Fast** gives high-capacity servers more parallel work. If transfers slow down or you see HTTP 429, reduce concurrency and give the site time to recover. A limit of one still allows back-to-back requests.

Each media type has its own per-host budget. If both types use the same hostname, their counts can add up. **Total download slots** limits their combined activity across all hosts. For example, four image downloads with a shared limit of six leave room for two video ranges. A gallery plugin can also impose a smaller cap on its parallel page lookups.

**Active tasks** includes extraction and downloading. The lightning button gives one task priority, pauses the other running tasks and stops the queue from starting new tasks. Finishing or pausing the priority download releases the queue. Tasks you had already paused stay paused.

HLS videos share connection slots across active tasks. With four videos on the same host and six available slots, the first two can use two fragments each and the others can use one each. If a video started alone and a new task needs a slot, the first video can reopen its playlist with fewer workers and resume from its fragment journal. If the shared or host limit is lower than the number of videos, some still have to wait.

Saving resizes the task, host and shared limits. Active requests finish before usage drops to a lower limit. Per-file range and fragment settings apply to new transfers. Request timeouts apply to new items and extraction phases.

Existing Modest, Balanced and Aggressive profiles map to Gentle, Balanced and Fast for both media types. Custom settings keep their image limits and seed the video controls from the previous worker and host values. Existing task counts, total download slots and timeouts stay in place. If the shared limit restricts a profile, Settings shows the effective counts and offers a button to raise the limit.

## Writing an Optimized Plugin

Create one module in `plugins/` containing a `BaseExtractor` subclass. `URLS` entries are hostname-aware; declaring `example.com` already matches its subdomains. Add a path only when routing must be restricted, for example `example.com/gallery/`.

The Plugins window links to the HTTPS root of the first host in `URLS`. Set `HOMEPAGE_HOST` on the extractor to choose a different host, such as `www.example.com`.

### Extractor contract

`BaseExtractor.preview()` reads common page metadata by default. Plugins with a separate metadata API can override this async method and return `(title, thumbnail_url)` using `backend.plugins.preview.fetch_document`. Leave browser launches, chapter enumeration and media resolution to `extract()`.

`extract(self, session)` receives a shared `curl_cffi.requests.AsyncSession`. It must set `self.title`, may set `self.thumbnail` and `self.flat_directory`, and returns media URLs or dictionaries.

| Media key | Required | Meaning |
| --- | --- | --- |
| `url` | Yes | Absolute HTTP(S) media URL |
| `referer` | No | Source page required by hotlink-protected CDNs |
| `folder` | No | Logical chapter/album subfolder |
| `filename` | No | Explicit output filename; the engine sanitizes it |
| `type` | No | Use `hls` for an HLS manifest or `video` for a video without a recognizable filename extension |
| `height` | No | Require this exact video height from an HLS master playlist |
| `long_filename` | No | Allow up to 220 characters for descriptive movie filenames |

Prefer dictionaries because they preserve referers and grouping. Do not download media bytes inside the plugin—the core downloader handles streaming, retries, limits, cancellation, and atomic files.

Filenames default to a 120-character limit. SexTB, aShemaleTube, Boyfriend.tv, Pornhub, and SpankBang opt into the longer movie limit. Reserve space for IDs and indexes so they survive truncation. The engine also numbers duplicate destinations within a folder (`file.mp4`, `file_2.mp4`).

### Production template

```python
from urllib.parse import urljoin

from bs4 import BeautifulSoup

from backend.core.config import get_settings
from backend.core.paths import sanitize_component
from backend.plugins.base import BaseExtractor
from backend.plugins.utils import bounded_map, deduplicate


class ExampleGalleryExtractor(BaseExtractor):
    URLS = ["example.com"]

    async def extract(self, session):
        settings = get_settings()
        timeout = settings["request_timeout_seconds"]
        self.extraction_errors = []

        response = await session.get(self.url, timeout=timeout)
        if response.status_code != 200:
            raise RuntimeError(f"Gallery returned HTTP {response.status_code}")

        soup = BeautifulSoup(response.text, "html.parser")
        heading = soup.select_one("h1")
        self.title = sanitize_component(
            heading.get_text(" ", strip=True) if heading else "Example Gallery",
            fallback="Example Gallery",
        )
        page_urls = deduplicate(
            urljoin(self.url, link["href"])
            for link in soup.select("a.gallery-page[href]")
        )
        if not page_urls:
            page_urls = [self.url]

        async def fetch_page(index_and_url):
            index, page_url = index_and_url
            page = await session.get(page_url, timeout=timeout)
            if page.status_code != 200:
                raise RuntimeError(f"Page {index + 1} returned HTTP {page.status_code}")
            page_soup = BeautifulSoup(page.text, "html.parser")
            items = [
                {"url": urljoin(page_url, image["src"]), "referer": page_url}
                for image in page_soup.select("img.content[src]")
            ]
            if not items:
                raise RuntimeError(f"Page {index + 1} contained no media")
            return index, items

        async def progress(completed, total, errors):
            await self.report_progress(
                phase="extracting",
                completed=completed,
                total=total,
                errors=errors,
            )

        results = await bounded_map(
            list(enumerate(page_urls)),
            fetch_page,
            limit=min(6, settings["max_extract_concurrency"]),
            return_exceptions=True,
            on_progress=progress,
        )

        self.extraction_errors = [
            str(result) for result in results if isinstance(result, Exception)
        ]
        successful = [result for result in results if isinstance(result, tuple)]
        successful.sort(key=lambda result: result[0])
        media = [item for _index, items in successful for item in items]
        media = deduplicate(media, key=lambda item: item["url"])
        if not media:
            raise RuntimeError("Every gallery page failed extraction")

        self.thumbnail = media[0]["url"]
        self.urls = media
        return media
```

This pattern keeps a fixed number of requests active, preserves source ordering, reports extraction progress, and allows a task to finish as `completed_with_errors` when only some pages fail.

### Performance rules

1. **Use the cheapest source first.** Prefer documented or discovered JSON/metadata endpoints, then HTML parsing, then embedded script data. Start Playwright only as a fallback.
2. **Bound all fan-out.** Use `bounded_map`; do not build thousands of coroutines for `asyncio.gather()` or call pages sequentially when independent requests can safely overlap.
3. **Respect both limits.** Cap site-specific concurrency with `min(site_limit, settings["max_extract_concurrency"])`. A conservative limit of 4–8 is usually a better starting point than dozens of requests.
4. **Set timeouts and check status codes.** Retry only transient failures such as 429 and 5xx, use short backoff, and never loop indefinitely.
5. **Preserve deterministic order.** Return an index with each worker result, sort successful results, then flatten and deduplicate them.
6. **Handle partial failure explicitly.** Store failed child operations in `self.extraction_errors`; raise only when no useful media remains.
7. **Keep the event loop non-blocking.** Use the injected async session, not `requests`; use `asyncio.sleep()`, not `time.sleep()`. Move unavoidable blocking work to `asyncio.to_thread()`.
8. **Do not trust remote names.** Use `sanitize_component()` for titles or logical folders. The downloader performs a second validation before touching the filesystem.

### Playwright fallback checklist

Browser navigation is much more expensive than direct HTTP requests. If it is unavoidable:

- reuse one browser for the extraction instead of launching one per page;
- block images, fonts, stylesheets, media, and ads when they are not needed;
- use `wait_until="domcontentloaded"` plus a specific selector/function timeout;
- extract compact metadata in one `page.evaluate()` call;
- close the browser in `finally`; and
- keep browser work bounded by `max_extract_concurrency`.

The Hitomi extractor in `plugins/hitomi.py` demonstrates the preferred design: cached direct metadata resolution on the normal path, bounded gallery workers, stable ordering, partial errors, and a browser fallback only if the direct endpoint changes. Artist, group, series, and character collection URLs use the collection slug as their parent folder (for example, `artist/liyoosa-english.html` downloads under `Liyoosa/`), while individual galleries remain nested below it.

### Validation checklist

Before submitting a plugin:

- test a single item, a small collection, and the largest practical collection;
- verify ordering, duplicate removal, referers, filenames, and subfolders;
- simulate one failed page and confirm remaining media is returned;
- confirm an unsupported URL is not routed to the plugin;
- run `python -m compileall -q plugins` and `python -m unittest discover -s tests -v`; and
- compare extraction time and peak concurrency before and after optimization.

## Contributing

See `AGENTS.md` for repository layout, coding conventions, tests, and pull-request expectations. New plugins should include a clear failure message and regression coverage for any reusable core behavior they add.

## Responsible Use

Respect website terms, copyright, rate limits, and local law. Do not commit downloaded media, task logs, local databases, credentials, or machine-specific settings.

---

© 2026 Created by Tom Huynh with love ❤️
