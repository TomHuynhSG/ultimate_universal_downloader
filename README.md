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

Direct videos of **8 MiB or larger** can use spare download workers to fetch different parts of a file simultaneously. With the default settings a single movie can use up to five connections. The engine caps each video at eight and counts each request against the task, global, and per-host limits. Set **Per-host download limit** to **1** to use a single connection. Parallel downloads help most when the server limits each connection separately.

When spare workers are available, UUD requests the first 256 KiB. If the server returns the whole file, UUD keeps that stream. To split the file, the server must return the requested byte range, the total length, and a strong ETag or Last-Modified date. UUD checks each block against that version and writes blocks in order. A pause preserves the contiguous portion of the file. Inconsistent ranges or a changed version trigger a fresh single-stream download. After a rate-limit response, UUD backs off and retries serially.

HLS playlists already contain fragments. UUD uses yt-dlp's parallel fragment downloader with a 64 KiB initial read buffer and less frequent terminal updates. The direct-video size threshold does not apply to HLS.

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

SexTB saves the MP4 directly in the **Video download directory** without creating a movie folder. To remove the task, choose **Keep downloaded files**. Delete the MP4 manually in Explorer if needed. The app protects shared download folders from automatic deletion.

Paste a single `https://sextb.net/<movie-slug>` link. Enable **Allow Playwright fallback** and install Chromium with `playwright install chromium`. This plugin opens a temporary visible Chromium window for the site's public player. Leave it open during extraction. If the player asks for manual confirmation, use the window before the configured request timeout expires. No browser profile is saved.

The plugin checks all listed public sources, skipping disabled and VIP buttons. It prefers **720p**, followed by **1080p**, then the highest available lower resolution. Once it finds 720p, it limits additional checks to 12 seconds each for SW and FL and 6 seconds each for other sources. If the player loads but yields no video, it checks the listed SW and FL sources once more in a fresh player. Install FFmpeg on PATH for streams with separate audio and video.

If several sources offer the chosen resolution, the plugin tests one source at a time. It samples up to 128 KiB from each of the opening and middle HLS segments, or one 128 KiB sample for a direct file. The media samples share a five-second budget per source. The task log shows the combined rate. Among sources within 20% of the fastest, it prefers **SW → FL → ST → DD**, followed by other sources such as F4 in page order. Unmeasured sources remain available as backups. Automatic task retries rotate the order. A single source skips the speed test.

Small samples include connection startup, so sustained rates can differ. When another source at the same resolution is available, a failed transfer or a rate below 64 KiB/s for 30 seconds can trigger a switch. HLS requests retry interrupted fragments and avoid switching for low speed once progress reaches 90%. Switching starts at zero to keep different encodes separate. The final filename stays the same.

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
| `max_concurrent_tasks` | 3 | Parent task pipelines allowed to extract or download at once |
| `max_concurrent_items` | 5 | Active workers per task, including spare workers used for video ranges |
| `max_global_items` | 15 | Hard ceiling for simultaneous media downloads across all tasks |
| `max_concurrent_per_host` | 6 | Simultaneous media downloads allowed for one exact hostname |
| `max_extract_concurrency` | 8 | Metadata/page requests allowed inside each optimized extractor |
| `request_timeout_seconds` | 30 | Maximum wait for one HTTP operation; this is not a request delay |

### Choosing safe concurrency values

These controls limit requests at different layers. Effective media concurrency is the smallest applicable limit: running tasks × workers per task, the global limit, or the per-host limit. For example, the values **2 tasks**, **2 workers**, **3 global**, and **2 per host** can produce at most three simultaneous downloads overall and at most two to the same hostname.

Extraction is a separate phase. With extraction concurrency set to 2, each running optimized plugin may issue up to two metadata/page requests at once; two tasks extracting simultaneously may therefore issue four. Plugins may impose a lower site-specific cap. The per-host download limit is keyed by exact hostname, so a site using several CDN hostnames can exceed that number in aggregate; the global limit remains the final download safeguard.

Use a conservative profile for sites that return `429`, `403`, CAPTCHA pages, connection resets, or incomplete collections:

| Profile | Tasks | Workers/task | Global | Per host | Extraction | Timeout |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Modest (safe) | 1 | 2 | 2 | 1 | 1 | 45 s |
| Balanced | 2 | 3 | 6 | 3 | 4 | 30 s |
| Aggressive (risky) | 4 | 8 | 24 | 8 | 12 | 30 s |

The Settings page provides these three presets as one-click starting points; selecting one fills the fields but does not apply it until you choose **Save**. Start with Modest and raise one level at a time while watching task logs and failure counts. More concurrency is not always faster: server throttling, retries, and connection setup can reduce total throughput. After a rate-limit response, lower the preset and allow the site time to recover instead of immediately restarting the task.

These are **concurrency** controls, not requests-per-second controls. A value of 1 prevents overlap but can still send sequential requests back-to-back. If a website requires a fixed delay, its plugin should implement shared asynchronous pacing with `asyncio.sleep()` or a rate limiter. Increasing the timeout only lets a slow request remain open longer; it does not make requests gentler and an unnecessarily low timeout can cause extra retries.

Concurrency changes apply immediately after **Save**. When a limit is lowered below current activity, in-flight work is allowed to finish and the engine temporarily blocks replacement work until usage drains to the new limit. Increasing a limit wakes queued work immediately. Request-timeout changes apply to new download items and new extraction phases; they do not alter requests already in flight.

## Writing an Optimized Plugin

Create one module in `plugins/` containing a `BaseExtractor` subclass. `URLS` entries are hostname-aware; declaring `example.com` already matches its subdomains. Add a path only when routing must be restricted, for example `example.com/gallery/`.

The Plugins window links to the HTTPS root of the first host in `URLS`. Set `HOMEPAGE_HOST` on the extractor to choose a different host, such as `www.example.com`.

### Extractor contract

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
