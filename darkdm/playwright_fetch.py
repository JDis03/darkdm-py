#!/usr/bin/env python3
"""
Playwright-based M3U8 fetcher for darkdm-py.

Launches Chromium with stealth, navigates to page, auto-clicks play, captures M3U8 + segments.
Cloudflare is bypassed automatically by Playwright's stealth mode.
"""

import asyncio
import base64
import json
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

from playwright.async_api import async_playwright, Page
from tqdm import tqdm


async def playwright_fetch(
    page_url: str,
    output: Path,
    headless: bool = False,
    timeout: int = 60,
) -> None:
    """Fetch M3U8 + segments using Playwright."""
    
    print(f"🚀 Launching Chromium with Playwright...")
    
    m3u8_url = None
    m3u8_body = None
    segments = []
    segment_bodies = {}
    
    async with async_playwright() as p:
        # Launch browser with stealth
        browser = await p.chromium.launch(
            headless=headless,
            args=[
                "--disable-blink-features=AutomationControlled",
                "--no-first-run",
                "--no-default-browser-check",
            ]
        )
        
        context = await browser.new_context(
            viewport={"width": 1920, "height": 1080},
            user_agent="Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        )
        
        page = await context.new_page()
        
        # Capture M3U8 and segments via Network events
        async def handle_response(response):
            nonlocal m3u8_url, m3u8_body
            
            url = response.url
            
            # Capture M3U8
            if ".m3u8" in url:
                try:
                    body = await response.text()
                    # Check if it has segments (not just variants)
                    has_segments = any(
                        line.strip() and not line.startswith("#") and not ".m3u8" in line
                        for line in body.split("\n")
                    )
                    if has_segments:
                        m3u8_url = url
                        m3u8_body = body
                        print(f"✓ Captured M3U8: {url[:80]}")
                except:
                    pass
            
            # Capture segments
            elif any(ext in url for ext in [".ts", ".m4s"]):
                try:
                    body_bytes = await response.body()
                    segment_bodies[url] = body_bytes
                    print(f"  Segment {len(segment_bodies)}: {url[:60]}")
                except:
                    pass
        
        page.on("response", handle_response)
        
        # Navigate to page
        print(f"🌐 Navigating to {page_url}...")
        await page.goto(page_url, wait_until="domcontentloaded", timeout=timeout * 1000)
        
        # Wait for page to be interactive
        await page.wait_for_load_state("networkidle", timeout=30000)
        
        # Auto-click play button
        print("🎬 Auto-clicking play button...")
        play_selectors = [
            "button[aria-label*='Play']",
            "button[aria-label*='play']",
            "button[class*='play']",
            ".player-button-play",
            "button:has-text('Play')",
            "button:has-text('Reproducir')",
            "button:has-text('Ver')",
            "[role='button'][aria-label*='play']",
        ]
        
        clicked = False
        for selector in play_selectors:
            try:
                await page.click(selector, timeout=2000)
                clicked = True
                print(f"✓ Clicked: {selector}")
                break
            except:
                pass
        
        if not clicked:
            print("⚠️  Could not find play button, waiting for auto-play...")
        
        # Wait for M3U8 to be captured
        print("📥 Waiting for M3U8...")
        start = asyncio.get_event_loop().time()
        while not m3u8_body and asyncio.get_event_loop().time() - start < 30:
            await asyncio.sleep(0.5)
        
        if not m3u8_body:
            await browser.close()
            raise RuntimeError("Could not capture M3U8")
        
        # Parse segments from M3U8
        base_url = m3u8_url.rsplit("/", 1)[0] + "/"
        for line in m3u8_body.split("\n"):
            line = line.strip()
            if line and not line.startswith("#"):
                if line.startswith("http"):
                    segments.append(line)
                else:
                    segments.append(base_url + line)
        
        print(f"✓ Found {len(segments)} segments in M3U8")
        
        # Wait for segments to be captured
        print(f"📥 Waiting for segments (0/{len(segments)})...")
        start = asyncio.get_event_loop().time()
        while len(segment_bodies) < len(segments) and asyncio.get_event_loop().time() - start < 60:
            print(f"  Captured: {len(segment_bodies)}/{len(segments)}", end="\r")
            await asyncio.sleep(1)
        
        await browser.close()
        
        print(f"\n✓ Captured {len(segment_bodies)}/{len(segments)} segments")
    
    # Write segments to disk and concat with ffmpeg
    if len(segment_bodies) == 0:
        raise RuntimeError("No segments captured")
    
    temp_dir = Path(tempfile.mkdtemp(prefix="darkdm_"))
    print(f"💾 Writing segments to {temp_dir}...")
    
    segment_files = []
    for i, seg_url in enumerate(segments):
        if seg_url in segment_bodies:
            seg_path = temp_dir / f"seg_{i:05d}.ts"
            seg_path.write_bytes(segment_bodies[seg_url])
            segment_files.append(seg_path)
    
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
