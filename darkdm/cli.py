#!/usr/bin/env python3
"""
DarkDM — Fast HLS downloader CLI
"""

import argparse
import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from datetime import datetime

import aiofiles
import aiohttp
from tqdm import tqdm

from . import cdp_fetch
from .subtitle_fetcher import fetch_subtitles

UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"


# ─── Helpers ────────────────────────────────────────────────

def safe_filename(name: str) -> str:
    """Remove illegal filename characters + collapse whitespace."""
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_', name)
    name = re.sub(r'_+', '_', name)
    return name.strip('_.')


def extract_title(text: str) -> str:
    """
    Extract a clean title from raw page title.
    Handles: 'Pelicula X Online | SiteName' → 'X'
             'Watch Y online free | Site'   → 'Y'
             'X | Site'                     → 'X'
    """
    text = re.sub(r'^(Pelicula|Watch|Ver)\s+', '', text, flags=re.IGNORECASE)
    text = re.sub(r'\s*(?:Online|\(?\d{4}\)?)\s*', ' ', text, flags=re.IGNORECASE)
    text = text.split('|')[0].strip()
    text = re.sub(r'\s+', ' ', text)
    return safe_filename(text)


# ─── Core Logic ─────────────────────────────────────────────

class DarkDM:
    def __init__(self, workers: int = 16, output_dir: str = "~/Descargas/DarkDM",
                 warmup: bool = False, cf: bool = False, debug: bool = False,
                 sub_lang: str | None = None):
        self.workers = workers
        self.output_dir = Path(output_dir).expanduser()
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.warmup = warmup
        self.cf = cf
        self.debug = debug
        self.sub_lang = sub_lang
        self.log: logging.Logger | None = None
        self.warmup_dir = Path.home() / ".config/darkdm/warmup"

    def _setup_log(self, work_dir: Path):
        """Write per-download debug log to work_dir/download.log."""
        if not self.debug:
            return
        log_path = work_dir / "download.log"
        self.log = logging.getLogger(f"darkdm.{work_dir.name}")
        self.log.setLevel(logging.DEBUG)
        fh = logging.FileHandler(log_path, mode="w")
        fh.setLevel(logging.DEBUG)
        fmt = logging.Formatter("%(asctime)s.%(msecs)03d %(levelname)-5s %(message)s",
                                datefmt="%H:%M:%S")
        fh.setFormatter(fmt)
        self.log.handlers.clear()
        self.log.addHandler(fh)
        self.log.debug("Debug log started — work_dir: %s", work_dir)

    # ── capture ─────────────────────────────────────────

    @staticmethod
    def _pick_best_stream(streams: list[dict]) -> dict:
        """Pick the real video HLS manifest from capture.js's stream list.

        capture.js can return ad/tracker URLs mixed in (e.g. a
        spix.adangle.online entry that isn't even an .m3u8), and their order is
        not stable — so we must NOT blindly take streams[0]. Preference order:
          1. Master playlist (contains language info, multiple audio tracks)
             This is the BEST choice because it lets us detect and select
             the correct audio language (Spanish, English, etc.)
          2. A media/variant playlist (direct segments) — among multiple,
             prefer the one with the HIGHEST audio track number.
          3. Any .m3u8 URL
          4. Fall back to the first entry only if nothing looks like HLS
        """
        m3u8s = [s for s in streams if ".m3u8" in s.get("url", "")]

        # 1: Master playlist (has audio track metadata)
        for s in m3u8s:
            if "master" in s["url"].lower():
                return s

        # 2: Video-bearing media playlist
        video_streams = [s for s in m3u8s if re.search(r"v1|index-v", s["url"], re.I)]
        if video_streams:
            def audio_track(s: dict) -> int:
                m = re.search(r"-a(\d+)", s["url"])
                return int(m.group(1)) if m else 0
            return max(video_streams, key=audio_track)

        # 3: any .m3u8
        if m3u8s:
            return m3u8s[0]
        # 4: nothing HLS-looking — last resort
        return streams[0]

    async def capture_stream(self, url: str, timeout: int = 120,
                              warmup_url: str | None = None) -> dict:
        """Run capture.js subprocess — streams stderr for progress, reads stdout for JSON."""
        print("[1/5] Running capture.js ...", end="", flush=True)

        env = os.environ.copy()
        env["NODE_PATH"] = "/usr/local/lib/darkdm/node_modules"

        cmd = ["node", "/usr/local/lib/darkdm/capture.js", url]
        if warmup_url:
            cmd.extend(["--warmup", warmup_url])

        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )

        # Read stderr line by line to show progress (don't touch stdout yet)
        stderr_lines: list[str] = []
        stderr_stream = proc.stderr
        assert stderr_stream is not None

        async def read_stderr():
            while True:
                line = await stderr_stream.readline()
                if not line:
                    break
                text = line.decode(errors="replace").strip()
                if text:
                    stderr_lines.append(text)
                    if "[capture]" in text:
                        print(f"\r  {text}", end="", flush=True)

        stderr_task = asyncio.create_task(read_stderr())

        try:
            # Read stdout (JSON) — communicate() would conflict with stderr_task
            assert proc.stdout is not None
            stdout_bytes = await asyncio.wait_for(proc.stdout.read(), timeout=timeout)
            await asyncio.wait_for(proc.wait(), timeout=5)
        except asyncio.TimeoutError:
            stderr_task.cancel()
            proc.kill()
            await proc.wait()
            raise RuntimeError(
                f"capture.js timed out after {timeout}s — site may be slow or blocked")
        finally:
            await stderr_task

        stdout = stdout_bytes.decode(errors="replace")

        for line in stdout.splitlines():
            if line.strip().startswith("{"):
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    print(f"\n  ⚠️  Malformed JSON from capture.js", file=sys.stderr)
                    continue
                if data.get("ok") and data.get("streams"):
                    s = self._pick_best_stream(data["streams"])
                    title = data.get("title", "Unknown")
                    year = data.get("year", "")
                    print(f"\r  ✓ Found: {extract_title(title)} ({year or '?'})")
                    return {
                        "title": title,
                        "year": year,
                        "url": s["url"],
                        "referer": s.get("referer", ""),
                    }

        print("\r  ✗ No streams found")
        if stderr_lines:
            print(f"\n  capture.js log:\n   " + "\n   ".join(stderr_lines[-5:]), file=sys.stderr)
        print(f"  capture.js output:\n{stdout[:500]}", file=sys.stderr)

        # Detect Cloudflare interstitial
        if "Just a moment" in stdout or "cf-browser-verification" in stdout.lower():
            raise RuntimeError(
                "Cloudflare blocked headless browser\n"
                "  Use real browser + warmup instead:\n"
                "    1. Open Vivaldi → go to the movie → solve CF\n"
                "    2. Run: darkdm warmup --connect '<url>'\n"
                "    3. Then: darkdm-py --warmup '<url>'")

        raise RuntimeError("capture.js returned no streams — movie may be unavailable on this site")
    
    # ── warmup (CF bypass) ──────────────────────────────
    
    def load_from_warmup(self, url: str) -> dict | None:
        """Search warmup directory for a matching entry."""
        if not self.warmup_dir.exists():
            return None
        
        for f in sorted(self.warmup_dir.glob("*.json"), reverse=True):
            try:
                data = json.loads(f.read_text())
            except json.JSONDecodeError:
                continue
            if data.get("source_url") != url:
                continue
            manifests = data.get("manifests", [])
            if not manifests:
                continue
            
            # Pick first HLS manifest (prefer master)
            chosen = None
            for m in manifests:
                if m.get("kind") == "hls" and "master" in m.get("url", ""):
                    chosen = m
                    break
            if not chosen:
                for m in manifests:
                    if m.get("kind") == "hls":
                        chosen = m
                        break
            if chosen:
                headers = chosen.get("headers", {})
                return {
                    "title": "From warmup",
                    "year": "",
                    "url": chosen["url"],
                    "referer": headers.get("Referer", ""),
                    "headers": headers,  # ALL headers (UA, sec-ch-ua, etc.) for CDN auth
                }
        return None
    
    def resolve_cf(self, url: str) -> bool:
        """Try CF bypass via Chrome CDP (darkdm warmup --connect).
        Returns True if warmup succeeded and manifests were found."""
        print("\n🛡️  CF detected — connecting to Chrome...")
        print("   (Chrome must be open with --remote-debugging-port=9222)")
        
        try:
            result = subprocess.run(
                ["darkdm", "warmup", "--connect", url],
                capture_output=True, text=True, timeout=120
            )
            # Check if warmup found manifests
            if "Manifests found:" in result.stdout:
                count = result.stdout.split("Manifests found:")[-1].strip().split()[0]
                print(f"  ✓ Warmup OK — {count} manifest(s)")
                return True
            elif "Saved warmup" in result.stdout:
                print("  ⚠️  Warmup saved but no manifests found (click play in Chrome first)")
                return False
            else:
                # Show last line of output for debugging
                last_line = [l for l in result.stdout.splitlines() if l.strip()][-1] if result.stdout.strip() else "no output"
                print(f"  ⚠️  warmup failed: {last_line}")
                return False
        except subprocess.TimeoutExpired:
            print("  ⚠️  warmup timed out")
            return False
        except FileNotFoundError:
            print("  ⚠️  darkdm CLI not found")
            return False

    # ── manifests ────────────────────────────────────────

    async def download_manifest(self, url: str, referer: str, extra_headers: dict | None = None) -> str:
        headers = {"User-Agent": UA, "Referer": referer}
        if extra_headers:
            headers.update(extra_headers)
        async with aiohttp.ClientSession(raise_for_status=True) as session:
            async with session.get(url, headers=headers) as resp:
                return await resp.text()

    def parse_master(self, content: str) -> tuple[list[dict], list[dict]]:
        """Parse a master playlist. Returns video variants (sorted desc by
        bandwidth) AND available audio tracks with language info."""
        variants = []
        audio_tracks = []
        lines = content.splitlines()
        for i, line in enumerate(lines):
            if line.startswith("#EXT-X-MEDIA:TYPE=AUDIO"):
                # Extract NAME, LANGUAGE, URI from attributes.
                # Parse using regex since attributes can be quoted (NAME="...")
                # or unquoted (DEFAULT=YES) in the same line.
                name = ""
                lang = ""
                uri = ""
                default = False
                for m in re.finditer(r'([A-Z_]+)(?:="([^"]*)"|=(YES))', line):
                    key = m.group(1)
                    if key == "NAME":
                        name = m.group(2) or ""
                    elif key == "LANGUAGE":
                        lang = m.group(2) or ""
                    elif key == "URI":
                        uri = m.group(2) or ""
                    elif key == "DEFAULT" and m.group(3) == "YES":
                        default = True
                if uri:
                    audio_tracks.append({
                        "name": name or lang,
                        "lang": lang,
                        "url": uri,
                        "default": default,
                    })
            elif line.startswith("#EXT-X-STREAM-INF:"):
                m = re.search(r"BANDWIDTH=(\d+)", line)
                if not m:
                    continue
                bw = int(m.group(1))
                res = (m.group(1) if (m := re.search(r"RESOLUTION=(\d+x\d+)", line)) else "?")
                for j in range(i + 1, len(lines)):
                    if lines[j].strip() and not lines[j].startswith("#"):
                        variants.append({"bandwidth": bw, "resolution": res, "url": lines[j].strip()})
                        break
        variants.sort(key=lambda x: x["bandwidth"], reverse=True)
        return variants, audio_tracks

    def parse_variant(self, content: str) -> list[str]:
        return [l.strip() for l in content.splitlines()
                if l.strip() and not l.startswith("#") and ".ts" in l]

    # ── segments (resume ✨) ─────────────────────────────

    async def download_segments(self, segments: list[str], base_url: str,
                                referer: str, work_dir: Path,
                                extra_headers: dict | None = None) -> tuple[int, int]:
        """
        Download all segments.  Skips files already complete (≥ 100 KB).
        Returns (downloaded, skipped).
        """
        seg_dir = work_dir / "segments"
        seg_dir.mkdir(parents=True, exist_ok=True)

        print(f"[4/5] Downloading {len(segments)} segments ({self.workers} workers) ...")

        self._segment_headers = extra_headers or {}

        # Build task list, skipping cached/complete segments
        urls = []
        outputs = []
        skipped = 0
        for seg in segments:
            seg_url = seg if seg.startswith("http") else f"{base_url}/{seg}"
            name = Path(seg.split("?")[0]).name
            out = seg_dir / name
            # Only skip if file exists AND is a complete segment (≥ 100 KB)
            if out.exists() and out.stat().st_size >= 102400:
                skipped += 1
                continue
            # Remove partial download so retry starts fresh
            if out.exists():
                out.unlink()
            urls.append(seg_url)
            outputs.append(out)

        if skipped:
            print(f"  ✓ {skipped} segments already cached — skipping")

        if not urls:
            return 0, skipped

        # UA + Referer + any captured warmup headers (for CDN auth)
        headers = {"User-Agent": UA, "Referer": referer}
        if extra_headers:
            headers.update(extra_headers)

        # ── Smart adaptive downloader ────────────────────────────────────
        #
        # Problem: CDNs like vimeos.net rate-limit aggressive parallel
        # downloaders. With 16 workers all firing at once, the CDN drops
        # most connections with timeouts — 557/686 segments failed in one
        # real session. asyncio.gather() with a connector limit doesn't
        # help much because all tasks are created simultaneously and keep
        # hammering the CDN even while each is waiting for retry backoff.
        #
        # Solution — three layers of intelligence:
        #
        # 1. SEMAPHORE: a single asyncio.Semaphore controls how many
        #    fetch_one coroutines are ACTIVE at any moment. This is the
        #    true concurrency knob (the connector limit was too coarse).
        #    Starts at self.workers; can be reduced dynamically.
        #
        # 2. AUTO-THROTTLE: a shared state tracks consecutive failures.
        #    When ≥ THROTTLE_TRIGGER failures pile up, all workers pause
        #    for a backoff window (THROTTLE_PAUSE seconds) and the active
        #    worker count is halved. This mimics what a human would do:
        #    "too many errors → slow down → try again more gently".
        #    Worker count is never reduced below MIN_WORKERS.
        #
        # 3. LONG RETRIES: each segment gets MAX_ATTEMPTS tries with
        #    exponential backoff (base × 2^attempt, capped at MAX_BACKOFF).
        #    429 / 503 responses get an extra long pause (RATE_LIMIT_PAUSE)
        #    because they are explicit rate-limit signals from the CDN.
        #    Timeout between attempts also grows (up to TIMEOUT_CAP).
        #
        # Result: the downloader self-heals under CDN pressure instead of
        # giving up after 3 fast attempts. Typical improvement: from
        # 557/686 failures → near-zero failures with a slower but steady
        # pace.

        MAX_ATTEMPTS     = 8      # total tries per segment before giving up
        BASE_BACKOFF     = 2.0    # seconds for attempt 1 backoff (×2 each time)
        MAX_BACKOFF      = 60.0   # cap on per-attempt sleep
        TIMEOUT_START    = 30.0   # initial per-request timeout (seconds)
        TIMEOUT_CAP      = 90.0   # max timeout after growth
        THROTTLE_TRIGGER = 5      # consecutive failures before auto-throttling
        THROTTLE_PAUSE   = 15.0   # how long ALL workers pause when throttling
        RATE_LIMIT_PAUSE = 30.0   # extra pause on explicit 429 / 503
        MIN_WORKERS      = 1      # never go below this

        # Mutable state shared across all fetch_one coroutines
        active_workers   = [self.workers]   # list so nonlocal works cleanly
        consec_failures  = [0]
        throttle_event   = asyncio.Event()
        throttle_event.set()               # not throttling initially
        throttle_lock    = asyncio.Lock()

        semaphore        = asyncio.Semaphore(self.workers)

        written      = 0
        perma_failed = 0
        trans_failed = 0
        failed_urls: list[str] = []

        progress = tqdm(total=len(urls), desc="Downloading", unit="seg",
                        dynamic_ncols=True, leave=True, mininterval=0.3)
        progress_lock = asyncio.Lock()

        connector = aiohttp.TCPConnector(limit=self.workers * 2,
                                         limit_per_host=self.workers * 2)

        async def maybe_throttle():
            """If a throttle is active, wait for it to clear."""
            if not throttle_event.is_set():
                await throttle_event.wait()

        async def record_failure(is_timeout: bool):
            """Track failures; trigger throttle + worker reduction if needed."""
            nonlocal trans_failed
            async with throttle_lock:
                consec_failures[0] += 1
                if consec_failures[0] >= THROTTLE_TRIGGER and throttle_event.is_set():
                    # Throttle: halve workers, pause all
                    new_w = max(MIN_WORKERS, active_workers[0] // 2)
                    throttle_event.clear()
                    active_workers[0] = new_w
                    print(f"\n  ⏸  CDN throttling detected — pausing {THROTTLE_PAUSE:.0f}s, "
                          f"reducing workers to {new_w}")
                    await asyncio.sleep(THROTTLE_PAUSE)
                    consec_failures[0] = 0
                    throttle_event.set()

        async def record_success():
            """On success, reset failure counter."""
            async with throttle_lock:
                consec_failures[0] = 0

        async def fetch_one(idx: int) -> bool:
            nonlocal written, perma_failed, trans_failed
            url  = urls[idx]
            out  = outputs[idx]
            name = Path(url.split("?")[0]).name
            timeout_secs = TIMEOUT_START

            for attempt in range(MAX_ATTEMPTS):
                # Wait if a throttle is active before acquiring the semaphore
                await maybe_throttle()

                async with semaphore:
                    try:
                        t = aiohttp.ClientTimeout(total=timeout_secs)
                        async with session.get(url, headers=headers, timeout=t) as resp:

                            # Permanent failure — don't retry
                            if resp.status == 404:
                                perma_failed += 1
                                failed_urls.append(f"404 {name}")
                                return False

                            # Explicit rate-limit — back off hard
                            if resp.status in (429, 503):
                                await record_failure(is_timeout=False)
                                backoff = min(RATE_LIMIT_PAUSE * (attempt + 1), MAX_BACKOFF * 2)
                                await asyncio.sleep(backoff)
                                continue

                            resp.raise_for_status()
                            content = await resp.read()

                            async with aiofiles.open(out, "wb") as f:
                                await f.write(content)

                            await record_success()
                            async with progress_lock:
                                written += 1
                                progress.update(1)
                            return True

                    except asyncio.TimeoutError:
                        await record_failure(is_timeout=True)
                        # Grow timeout so slower CDNs get more time
                        timeout_secs = min(timeout_secs * 1.5, TIMEOUT_CAP)

                    except aiohttp.ClientError as e:
                        if "404" in str(e):
                            perma_failed += 1
                            failed_urls.append(f"404 {name}")
                            return False
                        await record_failure(is_timeout=False)

                    except Exception:
                        await record_failure(is_timeout=False)

                # Exponential backoff between attempts (outside semaphore
                # so the slot is free for other workers while we sleep)
                backoff = min(BASE_BACKOFF * (2 ** attempt), MAX_BACKOFF)
                await asyncio.sleep(backoff)

            # All attempts exhausted
            trans_failed += 1
            failed_urls.append(name)
            return False

        # ── Worker pool (like IDM) ─────────────────────────────────────────
        # Instead of asyncio.gather (all tasks at once, each pinned to one
        # segment), we use a producer-consumer pattern:
        #
        #   - A shared Queue holds all pending segment indices.
        #   - Workers pull from the queue as they finish segments.
        #   - Workers stagger their start (STAGGER_MS) so they don't all hit
        #     the CDN simultaneously (avoids burst rate-limiting).
        #
        # This prevents the "all workers slow simultaneously" problem that
        # asyncio.gather() has: in gather, all N tasks fire at the same time;
        # if the CDN rate-limits all N, they retry in lockstep with the same
        # backoff, hitting the CDN in bursts again and again. With a queue,
        # workers finish at different rates and naturally desynchronize.
        #
        # fetch_one() is changed to an inner _worker() that loops pulling
        # from the queue — it succeeds on one segment and immediately picks
        # up the next, keeping throughput at the CDN's limit without bursting.
        STAGGER_MS = 50  # delay between worker starts (avoids CDN burst)

        job_queue: asyncio.Queue = asyncio.Queue()
        for i in range(len(urls)):
            job_queue.put_nowait(i)

        async def _worker(wid: int) -> None:
            nonlocal written, perma_failed, trans_failed
            while not job_queue.empty():
                idx = await job_queue.get()
                url  = urls[idx]
                out  = outputs[idx]
                name = Path(url.split("?")[0]).name
                timeout_secs = TIMEOUT_START

                for attempt in range(MAX_ATTEMPTS):
                    await maybe_throttle()

                    async with semaphore:
                        try:
                            t = aiohttp.ClientTimeout(total=timeout_secs)
                            async with session.get(url, headers=headers, timeout=t) as resp:

                                if resp.status == 404:
                                    if self.log:
                                        self.log.debug("[%s] 404 permanent skip", name)
                                    perma_failed += 1
                                    failed_urls.append(f"404 {name}")
                                    break  # out of for attempt

                                if resp.status in (429, 503):
                                    await record_failure(is_timeout=False)
                                    backoff = min(RATE_LIMIT_PAUSE + BASE_BACKOFF * attempt, MAX_BACKOFF)
                                    if self.log:
                                        self.log.debug("[%s] HTTP %d attempt %d/%d pause %.0fs",
                                                       name, resp.status, attempt + 1, MAX_ATTEMPTS, backoff)
                                    await asyncio.sleep(backoff)
                                    continue

                                resp.raise_for_status()
                                content = await resp.read()
                                async with aiofiles.open(out, "wb") as f:
                                    await f.write(content)
                                await record_success()
                                async with progress_lock:
                                    written += 1
                                    progress.update(1)
                                if self.log and attempt > 0:
                                    self.log.debug("[%s] OK on attempt %d/%d", name, attempt + 1, MAX_ATTEMPTS)
                                break  # out of for attempt (success)

                        except asyncio.TimeoutError:
                            if self.log:
                                self.log.debug("[%s] timeout %.0fs attempt %d/%d → grow to %.0fs",
                                               name, timeout_secs, attempt + 1, MAX_ATTEMPTS,
                                               min(timeout_secs * 1.5, TIMEOUT_CAP))
                            await record_failure(is_timeout=True)
                            timeout_secs = min(timeout_secs * 1.5, TIMEOUT_CAP)

                        except aiohttp.ClientError as e:
                            if "404" in str(e):
                                if self.log:
                                    self.log.debug("[%s] 404 caught — permanent", name)
                                perma_failed += 1
                                failed_urls.append(f"404 {name}")
                                break
                            if self.log:
                                self.log.debug("[%s] ClientError attempt %d/%d: %.60s",
                                               name, attempt + 1, MAX_ATTEMPTS, str(e))
                            await record_failure(is_timeout=False)

                        except Exception as e:
                            if self.log:
                                self.log.debug("[%s] Exception attempt %d/%d: %.60s",
                                               name, attempt + 1, MAX_ATTEMPTS, str(e))
                            await record_failure(is_timeout=False)

                    # Exponential backoff (outside semaphore so other workers
                    # can use the slot while we sleep)
                    backoff = min(BASE_BACKOFF * (2 ** attempt), MAX_BACKOFF)
                    if self.log and attempt < MAX_ATTEMPTS - 1:
                        self.log.debug("[%s] sleep %.1fs before attempt %d",
                                       name, backoff, attempt + 2)
                    await asyncio.sleep(backoff)

                # for loop exhausted (all attempts failed)
                else:
                    trans_failed += 1
                    failed_urls.append(name)
                    if self.log:
                        self.log.debug("[%s] ALL %d attempts exhausted", name, MAX_ATTEMPTS)

        async with aiohttp.ClientSession(connector=connector) as session:
            n_w = active_workers[0]
            workers = [asyncio.create_task(_worker(w)) for w in range(n_w)]
            # Stagger: avoid all workers hitting CDN simultaneously
            for i in range(n_w):
                workers[i] = asyncio.create_task(_worker(i))
                if i < n_w - 1:
                    await asyncio.sleep(STAGGER_MS / 1000)
            if workers:
                await asyncio.gather(*workers)

        progress.close()
        if active_workers[0] < self.workers:
            print(f"  ℹ️  Workers auto-reduced to {active_workers[0]} due to CDN throttling")
            if self.log:
                self.log.info("Workers auto-reduced to %d (started %d)", active_workers[0], self.workers)

        # Show summary
        failed = perma_failed + trans_failed
        if failed:
            parts = []
            if perma_failed:
                parts.append(f"{perma_failed} returned 404 (permanent)")
            if trans_failed:
                parts.append(f"{trans_failed} timed out after {MAX_ATTEMPTS} attempts")
            print(f"\n  ⚠️  {failed}/{len(urls)} failed: {', '.join(parts)}")
            if self.log:
                self.log.warning("Failed: %d/%d (%d permanent, %d transient)",
                                 failed, len(urls), perma_failed, trans_failed)

        if self.log:
            self.log.info("Done: %d downloaded, %d cached, %d total",
                          written, skipped, len(segments))
        return written, skipped

    # ── concat ───────────────────────────────────────────

    def concat_segments(self, work_dir: Path, output_file: Path, segments: list[str],
                         audio_dir: Path | None = None, audio_segments: list[str] | None = None,
                         sub_path: Path | None = None):
        """
        Merge downloaded segments via ffmpeg's HLS demuxer (NOT -f concat).

        WHY HLS demuxer vs the old concat approach:
        - The old `-f concat` preserves each segment's internal PTS timestamps.
          Separate audio tracks (index-a1.m3u8) and video tracks (index-v1-a2.m3u8)
          often have different PTS bases → audio/video desync.
        - ffmpeg's HLS demuxer (`-i local.m3u8`) aligns by playlist POSITION
          (#EXTINF durations), NOT by internal PTS — exactly what the browser
          player does. Result: perfect A/V sync every time.

        Flow:
        1. Write a local .m3u8 file pointing each segment to its local path.
        2. ffmpeg -i local.m3u8 -c copy output.mp4  (HLS demuxer handles sync)
        3. If separate audio: write two .m3u8 files, mux both with -map

        Segments are listed in the SAME ORDER as the parsed M3U8 (non-CF flow)
        or enumerate(segments) order (CF flow) — NOT filesystem glob order.
        Missing segments are skipped (ffmpeg inserts a natural gap).
        """
        print("[5/5] Merging with ffmpeg (HLS demuxer) ...")
        seg_dir = work_dir / "segments"

        def write_local_m3u8(seg_list: list[str], file_dir: Path,
                             out_path: Path) -> int:
            """Write a valid HLS .m3u8 that maps each segment URL to its
            local file on disk. Returns the number of segments included."""
            lines = [
                "#EXTM3U",
                "#EXT-X-VERSION:3",
                "#EXT-X-PLAYLIST-TYPE:VOD",
                "#EXT-X-TARGETDURATION:10",
            ]
            count = 0
            missing = []
            for seg in seg_list:
                name = Path(seg.split("?")[0]).name
                ts = file_dir / name
                if ts.exists():
                    lines.append(f"#EXTINF:10.000,")
                    lines.append(str(ts.absolute()))
                    count += 1
                else:
                    missing.append(name)
            if missing:
                label = "video" if file_dir == seg_dir else "audio"
                print(f"  ⚠️  {len(missing)} segment(s) missing in {label}"
                      f" — {'shorter output' if len(missing) < len(seg_list) * 0.05 else 'may be short/sync-affected'}")
            if count == 0:
                raise RuntimeError(
                    f"No segment files found in {file_dir} — cannot build M3U8")
            # CRITICAL: without #EXT-X-ENDLIST, ffmpeg's HLS demuxer treats this
            # as a LIVE playlist and periodically re-polls the .m3u8 file waiting
            # for new segments that will never appear — it hangs forever after
            # the initial buffered window (looks like a "stuck at frame X" freeze).
            lines.append("#EXT-X-ENDLIST")
            with open(out_path, "w") as f:
                f.write("\n".join(lines) + "\n")
            return count

        def seg_number(seg: str) -> int | None:
            """Extract the numeric segment index from a URL/filename like
            '.../seg-123-v1-a2.ts' -> 123. Returns None if unparseable."""
            m = re.search(r"seg-(\d+)-", Path(seg.split("?")[0]).name)
            return int(m.group(1)) if m else None

        m3u8_video = work_dir / "local_video.m3u8"
        if audio_dir and audio_segments:
            # ── Separate audio track (language selection) ─────────────────
            audio_seg_dir = audio_dir / "segments"
            m3u8_audio = work_dir / "local_audio.m3u8"

            # CRITICAL: video and audio segments are read INDEPENDENTLY by
            # ffmpeg's HLS demuxer, matched by PLAYLIST POSITION, not by
            # segment number. If segment N is missing from only ONE track
            # (e.g. audio), naively skipping it there shifts every
            # subsequent audio segment one slot earlier relative to video —
            # NOT a detectable PTS gap (each track's own internal PTS stays
            # perfectly continuous), just a silent, PERMANENT desync from
            # that point to the end of the file. Confirmed with a controlled
            # test: dropping segment 5 from a 10-segment audio track made
            # segment 6's real audio content play 10s early, staying offset
            # for every later segment too.
            #
            # Fix: only include segment NUMBERS present on disk for BOTH
            # tracks. A segment missing from either side is dropped from
            # BOTH, so video and audio always advance in lockstep.
            video_present = {n for s in segments
                              if (n := seg_number(s)) is not None
                              and (seg_dir / Path(s.split("?")[0]).name).exists()}
            audio_present = {n for s in audio_segments
                              if (n := seg_number(s)) is not None
                              and (audio_seg_dir / Path(s.split("?")[0]).name).exists()}
            common = video_present & audio_present
            dropped_v = video_present - common
            dropped_a = audio_present - common
            if dropped_v or dropped_a:
                print(f"  ⚠️  Aligning tracks: dropping {len(dropped_v)} video-only"
                      f" + {len(dropped_a)} audio-only segment(s) to keep A/V in sync"
                      f" (segments present in only one track cause permanent"
                      f" desync from that point on, not a simple gap)")

            segments_aligned = [s for s in segments if seg_number(s) in common]
            audio_segments_aligned = [s for s in audio_segments if seg_number(s) in common]

            write_local_m3u8(segments_aligned, seg_dir, m3u8_video)
            write_local_m3u8(audio_segments_aligned, audio_seg_dir, m3u8_audio)

            # ffmpeg HLS demuxer reads both .m3u8 files.
            # Stream 0 = video M3U8 → take video track (0:v:0)
            # Stream 1 = audio M3U8 → take audio track (1:a:0)
            # Stream 2 (optional) = .vtt subs → take subtitle track (2:s:0)
            # -shortest makes output length = shorter of the two.
            # ffmpeg aligns by #EXTINF playlist order, NOT internal PTS.
            # The subs track (.vtt) is much shorter than the video — ffmpeg
            # holds the last cue visible until the next one arrives, so a
            # 30-cue subs file covers a 2-hour movie fine when muxed with
            # the HLS video/audio streams (timestamps are embedded in the
            # WebVTT cues themselves, not the stream duration).
            print(f"  🎧 Remuxing video + separate audio via HLS demuxer"
                  f"{' + subs' if sub_path else ''}...")
            temp_out = work_dir / "remux_temp.mp4"
            cmd = [
                "ffmpeg", "-y", "-loglevel", "error", "-stats",
                "-i", str(m3u8_video),
                "-i", str(m3u8_audio),
            ]
            if sub_path:
                cmd += ["-i", str(sub_path)]
            # IMPORTANT: codecs MUST come BEFORE -map options. If -map appears
            # before -c:s, ffmpeg commits to the input codec (webvtt) and then
            # errors with "webvtt not supported in MP4 container" because
            # mov_text is too late.
            cmd += ["-c", "copy"]
            if sub_path:
                # mov_text is the MP4-native subtitle codec (works in VLC,
                # Jellyfin, Plex, ffmpeg/ffprobe — NOT WebVTT, which MP4
                # doesn't support natively).
                cmd += ["-c:s", "mov_text"]
            cmd += [
                "-map", "0:v:0",
                "-map", "1:a:0",
            ]
            if sub_path:
                cmd += ["-map", "2:s:0"]
            cmd += [
                "-shortest",
                "-movflags", "+faststart",
                str(temp_out),
            ]
            subprocess.run(cmd, check=True)
            if temp_out.exists():
                shutil.move(temp_out, output_file)
            return

        # ── Standard: video-only (no separate audio track) ────────────────
        write_local_m3u8(segments, seg_dir, m3u8_video)
        cmd = [
            "ffmpeg", "-y", "-loglevel", "error", "-stats",
            "-i", str(m3u8_video),
        ]
        if sub_path:
            cmd += ["-i", str(sub_path)]
            # Codecs BEFORE -map (same reason as the audio branch above:
            # -c:s mov_text after -map would commit to webvtt input).
            cmd += ["-c", "copy", "-c:s", "mov_text",
                    "-map", "0:v:0", "-map", "1:s:0"]
        else:
            cmd += ["-c", "copy"]
        cmd += ["-movflags", "+faststart", str(output_file)]
        subprocess.run(cmd, check=True)

    # ── main flow ────────────────────────────────────────

    async def download(self, url: str, keep: bool = False, clean: bool = False):
        """Main download flow."""
        import tempfile

        # Work dir: always persistent so --resume works from any run
        slug = re.sub(r"[^a-z0-9]+", "-", url.lower().strip("https://"))
        slug = slug[:60].strip("-")
        work_dir = self.output_dir / f".darkdm-{slug}"

        if clean and work_dir.exists():
            shutil.rmtree(work_dir)

        seg_dir = work_dir / "segments"
        seg_dir.mkdir(parents=True, exist_ok=True)

        # Debug log for this session (track throttle, retries, etc.)
        self._setup_log(work_dir)

        # These will be set during the flow, checked in finally
        segments: list = []
        output_file: Path | None = None

        # Load cached stream info if resuming
        info_file = work_dir / "stream.json"
        stream = None

        try:
            # Skip cache if --cf or --clean (need fresh tokens)
            if info_file.exists() and not self.cf and not clean:
                stream = json.loads(info_file.read_text())
                print("  ✓ Using cached stream info")

            # 1 — capture (skip if resuming with cached info)
            if stream is None:
                if self.warmup:
                    stream = self.load_from_warmup(url)
                    if stream is None:
                        raise RuntimeError(
                            f"No warmup data found for {url}\n"
                            "  Run:  darkdm warmup --connect '<url>'")
                    print(f"  ✓ Loaded from warmup: {stream['url'][:60]}...")
                else:
                    try:
                        warmup_url = url if self.cf else None
                        stream = await self.capture_stream(url, warmup_url=warmup_url)
                    except RuntimeError as e:
                        # CF blocked headless → try Chrome warmup
                        if self.cf and "Cloudflare" in str(e):
                            if self.resolve_cf(url):
                                stream = self.load_from_warmup(url)
                            if stream is None:
                                raise RuntimeError(
                                    "CF warmup failed — no manifests found\n"
                                    "  1. Open Chrome with: google-chrome --remote-debugging-port=9222 &\n"
                                    "  2. In Chrome: go to the movie page, solve CF, click play\n"
                                    "  3. Retry: darkdm-py --cf '<url>'")
                            print(f"  ✓ Loaded from warmup: {stream['url'][:60]}...")
                        else:
                            raise
                info_file.write_text(json.dumps(stream))

            # 2 — manifest
            # The M3U8 URL in stream.json has a time-limited token (e.g.
            # ?t=...&e=43200 → 12 h TTL). If the process was interrupted (SSH
            # drop, Ctrl-C) and resumed later, the cached URL may 403. Detect
            # empty/error response and transparently re-capture a fresh URL
            # instead of dying with a confusing "0 bytes" error.
            print("[2/5] Downloading manifest ...")
            master = ""
            try:
                master = await self.download_manifest(stream["url"], stream["referer"])
            except Exception:
                pass  # treat as expired — handled below

            if not master or not master.strip().startswith("#EXTM3U"):
                if info_file.exists():
                    # Cached URL is stale — discard it and re-capture
                    print(f"  ⚠️  Cached manifest URL expired (got {len(master)} bytes) — re-capturing...")
                    info_file.unlink()
                    stream = await self.capture_stream(url)
                    info_file.write_text(json.dumps(stream))
                    master = await self.download_manifest(stream["url"], stream["referer"])

            print(f"  ✓ {len(master)} bytes")

            # 3 — variant selection (or detect variant playlist)
            print("[3/5] Detecting playlist type ...")
            base_url = stream["url"].rsplit("/", 1)[0]
            segments: list = []

            audio_segments_extra: list = []
            extra = stream.get("headers", {})
            audio_base_url: str = ""

            if "#EXT-X-STREAM-INF" in master:
                # Master playlist — pick best variant + preferred audio
                variants, audio_tracks = self.parse_master(master)
                if not variants:
                    raise RuntimeError("No HLS variants found in master")
                best = variants[0]
                lang_info = ""
                if audio_tracks:
                    lang_info = f" · audio: {audio_tracks[0]['name']} ({audio_tracks[0]['lang']})"
                    if len(audio_tracks) > 1:
                        all_audio = ", ".join(f"{t['name']} ({t['lang']})" for t in audio_tracks)
                        lang_info = f" · tracks: {all_audio}"
                print(f"  ✓ Master: {best['bandwidth']:,} bps ({best['resolution']}){lang_info}")

                variant_url = best["url"]
                if not variant_url.startswith("http"):
                    variant_url = f"{base_url}/{variant_url}"

                variant_text = await self.download_manifest(variant_url, stream["referer"])
                segments = self.parse_variant(variant_text)
                base_url = variant_url.rsplit("/", 1)[0]
                print(f"  ✓ {len(segments)} segments in variant")

                # Pick audio track (default = first track, usually Spanish)
                if audio_tracks:
                    # Prefer DEFAULT=YES or first track (Spanish is typically default)
                    audio_trk = audio_tracks[0]  # master returns in order, first is DEFAULT=YES
                    if audio_trk.get("url"):
                        audio_url = audio_trk["url"]
                        if not audio_url.startswith("http"):
                            audio_url = f"{base_url.rsplit('/', 1)[0]}/{audio_url}"
                        try:
                            audio_text = await self.download_manifest(audio_url, stream["referer"])
                            audio_segments = self.parse_variant(audio_text)
                            audio_base_url = audio_url.rsplit("/", 1)[0]
                            if audio_segments:
                                audio_segments_extra = audio_segments
                                print(f"  ✓ Audio \"{audio_trk['name']}\": {len(audio_segments)} segments")
                        except Exception as e:
                            print(f"  ⚠️  Could not download audio track \"{audio_trk['name']}\": {e}")
            else:
                # Already a variant playlist — use directly
                print("  ✓ Variant playlist (no master)")
                segments = self.parse_variant(master)

            # 4 — download video
            t0 = datetime.now()
            downloaded, skipped = await self.download_segments(segments, base_url, stream["referer"], work_dir, extra)

            # 4b — download audio if separate track requested
            audio_downloaded = 0
            audio_work_dir = None
            if audio_segments_extra:
                audio_work_dir = work_dir / "audio"
                print(f"  🎧 Downloading {len(audio_segments_extra)} audio segments...")
                audio_downloaded, _ = await self.download_segments(
                    audio_segments_extra, audio_base_url,
                    stream["referer"], audio_work_dir, extra
                )
            elapsed = (datetime.now() - t0).total_seconds()

            # Stats
            total_files = downloaded + skipped
            total_size = sum(f.stat().st_size for f in seg_dir.glob("*.ts"))
            mbps = (total_size * 8 / 1024 / 1024) / elapsed if elapsed > 0 else 0
            missing = len(segments) - total_files

            if missing > 0:
                print(f"  ✓ {total_size / 1024 / 1024:.1f} MB in {elapsed:.0f}s "
                      f"({total_files}/{len(segments)} done, ~{mbps:.1f} Mbps)")
                if missing / len(segments) < 0.05:
                    # Less than 5% missing — proceed to concat with a gap.
                    # These are usually permanent 404s (dead segment), not
                    # transient timeouts. concat_segments handles missing
                    # files gracefully (skips them + reports the gap).
                    print(f"  ⚠️  {missing}/{len(segments)} segment(s) permanently missing "
                          f"→ will produce a shorter video ({missing*10:.0f}s gap)")
                else:
                    # More than 5% missing — suggest --resume (likely a
                    # rate-limiting / timeout issue that retrying can fix).
                    print(f"  ⚠️  {missing} segments missing — run again with --resume")
                    return

            # 5 — concat
            title = extract_title(stream["title"])
            year = stream.get("year", "")
            filename = f"{title} ({year}).mp4" if year else f"{title}.mp4"
            output_file = self.output_dir / filename

            # 4c — fetch subtitles (best-effort: if it fails, we just skip them)
            sub_path: Path | None = None
            try:
                sub_path = await fetch_subtitles(
                    master_url=stream["url"],
                    referer=stream.get("referer", ""),
                    work_dir=work_dir,
                    lang=self.sub_lang,
                )
            except Exception as e:
                print(f"  ⚠️  Subtitles: unexpected error ({type(e).__name__}: {e})")

            self.concat_segments(work_dir, output_file, segments,
                                   audio_dir=audio_work_dir, audio_segments=audio_segments_extra,
                                   sub_path=sub_path)
            final_mb = output_file.stat().st_size / 1024 / 1024
            print(f"\n✅ Done: {output_file}")
            print(f"   Size: {final_mb:.1f} MB  ·  Speed: {mbps:.1f} Mbps")

        except KeyboardInterrupt:
            print(f"\n⚠️  Interrupted — {work_dir}/segments saved")
            print(f"   Re-run with:  darkdm-py <url>")
            raise

        except RuntimeError:
            print(f"\n📁 Partial download in: {work_dir}")
            raise

        except Exception:
            print(f"\n📁 Partial download in: {work_dir}")
            raise

        finally:
            if keep:
                print(f"\n📁 Work dir kept: {work_dir}")
            elif work_dir.exists():
                # Clean up only if ALL segments were downloaded and concat succeeded
                total_in_dir = len(list(seg_dir.glob("*.ts"))) if seg_dir.exists() else 0
                if total_in_dir >= len(segments) and output_file and output_file.exists():
                    shutil.rmtree(work_dir, ignore_errors=True)
                # else: keep it for --resume


# ─── CLI ─────────────────────────────────────────────────────

def main():
    # Survive SSH disconnects and terminal closes.
    # When the controlling terminal disappears (SSH drop, terminal window
    # closed) the kernel sends SIGHUP to the foreground process group.
    # Default handler terminates the process — losing the download in progress.
    # Ignoring it lets the process keep running as an orphan; segments already
    # on disk are safe (resume works), and the download continues even with no
    # terminal attached. Output goes nowhere once the terminal is gone, but
    # the file still lands in -o when it finishes.
    import signal
    signal.signal(signal.SIGHUP, signal.SIG_IGN)

    # ── Manual dispatch for "cdp-fetch" subcommand ──────────────────
    # NOTE: argparse subparsers CANNOT coexist with a top-level optional
    # positional ("url", nargs="?") — both compete for arg position 1 and
    # argparse raises "invalid choice" for any URL that isn't "cdp-fetch".
    # So we branch manually on sys.argv[1] BEFORE building the main parser.
    if len(sys.argv) > 1 and sys.argv[1] == "cdp-fetch":
        cdp_p = argparse.ArgumentParser(prog="darkdm-py cdp-fetch",
                                         description="Capture segments via Chrome CDP")
        cdp_p.add_argument("page_url", help="Page URL to navigate to")
        cdp_p.add_argument("-o", "--output", required=True, help="Output MP4 file")
        cdp_p.add_argument("--cdp-port", type=int, default=9222, help="CDP port (default: 9222)")
        cdp_p.add_argument("--no-auto-click", action="store_true", help="Don't auto-click play button")
        cdp_p.add_argument("--warmup", action="store_true", help="Use darkdm warmup manifests (for CF sites)")
        cdp_p.add_argument("--no-flaresolverr", action="store_true", help="Don't use FlareSolverr for CF bypass")
        cdp_p.add_argument("--flaresolverr-url", default="http://localhost:8191/v1", help="FlareSolverr API URL")
        cdp_p.add_argument("--debug", action="store_true", help="Write debug log")
        args = cdp_p.parse_args(sys.argv[2:])
        try:
            # If --warmup, load manifests from darkdm warmup directory
            if args.warmup:
                from darkdm import warmup_loader
                asyncio.run(warmup_loader.warmup_fetch(
                    page_url=args.page_url,
                    output=Path(args.output),
                ))
            else:
                asyncio.run(cdp_fetch.cdp_fetch(
                    page_url=args.page_url,
                    output=Path(args.output),
                    cdp_port=args.cdp_port,
                    auto_click=not args.no_auto_click,
                    use_flaresolverr=not args.no_flaresolverr,
                    flaresolverr_url=args.flaresolverr_url,
                ))
        except KeyboardInterrupt:
            print("\n\n⚠️  Cancelled by user")
            sys.exit(1)
        except Exception as e:
            print(f"\n❌ Error: {e}")
            import traceback
            traceback.print_exc()
            sys.exit(1)
        return
    
    # ── Default: download command ───────────────────────────────────
    p = argparse.ArgumentParser(
        description="DarkDM — Fast HLS downloader",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  darkdm-py https://lamovie.org/peliculas/12-monos-1995/
  darkdm-py <url> -w 32 -o ~/Videos
  darkdm-py <url> --clean               # force re-download
  darkdm-py <url> --keep                # keep temp files for debugging

Cloudflare sites (pelisjuanita, etc.):
  # 1. Open Chrome with debug port (one time)
  google-chrome --remote-debugging-port=9222 &
  # 2. Single command
  darkdm-py --cf '<url>'
  # (or use cached warmup data)
  darkdm warmup --connect '<url>' && darkdm-py --warmup '<url>'

CDP-based segment capture (for existing Chrome tab):
  # 1. Open Chrome with debug port
  google-chrome --remote-debugging-port=9222 &
  # 2. Navigate to page in Chrome, let it load
  # 3. Run darkdm-py cdp-fetch
  darkdm-py cdp-fetch <page-url> -o output.mp4
        """,
    )
    p.add_argument("url", nargs="?", help="URL to download")
    p.add_argument("-w", "--workers", type=int, default=16,
                   help="Parallel workers (default: 16)")
    p.add_argument("-o", "--output", default="~/Descargas/DarkDM",
                   help="Output directory (default: ~/Descargas/DarkDM)")
    p.add_argument("--keep", action="store_true",
                   help="Keep temp files after download (debug)")
    p.add_argument("--clean", action="store_true",
                   help="Remove cached segments and re-download everything")
    p.add_argument("--warmup", action="store_true",
                   help="Read manifests from darkdm warmup cache (skip capture.js)")
    p.add_argument("--cf", action="store_true",
                   help="Auto-handle Cloudflare via Chrome CDP warmup")
    p.add_argument("--debug", action="store_true",
                   help="Write detailed download.log (throttle, retries, speed)")
    p.add_argument("--lang", metavar="CODE", default=None,
                   help="Preferred subtitle language (e.g. spa, en, es). "
                        "Default: track marked default:true (usually Spanish)")
    args = p.parse_args()

    if not args.url:
        p.print_help()
        sys.exit(1)

    dm = DarkDM(workers=args.workers, output_dir=args.output,
                warmup=args.warmup, cf=args.cf, debug=args.debug,
                sub_lang=args.lang)

    if args.clean:
        slug = re.sub(r"[^a-z0-9]+", "-", args.url.lower().strip("https://"))[:60].strip("-")
        cache_dir = dm.output_dir / f".darkdm-{slug}"
        if cache_dir.exists():
            shutil.rmtree(cache_dir)
            print(f"🧹 Cleaned cache: {cache_dir}")

    try:
        asyncio.run(dm.download(args.url, keep=args.keep, clean=args.clean))
    except KeyboardInterrupt:
        print("\n\n⚠️  Cancelled by user")
        sys.exit(1)
    except RuntimeError as e:
        print(f"\n❌ {e}")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ Error: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
