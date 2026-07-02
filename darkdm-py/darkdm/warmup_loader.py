#!/usr/bin/env python3
"""
Warmup loader for darkdm-py.

Reads M3U8 manifests saved by `darkdm warmup --connect` and downloads segments.
Used for Cloudflare-protected sites where headless browsers are blocked.
"""

import asyncio
import json
import subprocess
import tempfile
from pathlib import Path
from typing import Optional

import aiohttp
import aiofiles
from tqdm import tqdm


async def warmup_fetch(
    page_url: str,
    output: Path,
    warmup_dir: Optional[Path] = None,
) -> None:
    """Load manifests from darkdm warmup directory and download segments."""
    
    if warmup_dir is None:
        warmup_dir = Path.home() / ".config/darkdm/warmup"
    
    if not warmup_dir.exists():
        raise RuntimeError(
            f"Warmup directory not found: {warmup_dir}\n"
            "  Run 'darkdm warmup --connect <url>' first to solve Cloudflare"
        )
    
    # Find matching warmup entry
    print(f"🔍 Searching warmup directory for {page_url}...")
    warmup_data = None
    for f in sorted(warmup_dir.glob("*.json"), reverse=True):
        try:
            data = json.loads(f.read_text())
            if data.get("source_url") == page_url:
                warmup_data = data
                print(f"✓ Found warmup entry: {f.name}")
                break
        except:
            pass
    
    if not warmup_data:
        raise RuntimeError(
            f"No warmup entry found for {page_url}\n"
            "  Run 'darkdm warmup --connect <url>' first"
        )
    
    manifests = warmup_data.get("manifests", [])
    if not manifests:
        raise RuntimeError("Warmup entry has no manifests")
    
    # Pick the best manifest (highest bandwidth)
    best_manifest = max(manifests, key=lambda m: m.get("bandwidth", 0))
    m3u8_url = best_manifest["url"]
    m3u8_body = best_manifest.get("body", "")
    
    if not m3u8_body:
        # Fetch manifest if body not saved
        print(f"📥 Fetching manifest from {m3u8_url[:80]}...")
        async with aiohttp.ClientSession() as session:
            async with session.get(m3u8_url) as resp:
                m3u8_body = await resp.text()
    
    # Parse segments
    base_url = m3u8_url.rsplit("/", 1)[0] + "/"
    segments = []
    for line in m3u8_body.split("\n"):
        line = line.strip()
        if line and not line.startswith("#"):
            if line.startswith("http"):
                segments.append(line)
            else:
                segments.append(base_url + line)
    
    print(f"✓ Found {len(segments)} segments in manifest")
    
    # Download segments
    temp_dir = Path(tempfile.mkdtemp(prefix="darkdm_"))
    print(f"📥 Downloading {len(segments)} segments...")
    
    async def download_segment(session, i, url):
        seg_path = temp_dir / f"seg_{i:05d}.ts"
        async with session.get(url) as resp:
            if resp.status == 200:
                async with aiofiles.open(seg_path, "wb") as f:
                    await f.write(await resp.read())
                return seg_path
        return None
    
    async with aiohttp.ClientSession() as session:
        tasks = [download_segment(session, i, url) for i, url in enumerate(segments)]
        segment_files = []
        for coro in tqdm(asyncio.as_completed(tasks), total=len(tasks), desc="Downloading"):
            result = await coro
            if result:
                segment_files.append(result)
    
    segment_files.sort()
    print(f"✓ Downloaded {len(segment_files)}/{len(segments)} segments")
    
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
