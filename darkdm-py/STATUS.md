# darkdm-py Status

## ✅ Non-CF flow (`darkdm-py <url>`) — VERIFIED WORKING
Uses `capture.js` (Playwright, `/usr/local/lib/darkdm/capture.js`) to get the M3U8 URL,
then downloads segments directly via `aiohttp` (16 parallel workers) — no browser needed
for segment download since there's no CF/CDN cookie requirement.

**Verified**: downloaded "12 monos (1995)" end-to-end — 1287 MB, 173 Mbps, valid 2h09m mp4.

**Critical bug fixed this session**: `argparse` subparsers (`cdp-fetch`) conflicted with the
top-level optional `url` positional — ANY url passed as the default command was rejected
with "invalid choice". Fixed by manually branching on `sys.argv[1] == "cdp-fetch"` before
building the main parser, instead of using `add_subparsers()`.

## 🔧 CF flow (`darkdm-py cdp-fetch <url>`) — IN PROGRESS, not yet verified end-to-end
Connects to an already-running Vivaldi/Chromium (CDP port 9222), passes Cloudflare, captures
a fresh M3U8, then must capture all ~641 `.ts` segments.

### What's confirmed working:
- ✅ Tab discovery + connect to existing Vivaldi/Chromium via CDP
- ✅ Reader/writer CDP client pattern (`asyncio.Future` per request) — fixed a bug where
  concurrent `send_command()` calls crashed with "cannot call recv while another coroutine
  is already running recv"; a naive `asyncio.Lock` "fixed" that but serialized everything
  (30s/segment = 5+ hours total) — replaced with a proper background reader task.
- ✅ **FlareSolverr auto-solve**: when the tab is stuck on "Just a moment...", we call
  FlareSolverr to solve CF headlessly, then inject the resulting cookies into the live
  Vivaldi tab via `Network.setCookie`. Confirmed to pass CF **instantly** — but only after
  also overriding the tab's User-Agent (`Network.setUserAgentOverride`) to exactly match
  FlareSolverr's UA string. Cloudflare binds `cf_clearance` to the UA that requested it;
  Vivaldi's real UA (Chrome/146) vs FlareSolverr's bundled Chrome (Chrome/148) mismatch was
  silently invalidating the injected cookie.
- ✅ M3U8 capture: reload the page (NOT `ignoreCache:true` — that re-triggers a fresh CF
  challenge even on an already-passed tab) + auto-click play + capture via
  `Network.responseReceived` + `Network.getResponseBody`, picking the manifest that actually
  has segment lines (vs. a master/variant playlist with no segments).

### What's NOT working yet — segment byte capture:
Two JS `fetch()`-based approaches were tried and BOTH confirmed broken (not slow — actually
wrong):
1. `fetch(url, {mode: 'no-cors'})` → "succeeds" (`ok: true`) but the response is opaque;
   `arrayBuffer()` always resolves to 0 bytes. Looked like success, silently wrote empty files.
2. `fetch(url)` (default `cors` mode) → real CORS block: `TypeError: Failed to fetch` on
   100% of segments. This CDN does not send `Access-Control-Allow-Origin`.

**Conclusion**: page-context `fetch()` cannot read segment bytes on this CDN, period — no
mode works. The only way to read them is via CDP's `Network` domain (`Network.getResponseBody`),
which operates below the page's CORS layer. This is exactly how the M3U8 body itself was
already being captured successfully.

**Latest implementation** (`capture_segments_live` in `cdp_fetch.py`, committed but NOT yet
verified with a live end-to-end run due to CF rate-limiting from heavy testing this session):
- Background task drains CDP events continuously; the instant a `Network.responseReceived`
  fires for a segment URL, fires `Network.getResponseBody` immediately (Chrome only keeps
  bodies in memory ~10s after the response completes — must react fast, not poll/batch later).
- Since the player only naturally buffers a few segments ahead of the playhead, we actively
  seek `video.currentTime` forward in ~20s steps across the whole timeline (derived from
  `#EXTINF` segment duration × segment count) to force `hls.js` to request segments spread
  across the full movie, capturing each shortly after it's requested.

## Why testing stalled this session
Cloudflare on pelisjuanita.com appears to apply request-rate heuristics: after ~10+ page
reloads within an hour during iterative testing, the tab kept re-entering "Just a moment..."
even with valid injected cookies + matching UA. This is very likely a *testing volume*
artifact, not a code bug — but it means the newest `capture_segments_live` path has not yet
had a clean end-to-end run. **Next session: wait for the CF rate-limit to cool down (or use
a different test URL), then run `darkdm-py cdp-fetch <pelisjuanita-url> -o out.mp4` once.**

## Architecture reference
- Non-CF default flow: `darkdm-py/darkdm/cli.py` → `DarkDM.download()` (capture.js + aiohttp)
- CF flow: `darkdm-py/darkdm/cdp_fetch.py` → `cdp_fetch()` (CDP-only, no aiohttp for segments)
- Both share the same `darkdm-py` CLI entrypoint, dispatched manually in `cli.py:main()`

## Existing reference implementations (do not duplicate, consult when stuck)
- `/usr/local/lib/darkdm/capture.js` — Playwright-based capture, proven fast for non-CF sites
- `darkdm/src-tauri/src/downloader/cdp_fetch.rs` — Rust CDP fetch-via-page-context (same
  CORS/opaque-response problem exists there too, was never confirmed fully working per
  progress.md — "1/641 segment capturado, luego Chrome descarta los bodies")
- `darkdm/extension/background.js` — passive `chrome.webRequest` capture of M3U8 only (does
  not handle individual segment capture in the code that exists today)
