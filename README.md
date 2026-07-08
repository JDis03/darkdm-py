# darkdm-py

> Fast HLS downloader for Linux — multi-threaded, with optional Chrome CDP capture for Cloudflare-protected sites.

[![Python 3.9+](https://img.shields.io/badge/python-3.9+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green.svg)](LICENSE)
[![Made with Python](https://img.shields.io/badge/made%20with-%F0%9F%90%8D%20python-1f425f.svg)](https://www.python.org/)

A focused Python CLI for downloading HLS streams (`.m3u8`) from video sites. Async workers for parallel segment download, automatic best-quality selection, multi-audio language support, and clean MP4 remux with proper seek (faststart) and A/V alignment.

## Features

- **Multi-threaded downloads** — 16 async workers by default, configurable
- **Auto-quality selection** — parses `master.m3u8` and picks the highest-bandwidth variant that has video
- **Audio language selection** — when multiple audio tracks are present, downloads the preferred one (highest bandwidth by default) and muxes it into the final MP4
- **A/V alignment** — segments present in both video and audio are aligned by segment number (not playlist position) so a missing segment in one track never permanently drifts the other
- **Faststart output** — `moov` atom at the front of the file, so HTTP streamers (Jellyfin, Plex) can seek without re-downloading
- **Expired manifest retry** — when the server invalidates a token mid-download, it re-fetches the manifest and continues without losing progress
- **Cloudflare bypass** — `--cf` flag opens the URL in your real browser (Chrome via CDP) to warm up cookies, then uses those cookies for the rest of the flow
- **Resumable cache** — every download is cached under `.darkdm-<slug>/` next to the output, so re-running after a crash picks up where it left off
- **Detailed logging** — `--debug` writes `download.log` next to the cache with throttle events, retries, and per-segment timings

## Installation

```bash
git clone https://github.com/JDis03/darkdm-py.git
cd darkdm-py
pipx install .
```

Or just `pip install --user .` if you don't use pipx. After install, `darkdm-py` is on your PATH.

**Prerequisites:**
- Python 3.9+
- `ffmpeg` on `$PATH`
- (Optional, for `--cf`) Google Chrome or Chromium on `$PATH`

## Usage

### Basic

```bash
darkdm-py 'https://example.com/some-movie-page'
```

By default output goes to `~/Descargas/DarkDM/`. Re-running with the same URL resumes from cache.

### Common options

```bash
# 8 workers (gentler on the source)
darkdm-py <url> -w 8

# Custom output dir
darkdm-py <url> -o ~/Videos

# Cloudflare-protected sites: warm up a real browser first
darkdm-py <url> --cf

# Re-download everything from scratch (ignore cache)
darkdm-py <url> --clean

# Verbose per-segment log (download.log next to the cache)
darkdm-py <url> --debug

darkdm-py --help   # full list
```

## Architecture

```
darkdm-py <url>
   │
   ├─[non-CF]─► capture.js (Chrome via CDP) → page M3U8
   │              ↓
   └─[--cf]───► Chrome CDP warmup → cookies → capture.js → page M3U8
                  ↓
            Download master.m3u8
                  ↓
            Parse variants → pick best video + preferred audio
                  ↓
            Async download segments (N workers, throttled, retried)
                  ↓
            Align segments by number across video and audio
                  ↓
            Build local M3U8 with #EXT-X-ENDLIST
                  ↓
            ffmpeg -f hls demux + mux → MP4 with faststart
                  ↓
            ~/Descargas/DarkDM/<title>.mp4
```

## Cache and resume

Every download creates a sibling directory `.darkdm-<slug>/` next to the output. It contains:
- `master.m3u8`, `media.m3u8`, `audio.m3u8` (the manifests fetched)
- `segments/*.ts` and `audio/segments/*.ts` (the segment files)
- `*.log` if `--debug`

Re-running `darkdm-py <same-url>` skips segments already on disk. Use `--clean` to wipe the cache and force a full re-download.

## Documentation

- **[STATUS.md](STATUS.md)** — implementation status and architectural decisions
- **[AV_SYNC_FIX.md](AV_SYNC_FIX.md)** — deep dive on the two A/V sync bugs found and fixed (missing `#EXT-X-ENDLIST` and per-track missing-segment desync)

## License

MIT — see [LICENSE](LICENSE).