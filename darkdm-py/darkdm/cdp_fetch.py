#!/usr/bin/env python3
"""
CDP-based segment fetcher for darkdm-py.

Connects to existing Chrome tab at CDP port, captures M3U8 + segments via Fetch.enable.
"""

import asyncio
import base64
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Optional

import aiohttp
import websockets
from websockets.client import WebSocketClientProtocol


async def solve_cloudflare(url: str, flaresolverr_url: str = "http://localhost:8191/v1") -> dict:
    """Solve Cloudflare challenge via FlareSolverr and return cookies."""
    async with aiohttp.ClientSession() as session:
        async with session.post(flaresolverr_url, json={
            "cmd": "request.get",
            "url": url,
            "maxTimeout": 60000
        }) as resp:
            data = await resp.json()
    
    if data.get("status") != "ok":
        raise RuntimeError(f"FlareSolverr failed: {data.get('message')}")
    
    solution = data.get("solution", {})
    cookies = solution.get("cookies", [])
    user_agent = solution.get("userAgent", "")
    
    return {"cookies": cookies, "user_agent": user_agent}


class CDPClient:
    """CDP WebSocket client with concurrent request support."""
    
    def __init__(self, ws_url: str):
        self.ws_url = ws_url
        self.ws: Optional[WebSocketClientProtocol] = None
        self.msg_id = 0
        self.pending_responses: dict[int, asyncio.Future] = {}
        # Events are pushed here by the SINGLE reader loop and consumed by
        # drain_events()/get_events(). Using a Queue (not a bare list + a
        # second ws.recv()) is critical: the websocket must have exactly ONE
        # consumer. The previous design had _reader_loop() AND drain_events()
        # both calling ws.recv() concurrently, so they stole each other's
        # frames — command responses and events were silently lost at random.
        self.event_queue: asyncio.Queue = asyncio.Queue()
        # Optional live handlers invoked (as tasks) for every event whose
        # method matches. Lets capture code react to Fetch.requestPaused the
        # instant it arrives, without polling.
        self.event_handlers: dict[str, list] = {}
        self.reader_task: Optional[asyncio.Task] = None
    
    def on_event(self, method: str, handler):
        """Register an async handler called for each event with this method."""
        self.event_handlers.setdefault(method, []).append(handler)
    
    async def connect(self):
        """Connect to CDP WebSocket and start reader task."""
        # max_size=None: some response bodies (segments) are multi-MB and the
        # default websockets frame limit (1 MiB) would drop them.
        self.ws = await websockets.connect(self.ws_url, max_size=None)
        self.reader_task = asyncio.create_task(self._reader_loop())
    
    async def disconnect(self):
        """Close CDP connection."""
        if self.reader_task:
            self.reader_task.cancel()
        if self.ws:
            await self.ws.close()
    
    async def _reader_loop(self):
        """SINGLE consumer of the WebSocket. Routes command responses to their
        futures and events to the queue + any registered handlers."""
        try:
            while True:
                msg_text = await self.ws.recv()
                msg = json.loads(msg_text)
                
                if "id" in msg:
                    # Response to a command
                    msg_id = msg["id"]
                    if msg_id in self.pending_responses:
                        future = self.pending_responses.pop(msg_id)
                        if not future.done():
                            if "error" in msg:
                                future.set_exception(RuntimeError(f"CDP error: {msg['error']}"))
                            else:
                                future.set_result(msg.get("result", {}))
                elif "method" in msg:
                    # Event routing. If a live handler is registered for this
                    # method, dispatch to it and do NOT also buffer it in the
                    # queue (otherwise high-volume events like
                    # Fetch.requestPaused would grow the queue unbounded, since
                    # nothing drains handled events). Unhandled events go to the
                    # queue for pollers like the M3U8-capture loop.
                    method = msg["method"]
                    handlers = self.event_handlers.get(method)
                    if handlers:
                        for h in handlers:
                            asyncio.create_task(h(msg))
                    else:
                        self.event_queue.put_nowait(msg)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"Reader loop error: {e}")
    
    async def send_command(self, method: str, params: dict = None, timeout: float = 10.0) -> dict:
        """Send a CDP command and wait for response (concurrent-safe)."""
        if not self.ws:
            raise RuntimeError("Not connected to CDP")
        
        self.msg_id += 1
        msg_id = self.msg_id
        
        cmd = {"id": msg_id, "method": method}
        if params:
            cmd["params"] = params
        
        # Create future for this response
        future = asyncio.Future()
        self.pending_responses[msg_id] = future
        
        # Send command
        await self.ws.send(json.dumps(cmd))
        
        # Wait for response (reader task will resolve the future)
        try:
            result = await asyncio.wait_for(future, timeout=timeout)
            return result
        except asyncio.TimeoutError:
            self.pending_responses.pop(msg_id, None)
            raise TimeoutError(f"CDP command {method} timed out")
    
    def drain_events(self) -> list:
        """Return all events buffered since the last drain (non-blocking).

        NOTE: no longer async and no longer touches the websocket — it only
        pops from the queue the single reader loop fills. This removes the
        dual-consumer race that used to lose messages."""
        events = []
        while True:
            try:
                events.append(self.event_queue.get_nowait())
            except asyncio.QueueEmpty:
                break
        return events


# NOTE: the 4 functions below (find_best_tab, capture_m3u8_via_fetch_api,
# capture_segments_via_fetch, download_segments_via_cdp) are DEAD CODE from
# earlier failed iterations this session — kept for reference, not called
# by cdp_fetch() anymore. See STATUS.md for why each was abandoned:
#   - capture_segments_via_fetch: Fetch.enable + Fetch.requestPaused never
#     fired for segment URLs (0/641 captured, root cause never found)
#   - download_segments_via_cdp: page-context fetch() — no-cors gives
#     unreadable opaque 0-byte bodies; default cors mode gets a real CORS
#     block (this CDN sends no Access-Control-Allow-Origin)
# Current working approach: capture_segments_live() below, using CDP
# Network.getResponseBody instead of page-context fetch().
async def find_best_tab(client: CDPClient, page_url: str, m3u8_host: str) -> str:
    """Find the best tab to use (priority: m3u8 host > page origin > non-about:blank)."""
    resp = await client.send_command("Target.getTargets")
    targets = resp.get("targetInfos", [])
    
    best_tab_id = None
    best_priority = -1
    
    for target in targets:
        if target.get("type") != "page":
            continue
        
        url = target.get("url", "")
        tab_id = target.get("targetId")
        
        # Priority: m3u8 host > page origin > non-about:blank
        priority = -1
        if m3u8_host in url:
            priority = 2
        elif page_url and url.startswith(page_url.split("/", 3)[0:3]):  # same origin
            priority = 1
        elif not url.startswith("about:"):
            priority = 0
        
        if priority > best_priority:
            best_priority = priority
            best_tab_id = tab_id
    
    if not best_tab_id:
        raise RuntimeError("No suitable tab found")
    
    return best_tab_id


async def capture_m3u8_via_fetch_api(client: CDPClient, m3u8_url: str) -> str:
    """Capture M3U8 body by fetching it via JavaScript (like the extension does)."""
    # Use Runtime.evaluate to fetch the M3U8 with credentials
    js_code = f"""
    (async () => {{
        try {{
            const r = await fetch('{m3u8_url}', {{ credentials: 'include' }});
            if (!r.ok) return {{ ok: false, error: 'HTTP ' + r.status }};
            const text = await r.text();
            return {{ ok: true, text: text }};
        }} catch (e) {{
            return {{ ok: false, error: String(e) }};
        }}
    }})()
    """
    
    resp = await client.send_command("Runtime.evaluate", {
        "expression": js_code,
        "awaitPromise": True,
        "returnByValue": True,
    })
    
    # Runtime.evaluate returns: { exceptionDetails?, result? }
    # result has: { type, value, ... }
    if "exceptionDetails" in resp:
        raise RuntimeError(f"JS error: {resp['exceptionDetails']}")
    
    result_obj = resp.get("result", {})
    result = result_obj.get("value", {})
    
    if not result.get("ok"):
        raise RuntimeError(f"Fetch failed: {result.get('error', 'unknown')}")
    
    return result.get("text", "")


def estimate_segment_duration(m3u8_body: str, default: float = 6.0) -> float:
    """Read the first #EXTINF: value to know how many seconds of video each
    segment covers — used to compute how far to seek through the timeline."""
    m = re.search(r"#EXTINF:([\d.]+)", m3u8_body)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            pass
    return default


def parse_m3u8_segments(m3u8_body: str, base_url: str) -> list[str]:
    """Parse M3U8 and return list of segment URLs."""
    segments = []
    for line in m3u8_body.split("\n"):
        line = line.strip()
        if line and not line.startswith("#"):
            # It's a segment URL
            if line.startswith("http"):
                segments.append(line)
            else:
                # Relative URL
                base = base_url.rsplit("/", 1)[0]
                segments.append(f"{base}/{line}")
    return segments


async def capture_segments_via_fetch(
    client: CDPClient,
    segments: list[str],
    output_path: Path,
) -> None:
    """Capture segments via Fetch.enable + Fetch.requestPaused."""
    total = len(segments)
    
    # Build basename set for matching
    seg_set = set()
    for url in segments:
        basename = url.rsplit("/", 1)[-1].split("?")[0]
        seg_set.add(basename)
    
    # Enable Fetch for .ts and .m4s
    await client.send_command("Fetch.enable", {
        "patterns": [
            {"urlPattern": "*.ts*", "requestStage": "Response"},
            {"urlPattern": "*.m4s*", "requestStage": "Response"},
        ]
    })
    
    # Create temp dir
    temp_dir = Path(tempfile.gettempdir()) / f"darkdm-cdp-{Path.cwd().name}"
    temp_dir.mkdir(parents=True, exist_ok=True)
    
    bodies = {}
    seen_urls = set()
    
    start = asyncio.get_event_loop().time()
    max_wait = 120
    last_progress = start
    
    print(f"⏬ Capturing {total} segments via Fetch.requestPaused (max {max_wait}s)...")
    
    while asyncio.get_event_loop().time() - start < max_wait:
        if len(bodies) >= total:
            print(f"✓ All {total} segments captured")
            break
        
        now = asyncio.get_event_loop().time()
        if now - last_progress >= 3:
            print(f"  [{len(bodies)}/{total}] captured so far")
            last_progress = now
        
        events = client.drain_events()
        for ev in events:
            if ev.get("method") == "Fetch.requestPaused":
                params = ev["params"]
                request_id = params["requestId"]
                req_url = params["request"]["url"]
                
                # Match by basename
                basename = req_url.rsplit("/", 1)[-1].split("?")[0]
                
                if basename in seg_set and req_url not in seen_urls:
                    seen_urls.add(req_url)
                    
                    # Find index
                    idx = None
                    for i, seg_url in enumerate(segments):
                        seg_basename = seg_url.rsplit("/", 1)[-1].split("?")[0]
                        if seg_basename == basename:
                            idx = i
                            break
                    
                    if idx is not None:
                        # Capture body
                        try:
                            resp = await client.send_command(
                                "Fetch.getResponseBody",
                                {"requestId": request_id},
                                timeout=10
                            )
                            body_b64 = resp.get("body", "")
                            if body_b64:
                                bodies[idx] = base64.b64decode(body_b64)
                        except Exception as e:
                            print(f"  ⚠️  Fetch.getResponseBody failed for seg {idx}: {e}")
                        
                        # Continue request
                        try:
                            await client.send_command(
                                "Fetch.continueRequest",
                                {"requestId": request_id},
                                timeout=5
                            )
                        except:
                            pass
                    else:
                        # Not a segment we care about, continue anyway
                        try:
                            await client.send_command(
                                "Fetch.continueRequest",
                                {"requestId": request_id},
                                timeout=5
                            )
                        except:
                            pass
                else:
                    # Not a segment, continue
                    try:
                        await client.send_command(
                            "Fetch.continueRequest",
                            {"requestId": request_id},
                            timeout=5
                        )
                    except:
                        pass
        
        await asyncio.sleep(0.1)
    
    print(f"✓ Captured {len(bodies)}/{total} segments")
    
    if not bodies:
        raise RuntimeError("No segments captured")
    
    # Write segments to disk
    print("💾 Writing segments to disk...")
    written = 0
    for idx in range(total):
        if idx in bodies:
            path = temp_dir / f"seg-{idx:06d}.ts"
            path.write_bytes(bodies[idx])
            written += 1
    
    print(f"✓ Wrote {written}/{total} segments")
    
    if written == 0:
        raise RuntimeError("No segments written")
    
    # Mux with ffmpeg
    print("🎬 Muxing to MP4 with ffmpeg...")
    concat_file = temp_dir / "concat.txt"
    concat_content = ""
    for idx in range(total):
        path = temp_dir / f"seg-{idx:06d}.ts"
        if path.exists():
            concat_content += f"file '{path}'\n"
    
    concat_file.write_text(concat_content)
    
    output_path.parent.mkdir(parents=True, exist_ok=True)
    
    result = subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "warning",
            "-f", "concat", "-safe", "0", "-i", str(concat_file),
            "-c", "copy", "-movflags", "+faststart", str(output_path)
        ],
        capture_output=True
    )
    
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr.decode()}")
    
    # Cleanup
    import shutil
    shutil.rmtree(temp_dir, ignore_errors=True)
    
    print()
    print(f"✅ Saved to {output_path}")


async def capture_segments_live(client: CDPClient, segments: list, output: Path,
                                  segment_duration: float = 10.0) -> None:
    """
    Capture .ts/.m4s segments via the CDP **Fetch** domain (request interception
    paused at the Response stage), NOT via Network.getResponseBody.

    Why the Fetch domain (see memory decision 2026-07-02):
    - Page-context fetch() can't read segment bytes on these CDNs at all:
      'cors' mode → real CORS block (no Access-Control-Allow-Origin);
      'no-cors' mode → opaque response, body always 0 bytes.
    - Network.getResponseBody works but Chrome EVICTS the body ~10s after the
      response completes, forcing a fragile race (must call getResponseBody
      within ~10s of every responseReceived) plus a slow seek-sweep, and it
      still dropped segments.
    - Fetch.enable(requestStage=Response) PAUSES each matching request after
      the response arrives but before its body is consumed, and it STAYS
      paused until we call continueRequest. So Fetch.getResponseBody has NO
      eviction window — the body is guaranteed readable while paused. This
      also operates below the page's CORS layer, so CORS is irrelevant.
    - We still nudge the <video> playhead forward to make hls.js REQUEST the
      later segments (a player won't fetch the whole movie without playing),
      but capture no longer races against eviction — every requested segment
      is reliably captured because it's frozen until we read it.
    """
    import aiofiles

    temp_dir = Path(tempfile.mkdtemp(prefix="darkdm_"))
    # Map each segment URL to its playlist index so we can name files in
    # playback order and support resume. Writing to disk IMMEDIATELY on capture
    # (instead of buffering all bodies in RAM until the end) means an
    # interruption keeps everything captured so far, and RAM stays flat even
    # for multi-GB movies.
    url_to_idx = {u: i for i, u in enumerate(segments)}
    segment_url_set = set(segments)
    captured_urls: set = set()
    stop_capturing = asyncio.Event()

    # Resume: count any segment files already on disk from a prior run of THIS
    # temp dir (fresh mkdtemp each run, so normally empty — kept for future
    # resume support where temp_dir is stable).
    def seg_path_for(url: str) -> Path:
        return temp_dir / f"seg_{url_to_idx[url]:05d}.ts"

    async def handle_paused(msg: dict):
        """Called for every Fetch.requestPaused event. If it's a segment paused
        at the Response stage, read its (frozen) body, write it to disk, then
        let the request continue."""
        params = msg.get("params", {})
        request_id = params.get("requestId")
        url = params.get("request", {}).get("url", "")
        # A request is at the Response stage iff responseStatusCode is present.
        at_response = "responseStatusCode" in params

        try:
            if not at_response:
                # Request stage (patterns below only ask for Response stage, but
                # be defensive): just let it proceed to the network.
                await client.send_command("Fetch.continueRequest", {"requestId": request_id}, timeout=10)
                return

            is_segment = url in segment_url_set
            already_have = url in captured_urls

            if is_segment and not already_have:
                status = params.get("responseStatusCode", 0)
                if status == 200 or status == 206:
                    resp = await client.send_command(
                        "Fetch.getResponseBody", {"requestId": request_id}, timeout=20
                    )
                    body_b64 = resp.get("body", "")
                    if body_b64:
                        is_b64 = resp.get("base64Encoded", True)
                        body = base64.b64decode(body_b64) if is_b64 else body_b64.encode("utf-8")
                        if len(body) > 0:
                            # Write to disk immediately (RAM stays flat, crash-safe)
                            async with aiofiles.open(seg_path_for(url), "wb") as f:
                                await f.write(body)
                            captured_urls.add(url)
            # Always let the response continue so the player keeps buffering.
            await client.send_command("Fetch.continueRequest", {"requestId": request_id}, timeout=10)
        except Exception:
            # If anything fails, still try to unblock the request so playback
            # (and thus further segment requests) isn't frozen forever.
            try:
                await client.send_command("Fetch.continueRequest", {"requestId": request_id}, timeout=5)
            except Exception:
                pass

    # Register the live handler BEFORE enabling Fetch so we never miss a pause.
    client.on_event("Fetch.requestPaused", handle_paused)

    # Enable Fetch interception, but ONLY for segment-like URLs, at the
    # Response stage. Filtering by pattern means normal page/API requests are
    # NOT paused (which would stall the player); only .ts/.m4s segments are.
    await client.send_command("Fetch.enable", {
        "patterns": [
            {"urlPattern": "*.ts*", "requestStage": "Response"},
            {"urlPattern": "*.m4s*", "requestStage": "Response"},
            {"urlPattern": "*seg*", "requestStage": "Response"},
        ]
    })

    try:
        total_duration = len(segments) * segment_duration
        print(f"⏩ Driving playback across ~{total_duration/60:.0f}min timeline to make hls.js request every segment...")
        print(f"   (Fetch-domain capture: each segment is frozen until read — no eviction race)")

        # First, try to raise hls.js's buffer ceiling so it fetches far ahead
        # on its own — dramatically reduces how much manual seeking we need.
        boost_js = """
        (function() {
            try {
                // hls.js commonly stores its instance on the <video> or window.
                let hls = window.hls || window.Hls_instance || null;
                if (!hls) {
                    const v = document.querySelector('video');
                    if (v && v.hls) hls = v.hls;
                }
                if (hls && hls.config) {
                    hls.config.maxBufferLength = 60;
                    hls.config.maxMaxBufferLength = 7200;      // up to 2h buffered
                    hls.config.maxBufferSize = 600*1000*1000;  // 600 MB
                    return 'boosted';
                }
            } catch (e) { return 'err:' + e; }
            return 'no-hls';
        })()
        """
        try:
            r = await client.send_command("Runtime.evaluate", {"expression": boost_js, "returnByValue": True}, timeout=5)
            print(f"   hls.js buffer boost: {r.get('result', {}).get('value')}")
        except Exception:
            pass

        # Seek forward through the timeline. With Response-stage pausing, each
        # segment near the playhead is captured reliably. Step must be smaller
        # than the buffer window so we don't skip past un-requested ranges.
        seek_step = 25.0   # seconds of video timeline per seek
        settle_time = 1.0  # real seconds to wait after each seek
        t = 0.0
        last_report = 0
        while t < total_duration + seek_step:
            js = f"""
            (function() {{
                const v = document.querySelector('video');
                if (v) {{ try {{ v.muted = true; v.currentTime = {t}; if (v.paused) v.play().catch(()=>{{}}); }} catch(e){{}} return true; }}
                return false;
            }})()
            """
            try:
                await client.send_command("Runtime.evaluate", {"expression": js}, timeout=5)
            except Exception:
                pass
            await asyncio.sleep(settle_time)
            t += seek_step

            got = len(captured_urls)
            if got - last_report >= 10:
                pct = 100 * got / len(segments)
                print(f"  📥 Captured {got}/{len(segments)} segments ({pct:.0f}%) — playhead ~{t/60:.0f}min")
                last_report = got
            # Early exit if we already have everything.
            if got >= len(segments):
                print(f"  ✓ All {got} segments captured — stopping sweep early")
                break

        # Grace period for the final in-flight captures to land.
        await asyncio.sleep(2)

        # Gap-fill pass: for any still-missing segments, seek precisely to each
        # gap's timestamp to force hls.js to request exactly that segment.
        # Two rounds, since a single precise seek sometimes lands mid-buffer.
        for gap_round in range(2):
            missing_idx = [i for i, u in enumerate(segments) if u not in captured_urls]
            if not missing_idx:
                break
            print(f"🔁 Gap-fill pass {gap_round+1}: {len(missing_idx)} missing segment(s)...")
            for i in missing_idx:
                if segments[i] in captured_urls:
                    continue
                ts = i * segment_duration
                js = f"""(function(){{const v=document.querySelector('video');if(v){{try{{v.currentTime={ts};if(v.paused)v.play().catch(()=>{{}});}}catch(e){{}}return true;}}return false;}})()"""
                try:
                    await client.send_command("Runtime.evaluate", {"expression": js}, timeout=5)
                except Exception:
                    pass
                await asyncio.sleep(0.7)
            await asyncio.sleep(2)
    finally:
        stop_capturing.set()
        try:
            await client.send_command("Fetch.disable", timeout=5)
        except Exception:
            pass
    
    print(f"✓ Captured {len(captured_urls)}/{len(segments)} segments")
    
    if len(captured_urls) == 0:
        raise RuntimeError("No segments captured")
    
    # Segments were already written to disk incrementally during capture.
    # Build the concat list in playlist order, including only what we have.
    segment_files = []
    for i, url in enumerate(segments):
        if url in captured_urls:
            segment_files.append(temp_dir / f"seg_{i:05d}.ts")
    
    missing = len(segments) - len(segment_files)
    if missing:
        print(f"⚠️  {missing} segments missing (will produce a shorter/gapped video)")
    
    # Concat with ffmpeg (playlist order — see the segment merge-order bug fix)
    concat_file = temp_dir / "concat.txt"
    with open(concat_file, "w") as f:
        for seg_file in segment_files:
            f.write(f"file '{seg_file}'\n")
    
    print(f"🎬 Concatenating {len(segment_files)} segments with ffmpeg...")
    result = subprocess.run(
        ["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(concat_file), "-c", "copy", str(output)],
        capture_output=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr.decode()}")
    
    import shutil
    shutil.rmtree(temp_dir, ignore_errors=True)
    print(f"✅ Saved to {output}")


async def download_segments_via_cdp(client: CDPClient, segments: list, output: Path) -> None:
    """Download segments via single JS script that fetches all in parallel."""
    import aiofiles
    
    temp_dir = Path(tempfile.mkdtemp(prefix="darkdm_"))
    print(f"📥 Downloading {len(segments)} segments via browser-side parallel fetch...")
    
    # Build JS that fetches all segments in parallel (batches of 20)
    js = f"""
    (async () => {{
        const urls = {json.dumps(segments)};
        const results = [];
        const batchSize = 20;
        
        for (let i = 0; i < urls.length; i += batchSize) {{
            const batch = urls.slice(i, Math.min(i + batchSize, urls.length));
            const promises = batch.map(async (url, idx) => {{
                try {{
                    // IMPORTANT: do NOT use mode:'no-cors' — that always
                    // returns an opaque Response whose arrayBuffer() is
                    // stuck at 0 bytes, so JS can never read the real body
                    // (looks like success, writes empty files). The site's
                    // own HLS.js player reads these same segment bytes to
                    // feed MediaSource, so the CDN must already send valid
                    // CORS headers — default 'cors' mode works and lets us
                    // see the real HTTP status too.
                    const r = await fetch(url, {{ credentials: 'include' }});
                    if (!r.ok) {{
                        return {{ idx: i + idx, ok: false, error: `HTTP ${{r.status}}` }};
                    }}
                    const ab = await r.arrayBuffer();
                    const u8 = new Uint8Array(ab);
                    if (u8.length === 0) {{
                        return {{ idx: i + idx, ok: false, error: 'empty body' }};
                    }}
                    let bin = '';
                    for (let j = 0; j < u8.length; j += 0x8000) {{
                        const chunk = u8.subarray(j, Math.min(j + 0x8000, u8.length));
                        bin += String.fromCharCode.apply(null, chunk);
                    }}
                    return {{ idx: i + idx, ok: true, body: btoa(bin) }};
                }} catch (e) {{
                    return {{ idx: i + idx, ok: false, error: String(e) }};
                }}
            }});
            const batchResults = await Promise.all(promises);
            results.push(...batchResults);
            
            // Progress update
            if (results.length % 100 === 0) {{
                console.log(`Downloaded ${{results.length}}/${{urls.length}}`);
            }}
        }}
        
        return {{ ok: true, segments: results }};
    }})()
    """
    
    print("  Executing browser-side fetch (this may take 2-5 minutes)...")
    result = await client.send_command("Runtime.evaluate", {
        "expression": js,
        "awaitPromise": True,
        "returnByValue": True,
    }, timeout=600)  # 10 minutes max
    
    value = result.get("result", {}).get("value", {})
    if not value.get("ok"):
        raise RuntimeError("Browser-side fetch failed")
    
    segment_results = value.get("segments", [])
    ok_count = sum(1 for s in segment_results if s.get("ok"))
    print(f"✓ Browser fetched {ok_count}/{len(segments)} segments successfully")
    
    if ok_count == 0 and segment_results:
        # Show a sample of errors to diagnose (e.g. all "HTTP 403", all "empty body")
        sample_errors = [s.get("error", "?") for s in segment_results[:5] if not s.get("ok")]
        print(f"  Sample errors: {sample_errors}")
    
    # Write segments to disk
    print("💾 Writing segments to disk...")
    segment_files = []
    for seg in segment_results:
        if seg.get("ok"):
            idx = seg["idx"]
            body_b64 = seg.get("body", "")
            if body_b64:
                seg_path = temp_dir / f"seg_{idx:05d}.ts"
                async with aiofiles.open(seg_path, "wb") as f:
                    await f.write(base64.b64decode(body_b64))
                segment_files.append(seg_path)
    
    segment_files.sort()
    print(f"✓ Downloaded {len(segment_files)}/{len(segments)} segments")
    
    if len(segment_files) == 0:
        raise RuntimeError("No segments downloaded")
    
    # Create concat file for ffmpeg
    concat_file = temp_dir / "concat.txt"
    with open(concat_file, "w") as f:
        for seg_file in segment_files:
            f.write(f"file '{seg_file}'\n")
    
    # Concat with ffmpeg
    print(f"🎬 Concatenating {len(segment_files)} segments with ffmpeg...")
    result = subprocess.run(
        ["ffmpeg", "-f", "concat", "-safe", "0", "-i", str(concat_file), "-c", "copy", str(output)],
        capture_output=True,
    )
    
    if result.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {result.stderr.decode()}")
    
    # Cleanup
    import shutil
    shutil.rmtree(temp_dir, ignore_errors=True)
    
    print(f"✅ Saved to {output}")


async def cdp_fetch(
    page_url: str,
    output: Path,
    cdp_port: int = 9222,
    auto_click: bool = True,
    use_flaresolverr: bool = False,
    flaresolverr_url: str = "http://localhost:8191/v1",
) -> None:
    """Main CDP fetch function. Connects to existing Chrome tab, captures M3U8 + segments."""
    
    # Get list of tabs from HTTP endpoint
    print(f"🔗 Connecting to Chrome at 127.0.0.1:{cdp_port}...")
    async with aiohttp.ClientSession() as session:
        async with session.get(f"http://127.0.0.1:{cdp_port}/json") as resp:
            tabs = await resp.json()
    
    # Find the tab with the page URL (may be in CF challenge or already loaded)
    best_tab = None
    page_host = page_url.split("/")[2] if "/" in page_url else page_url
    
    # First try: tab with matching URL that's NOT in CF challenge
    for tab in tabs:
        if tab.get("type") != "page":
            continue
        url = tab.get("url", "")
        title = tab.get("title", "")
        if "Just a moment" in title or "Cloudflare" in title:
            continue
        if page_host in url or page_url in url:
            best_tab = tab
            break
    
    # Second try: tab with matching URL even if in CF challenge (we'll wait for it)
    if not best_tab:
        for tab in tabs:
            if tab.get("type") != "page":
                continue
            url = tab.get("url", "")
            if page_host in url or page_url in url:
                best_tab = tab
                print(f"⏳ Tab is in Cloudflare challenge, will wait for it to resolve...")
                break
    
    # Third try: any page tab (including New Tab)
    if not best_tab:
        for tab in tabs:
            if tab.get("type") == "page":
                best_tab = tab
                break
    
    if not best_tab:
        raise RuntimeError(f"No page tab found in Chrome. Please open Chrome with --remote-debugging-port={cdp_port}")
    
    # Connect to tab WebSocket
    ws_url = best_tab["webSocketDebuggerUrl"]
    print(f"✓ Using tab: {best_tab['title'][:60]}")
    print(f"🔗 Connecting to {ws_url}...")
    
    client = CDPClient(ws_url)
    await client.connect()

    async def get_title() -> str:
        try:
            r = await client.send_command("Runtime.evaluate", {"expression": "document.title"})
            return r.get("result", {}).get("value", "") or ""
        except Exception:
            return ""

    def is_cf(title: str) -> bool:
        return "Just a moment" in title or "Cloudflare" in title

    async def solve_and_inject_cf() -> bool:
        """Solve CF headlessly via FlareSolverr and inject its cookies + UA into
        this real Vivaldi/Chromium tab. Returns True if injection ran.

        CRITICAL: Cloudflare validates cf_clearance against the EXACT
        User-Agent that requested it. Vivaldi's real UA (e.g. Chrome/146)
        differs from FlareSolverr's bundled headless Chrome (e.g. Chrome/148),
        and that mismatch alone makes CF ignore the injected cookie. So we also
        force this tab's outgoing UA to match FlareSolverr's before reloading.
        """
        if not use_flaresolverr:
            return False
        print("🔥 Solving Cloudflare via FlareSolverr and injecting cookies...")
        try:
            solution = await solve_cloudflare(page_url, flaresolverr_url)
            cf_cookies = solution.get("cookies", [])
            fs_user_agent = solution.get("user_agent", "")
            if fs_user_agent:
                await client.send_command("Network.setUserAgentOverride", {"userAgent": fs_user_agent})
                print(f"✓ Overrode User-Agent to match FlareSolverr: {fs_user_agent[:60]}...")
            for cookie in cf_cookies:
                try:
                    await client.send_command("Network.setCookie", {
                        "name": cookie["name"],
                        "value": cookie["value"],
                        "domain": cookie.get("domain", page_host),
                        "path": cookie.get("path", "/"),
                    })
                except Exception as e:
                    print(f"  ⚠️  Could not set cookie {cookie.get('name')}: {e}")
            print(f"✓ Injected {len(cf_cookies)} FlareSolverr cookies + UA into Vivaldi/Chromium")
            return True
        except Exception as e:
            print(f"⚠️  FlareSolverr solve failed ({e})")
            return False

    try:
        # Enable Network domain to capture M3U8
        await client.send_command("Network.enable")

        # If the tab STARTS on a CF challenge, solve it before we even reload.
        tab_title = best_tab.get("title", "")
        if is_cf(tab_title):
            await solve_and_inject_cf()

        # Navigate if not on the exact page
        current_url = best_tab.get("url", "")
        if page_url not in current_url:
            print(f"🌐 Navigating to {page_url}...")
            await client.send_command("Page.navigate", {"url": page_url})
            await asyncio.sleep(8)  # Wait for page + CF
        else:
            # Reload page to capture a FRESH M3U8 (tokens expire fast).
            # IMPORTANT: do NOT pass ignoreCache=True — a hard reload re-runs
            # Cloudflare's bot-check heuristics and can re-trigger a fresh
            # "Just a moment..." challenge even on a tab that already passed
            # CF once. A normal (cached) reload still re-executes the page's
            # JS, which is what re-requests a fresh signed M3U8 URL.
            print(f"🔄 Reloading page to capture M3U8...")
            await client.send_command("Page.reload", {"ignoreCache": False})
            await asyncio.sleep(5)  # Wait for page to load

        # Safety net: if navigate/reload (re-)triggered a CF challenge, solve it
        # with FlareSolverr the moment we detect it — the reload above commonly
        # re-arms CF even on a tab that had already passed. We solve once, then
        # reload again so the freshly-injected cf_clearance is actually used,
        # and only fall back to passively waiting if solving didn't help.
        solved_this_pass = False
        start = asyncio.get_event_loop().time()
        while asyncio.get_event_loop().time() - start < 60:
            title = await get_title()
            if not is_cf(title):
                break
            elapsed = int(asyncio.get_event_loop().time() - start)
            if use_flaresolverr and not solved_this_pass:
                print(f"  🛡️  CF challenge re-triggered after reload — solving via FlareSolverr...")
                if await solve_and_inject_cf():
                    solved_this_pass = True
                    # Reload so the injected cf_clearance cookie is sent on the
                    # next request (a cached reload keeps the new cookies + UA).
                    await client.send_command("Page.reload", {"ignoreCache": False})
                    await asyncio.sleep(5)
                    continue
            print(f"  ⏳ Cloudflare challenge active, waiting... ({elapsed}s)")
            await asyncio.sleep(2)
        
        # Wait a bit for player to initialize
        await asyncio.sleep(2)
        
        # Auto-click play button if requested
        if auto_click:
            print("🎬 Auto-clicking play button...")
            js_code = """
            (function() {
                const selectors = [
                    "button[aria-label*='Play']",
                    "button[class*='play']",
                    ".player-button-play",
                    "button:contains('Play')",
                    "button:contains('Reproducir')",
                    "button:contains('Ver')",
                    "[role='button'][aria-label*='play']",
                ];
                for (const selector of selectors) {
                    try {
                        const el = document.querySelector(selector);
                        if (el) { el.click(); return true; }
                    } catch (e) {}
                }
                return false;
            })()
            """
            try:
                await client.send_command("Runtime.evaluate", {"expression": js_code})
            except:
                pass
            await asyncio.sleep(3)
        
        # Wait for M3U8 to be requested (observe Network events)
        # Capture ALL M3U8s and pick the one with segments (master vs media playlist)
        print("📥 Waiting for M3U8 requests...")
        m3u8_candidates = []
        
        start = asyncio.get_event_loop().time()
        while asyncio.get_event_loop().time() - start < 30:
            events = client.drain_events()
            for ev in events:
                if ev.get("method") == "Network.responseReceived":
                    params = ev["params"]
                    resp_url = params.get("response", {}).get("url", "")
                    if ".m3u8" in resp_url:
                        request_id = params.get("requestId")
                        
                        # Try to get body
                        try:
                            resp = await client.send_command(
                                "Network.getResponseBody",
                                {"requestId": request_id},
                                timeout=5
                            )
                            body_b64 = resp.get("body", "")
                            if body_b64:
                                body = base64.b64decode(body_b64).decode("utf-8")
                                # Check if it has segments (not just variants)
                                has_segments = any(
                                    line.strip() and not line.startswith("#") and not ".m3u8" in line
                                    for line in body.split("\n")
                                )
                                m3u8_candidates.append({
                                    "url": resp_url,
                                    "body": body,
                                    "has_segments": has_segments,
                                })
                                print(f"  Found M3U8: {resp_url[:80]} (segments: {has_segments})")
                        except:
                            pass
            
            # Stop if we have at least one M3U8 with segments
            if any(c["has_segments"] for c in m3u8_candidates):
                break
            await asyncio.sleep(0.1)
        
        # Pick the M3U8 with segments (media playlist, not master)
        m3u8_url = None
        m3u8_body = None
        for candidate in m3u8_candidates:
            if candidate["has_segments"]:
                m3u8_url = candidate["url"]
                m3u8_body = candidate["body"]
                break
        
        # Fallback: use the last M3U8 if none have segments
        if not m3u8_body and m3u8_candidates:
            m3u8_url = m3u8_candidates[-1]["url"]
            m3u8_body = m3u8_candidates[-1]["body"]
        
        if not m3u8_body:
            raise RuntimeError("Could not capture M3U8 from Network events")
        
        print(f"✓ Got M3U8 body ({len(m3u8_body)} bytes)")
        
        # Parse segments
        segments = parse_m3u8_segments(m3u8_body, m3u8_url)
        print(f"✓ M3U8 has {len(segments)} segments")
        
        if not segments:
            raise RuntimeError("No segments found in M3U8")
        
        # Capture segments in real time via CDP Network domain (see
        # capture_segments_live docstring for why fetch()-based approaches
        # don't work on this CDN).
        seg_duration = estimate_segment_duration(m3u8_body)
        await capture_segments_live(client, segments, output, segment_duration=seg_duration)
    
    finally:
        await client.disconnect()
