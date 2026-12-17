# Plugin compatibility checks

The 14 December 2026 check loaded all 18 site extractors, excluding the example template. It used public pages, reader metadata, playlist text, and HTTP response headers without saving media. The SexTB follow-up on 17 December included one full download. These checks cover a sample of links and may vary by account type or region.

## Updated extractors

| Plugin | What changed | Live result |
| --- | --- | --- |
| AllManga | Read image objects and string paths, use the current image host, and respect the chapter translation. | One chapter yielded 240 pages. A sample image returned PNG headers after a redirect. A later request required a browser check. |
| E-Hentai | Keep the original filename stem, match the extension to the served image, and report individual page failures. | A three-page gallery yielded three WebP files. All three URLs returned image headers. |
| EightMuses | Support numbered galleries on 8muses.io. Follow the current album paths, numbered pagination and display names on comics.8muses.com. | Verified both ends of a 27-page WebP gallery and a 341-page JPEG album. Pages one and two of an album index listed 142 distinct public subalbums. The .io plugin infers the gallery's file extension from its first page. |
| HentaiRead | Route .moe gallery and reader links, follow the listed language, and deduplicate the two reader layouts. | Gallery 722829 yielded 47 unique pages. Both ends returned WebP headers. The legacy .com site required a browser check and remains unverified. |
| Luscious | Read the album's own picture list and page count, exclude recommendations, and recognize WebP and AVIF. | A four-picture album yielded four items. One used the largest listed resized AVIF, marked with `_thumb`. A second album listed 50 and 44 unique pictures across two pages. |
| MangaHere | Request the vertical reader on the canonical host for both .co and .cc links. | Two chapters yielded 56 and 18 pages. Both alias links tested also yielded all 56 pages of the first chapter. |

## Other extractors

| Plugin | Live result |
| --- | --- |
| AllPornComic | A sample comic yielded 173 pages. Both ends returned WebP headers. |
| aShemaleTube | The sample HLS playlist offered 240p through 1080p and the extractor chose 720p. A separate 480p-only maximum also worked. |
| Boyfriend.tv | The three supplied videos selected 480p, 720p and 480p in order. yt-dlp resolved all three playlists, including the 720p rendition on the page that also offered 4K. |
| HentaiFox | A gallery yielded 46 pages. Both ends returned WebP headers. |
| Hitomi | A gallery yielded 26 WebP pages and both ends responded. An artist index also returned gallery IDs. |
| NHentai | A gallery yielded 16 pages. Both ends returned JPEG headers. |
| NovelCrow | A sample comic yielded 17 pages. Both ends returned WebP headers. |
| Pornhub | All six supplied pages exposed working 720p MP4 headers and 720p HLS backup playlists. |
| SexTB | On 17 December, all five supplied links across .net and .cc selected F4 at 720p in visible Chromium. One full download produced a 1280×720 MP4 with H.264 video and AAC audio. The video duration matched the 1,749-segment playlist. Some other mirrors returned standalone PNG images or HTTP 404 for media segments. |
| SpankBang | Four supplied pages returned 720p MP4 headers and 720p playlists. Browser checks varied between requests. The first example required a browser check each time. |
| WeebCentral | The series list contained 213 chapters. Sample chapters yielded 20 and 217 pages. Both ends of the 20-page chapter returned PNG headers. |
| X/Twitter | A public video post returned MP4 headers through FxTwitter. An older test post returned 404 from FxTwitter and the VxTwitter fallback returned 403. |

## Regression checks

Run `python -m unittest discover -s tests -v` for offline regression tests. For live rechecks, compare the extracted count with the reader, then check the first and last media response types using the page referer. A successful page response alone can still be a browser prompt or a listing of related items.
