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

## 🔧 CF flow (`darkdm-py cdp-fetch <url>`) — IN PROGRESS, one blocker left (iframe targeting)
Connects to an already-running Vivaldi/Chromium (CDP port 9222), passes Cloudflare, captures
a fresh M3U8, then must capture all ~641 `.ts` segments. **CF passing + M3U8 capture are now
solid. The only remaining blocker is that the seek code targets the wrong frame.**

### ✅ What's confirmed working
- **Tab discovery + connect** to existing Vivaldi/Chromium via CDP.
- **CDP client (fixed a critical bug this session)**: `drain_events()` and the background
  `_reader_loop()` were BOTH calling `ws.recv()` concurrently — two consumers of one
  websocket steal each other's frames, so command responses and events were silently lost at
  random (this alone made any event-driven capture unreliable). Now there is exactly ONE
  reader loop; it routes command responses to their `asyncio.Future`s and pushes events into
  an `asyncio.Queue` + optional live `on_event()` handlers. `drain_events()` is now sync and
  only pops the queue (never touches the socket).
- **FlareSolverr auto-solve** (`Network.setCookie` + **`Network.setUserAgentOverride`**):
  Cloudflare binds `cf_clearance` to the exact UA that requested it; Vivaldi's real UA
  (Chrome/146) vs FlareSolverr's bundled Chrome (Chrome/148) mismatch silently invalidated
  the injected cookie until we started overriding the UA to match. **Now also solves CF when a
  reload RE-triggers the challenge** (previously only handled the case where the tab STARTED
  challenged), then reloads once more so the fresh `cf_clearance` is actually sent. Confirmed:
  **CF passes reliably** (title goes from "Just a moment..." to the real movie title).
- **M3U8 capture**: reload the page (NOT `ignoreCache:true` — that re-triggers a fresh CF
  challenge even on an already-passed tab) + auto-click play + capture via
  `Network.responseReceived` + `Network.getResponseBody`, picking the manifest that actually
  has segment lines (vs. a master/variant playlist). Confirmed capturing the ~139 KB / 641-
  segment media playlist.
- **Segment byte capture — rewritten on the CDP `Fetch` domain** (`capture_segments_live`):
  `Fetch.enable({patterns:[{urlPattern:'*.ts*',requestStage:'Response'}, ...]})` PAUSES each
  segment request *after* its response arrives but *before* the body is consumed, and keeps it
  paused until we call `Fetch.continueRequest`. So `Fetch.getResponseBody` reads the body with
  **no eviction window** (unlike `Network.getResponseBody`, which Chrome evicts ~10s after the
  response completes — the old fragile race). It also operates below the page's CORS layer, so
  the CDN's missing `Access-Control-Allow-Origin` is irrelevant. Bodies are written to disk
  **incrementally on capture** (flat RAM, crash-safe) in playlist order. **Verified in
  isolation with unit tests** (event routing / single-consumer / `handle_paused` decision
  logic: 200→read+continue, non-segment→continue only, 403→continue without storing a bad
  body — all pass).

### ⛔ The one remaining blocker — seek targets the wrong frame (iframe)
Diagnosed live via a standalone CDP probe. The page's TOP document has exactly one `<video>`
— but it's the **site intro** (`intro.mp4`, duration ~4.5 s, plain mp4, `window.hls`=false).
The **real HLS player (hls.js) lives inside an iframe**: `player.php?id=...`. So the current
seek/`play()` JS runs `document.querySelector('video')` on the top document, drives the 4.5 s
intro, and **hls.js in the iframe is never nudged → 0 segments requested → 0 captured**.

**Fix (next step, well-scoped):** run the seek/play/hls-buffer-boost JS in the **iframe's
execution context**, not the top document:
1. `Page.enable` + `Runtime.enable`, collect `Runtime.executionContextCreated` events and/or
   `Page.getFrameTree`.
2. Pick the child frame whose URL contains `player.php` (or whose context has a `<video>` with
   a real (>60 s) duration / `window.hls`).
3. Pass that context's id as `contextId` to every `Runtime.evaluate` that seeks/plays.
The `Fetch`-domain **capture handler already works frame-agnostically** (it filters by URL
pattern, so it captures segments no matter which frame requested them) — ONLY the
seek-driving JS needs the iframe `contextId`. Everything else (CF, M3U8, Fetch capture, disk
write, ffmpeg concat) is already in place.

### Note on CF rate-limiting during testing
pelisjuanita.com applies request-rate heuristics: after ~10+ reloads in a short window it
re-arms "Just a moment..." more aggressively. The FlareSolverr-after-reload fix handles this,
but to iterate fast on the iframe fix, prefer probing the ALREADY-loaded tab (which has
already passed CF and has the player mounted) rather than reloading each attempt.

## Architecture reference
- Non-CF default flow: `darkdm-py/darkdm/cli.py` → `DarkDM.download()` (capture.js + aiohttp)
- CF flow: `darkdm-py/darkdm/cdp_fetch.py` → `cdp_fetch()` (CDP-only, no aiohttp for segments)
- Both share the same `darkdm-py` CLI entrypoint, dispatched manually in `cli.py:main()`

## Existing reference implementations (do not duplicate, consult when stuck)
- `/usr/local/lib/darkdm/capture.js` — Playwright-based capture, proven fast for non-CF sites
- `darkdm/src-tauri/src/downloader/cdp_fetch.rs` — Rust CDP fetch-via-page-context (used
  page-context `fetch()`, which we've now confirmed can't read segment bytes on this CDN;
  the Python `Fetch`-domain approach here supersedes it — "1/641 segment capturado, luego
  Chrome descarta los bodies" in progress.md was the `Network.getResponseBody` eviction race
  that the `Fetch`-domain rewrite eliminates)
- `darkdm/extension/background.js` — passive `chrome.webRequest` capture of M3U8 only (does
  not handle individual segment capture in the code that exists today)

## Key CDP facts learned (segment capture)
- **`Fetch.getResponseBody` has no eviction window** — valid as long as the request is paused
  in the Response stage; the request stays paused until `Fetch.continueRequest`. This is the
  crucial advantage over `Network.getResponseBody` (~10 s eviction after response completes).
- A `Fetch.requestPaused` event is at the **Response stage** iff `responseStatusCode` is
  present in its params (Request stage otherwise).
- `Fetch.enable` `patterns` with `urlPattern` wildcards let you pause ONLY segment URLs so the
  rest of the page loads normally (pausing everything would stall the player).
- One websocket = one consumer. Never call `ws.recv()` from two coroutines.
- `Runtime.evaluate` accepts a `contextId` to run JS in a specific frame/iframe context —
  required whenever the real player is inside an iframe (as here).
