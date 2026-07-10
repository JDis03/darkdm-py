"""
Subtitle (WebVTT) fetcher for vimeos.net-based embed players.

The sites we currently support (lamovie.org → vimeos.net embeds) don't list
subtitles in the master.m3u8. Instead, JW Player 8 loads them as a separate
WebVTT file referenced from the embed page's eval-packed JS config.

This module:
  1. Extracts the video ID from the master.m3u8 URL (regex on the path).
  2. GETs the embed page (https://vimeos.net/embed-{ID}.html).
  3. Decodes the eval-packed JW Player setup config (Dean Edwards' packer).
  4. Finds the `tracks: [{file: "...vtt", kind: "captions", ...}]` array.
  5. Picks the track matching the requested language (default = "default":true,
     or by language code like "spa"/"en"/"es").
  6. Downloads the .vtt file to the work_dir/subs/ folder.

Decoding the packed JS uses `node` (already a hard dependency — capture.js
runs under node). We invoke node as a one-shot subprocess that prints the
matches to stdout as JSON.

Fallback: if node isn't available OR the decode fails, returns None and
prints a warning — the rest of the pipeline continues without subs.
"""

import asyncio
import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Optional

import aiohttp


# Inline node script that decodes the eval-packed JW Player config.
# Mirrors what `node` would do in a browser: unpack, regex-find the
# `tracks:` array, print each entry as a JSON object on its own line.
#
# Notes for future maintainers:
# - argv[1] is the HTML (we pass: node -e SCRIPT [(--)] HTML). We use the
#   last positional arg to be robust across node versions where `--` may
#   or may not appear in argv.
# - The unpacker function is Dean Edwards' packer. The regex matches the
#   full packed form (PAYLOAD, BASE, COUNT, KEYS). The PACKED string is
#   itself a single-quoted JS string with escapes — we don't try to parse
#   it manually (fragile); we let node's regex do the matching.
_UNPACK_NODE_SCRIPT = r"""
const html = process.argv[process.argv.length - 1];

// Locate the eval-packed block. The unpacker function body itself is
// `{while(c--)if(k[c])p=p.replace(...)}` — no nested `{` or `}`, so the
// `[^}]*?` cleanly matches just the unpacker. After that comes the
// 'PAYLOAD',BASE,COUNT,'KEYS' arg list.
const m = html.match(
    /eval\(function\(p,a,c,k,e,d\)\{[^}]*?\}\('(.+?)',\s*(\d+),\s*(\d+),\s*'(.+?)'\.split\('\|'\)\)\)/s
);
if (!m) { process.stderr.write('no_packed_match\n'); process.exit(2); }
const [, payload, base, count, keysStr] = m;

const decoded = (function(p, a, c, k) {
    while(c--) if(k[c]) p = p.replace(new RegExp('\\b'+c.toString(a)+'\\b','g'), k[c]);
    return p;
})(payload, parseInt(base), parseInt(count), keysStr.split('|'));

const tracks = decoded.match(/tracks\s*:\s*\[(.*?)\}\s*\]/);
if (!tracks) { process.stderr.write('no_tracks_array\n'); process.exit(3); }

// Each entry looks like:
//   {file:"URL",label:"LANG",kind:"captions","default":true}
// or {file:"URL",label:"LANG",kind:"captions"}
const inner = tracks[1] + '}';
const objRe = /\{file\s*:\s*"([^"]+)"\s*,\s*label\s*:\s*"([^"]*)"\s*,\s*kind\s*:\s*"([^"]+)"(?:\s*,\s*"default"\s*:\s*(true|false))?\s*\}/g;
let mm;
while ((mm = objRe.exec(inner)) !== null) {
    console.log(JSON.stringify({
        file: mm[1],
        label: mm[2],
        kind: mm[3],
        default: mm[4] === 'true',
    }));
}
"""


def _video_id_from_master(master_url: str) -> Optional[str]:
    """Extract the vimeos.net video ID from a master.m3u8 URL.

    Pattern observed: .../hls2/<shard>/<shard>/<shard>/<VIDEO_ID>_,n,h,.urlset/master.m3u8
    Examples:
      .../hls2/03/00008/e43jvpg58m71_,n,h,.urlset/master.m3u8?t=...  →  e43jvpg58m71
      .../hls2/03/00008/e43jvpg58m71_n/index-v1-a1.m3u8              →  e43jvpg58m71
    """
    # The ID is the 11-char base36 token between the last / and the next ,/_/.
    # Master: e43jvpg58m71_,n,h,.urlset/master.m3u8  → ID is everything before the first ","
    # Variant: .../e43jvpg58m71_n/index-v1-a1.m3u8 → ID is everything before "_n" or "_h"
    m = re.search(r"/([a-z0-9]{8,16})(?:_,|\_[nh]\b)", master_url)
    return m.group(1) if m else None


def _parse_tracks_json(stdout: str) -> list[dict]:
    """Parse the JSON-lines output from the node unpacker."""
    tracks = []
    for line in stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            tracks.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return tracks


def _pick_subtitle_track(tracks: list[dict], lang: Optional[str] = None) -> Optional[dict]:
    """Pick the best subtitle track for the requested language.

    Selection priority:
      1. Exact match by language code in track.label or track.file (e.g. "spa", "es")
      2. If lang is None: track marked default:true
      3. First caption-kind track that isn't the /srt/empty.srt stub
    """
    # Filter out the "Upload captions" empty stub — it's not a real subs track
    real = [t for t in tracks if t["kind"] == "captions" and not t["file"].endswith("/empty.srt")]
    if not real:
        return None

    if lang:
        lang_low = lang.lower()
        # 1. Match by language code in label or filename
        for t in real:
            label_low = t["label"].lower()
            file_low = t["file"].lower()
            # Common 2-3 letter codes: "spa", "es", "en", "eng"
            aliases = {
                "es": ["spa", "spanish", "es", "español", "espanol"],
                "en": ["en", "eng", "english"],
                "spa": ["spa", "spanish", "es", "español", "espanol"],
            }
            wanted = aliases.get(lang_low, [lang_low])
            if any(a in label_low for a in wanted) or any(a in file_low for a in wanted):
                return t
        # No match — fall through to default selection

    # 2. Default track
    for t in real:
        if t.get("default"):
            return t

    # 3. First real track
    return real[0]


async def fetch_subtitles(
    master_url: str,
    referer: str,
    work_dir: Path,
    lang: Optional[str] = None,
) -> Optional[Path]:
    """Discover and download the subtitle file for a vimeos.net-hosted movie.

    Args:
        master_url: The full master.m3u8 URL (used to derive the video ID).
        referer: The page Referer header (some endpoints require it).
        work_dir: The .darkdm-<slug>/ directory where subs/ will be created.
        lang: Preferred subtitle language code (e.g. "spa", "es", "en").
              If None, picks the track marked default:true (or first available).

    Returns:
        Path to the downloaded .vtt file (work_dir/subs/subs.vtt), or None if:
          - The video ID can't be extracted from master_url
          - The embed page can't be reached
          - The eval-packed JS doesn't contain a tracks: array
          - node is not installed
          - No suitable subtitle track was found
    """
    video_id = _video_id_from_master(master_url)
    if not video_id:
        return None

    embed_url = f"https://vimeos.net/embed-{video_id}.html"
    embed_headers = {"Referer": referer} if referer else {}

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(embed_url, headers=embed_headers, timeout=aiohttp.ClientTimeout(total=20)) as resp:
                if resp.status != 200:
                    print(f"  ⚠️  Subtitles: embed page returned {resp.status}")
                    return None
                embed_html = await resp.text()
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        print(f"  ⚠️  Subtitles: could not fetch embed page ({type(e).__name__})")
        return None

    # Decode via node subprocess
    if not shutil.which("node"):
        print("  ⚠️  Subtitles: node not found on PATH — skipping (install nodejs)")
        return None

    try:
        proc = subprocess.run(
            # node v20+ requires `--` before positional args, otherwise they get
            # consumed as part of the -e command. This works on node v14..v26+.
            ["node", "-e", _UNPACK_NODE_SCRIPT, "--", embed_html],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        print("  ⚠️  Subtitles: node unpacker timed out")
        return None
    except Exception as e:
        print(f"  ⚠️  Subtitles: node unpacker failed ({type(e).__name__})")
        return None

    if proc.returncode != 0:
        # Decoder didn't find a tracks: array → this video has no subs, not an error
        if "no_tracks_array" in proc.stderr or "no_packed_match" in proc.stderr:
            return None
        print(f"  ⚠️  Subtitles: node unpacker error: {proc.stderr.strip()[:200]}")
        return None

    tracks = _parse_tracks_json(proc.stdout)
    if not tracks:
        return None

    track = _pick_subtitle_track(tracks, lang)
    if not track:
        return None

    sub_url = track["file"]
    if not sub_url.startswith("http"):
        # Relative URL — resolve against embed host
        sub_url = f"https://vimeos.net{sub_url}"

    # Download the .vtt
    subs_dir = work_dir / "subs"
    subs_dir.mkdir(parents=True, exist_ok=True)

    # Use a safe filename based on language
    safe_lang = (lang or "default").replace("/", "_").replace(" ", "_")
    out_path = subs_dir / f"subs_{safe_lang}.vtt"

    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(sub_url, headers=embed_headers, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status != 200:
                    print(f"  ⚠️  Subtitles: .vtt returned {resp.status}")
                    return None
                content = await resp.read()
        out_path.write_bytes(content)
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        print(f"  ⚠️  Subtitles: download failed ({type(e).__name__})")
        return None

    label = track.get("label", "")
    print(f"  📝 Subtitles: \"{label}\" → {out_path.name} ({len(content)//1024} KB)")
    return out_path