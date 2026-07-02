# darkdm-py Status

## What Works
✅ **M3U8 capture via CDP**: Connects to Chrome, reloads page, captures M3U8 (641 segments detected)
✅ **Auto-navigation**: Navigates to correct page if not already there
✅ **Auto-click play**: Finds and clicks play button
✅ **CF bypass**: Works with real Chrome/Vivaldi (CF resolves automatically)
✅ **Concurrent CDP**: Reader/writer pattern allows multiple requests in-flight

## What's Broken
❌ **Segment download speed**: Too slow (~10s per segment = 1.7 hours for 641 segments)
- Tried: Individual CDP fetch() calls (30s each with Lock, 10s without)
- Tried: Single JS script with parallel fetch (not tested yet, likely still slow)

## Why It's Slow
CDP `Runtime.evaluate` has overhead. Each segment download via CDP is slower than direct HTTP.

## Existing Solutions That Work
1. **`capture.js`** (Playwright) - already works for non-CF sites
2. **`darkdm cdp-fetch`** (Rust) - already works for CF sites via Chrome

## Recommendation
**Don't reinvent the wheel.** Use existing tools:

### For sites WITHOUT Cloudflare:
```bash
# Use capture.js (Playwright)
node capture.js <url>
```

### For sites WITH Cloudflare:
```bash
# Step 1: Open Chrome/Vivaldi with CDP
vivaldi --remote-debugging-port=9222 &

# Step 2: Navigate to page manually, solve CF

# Step 3: Use darkdm Rust cdp-fetch
darkdm cdp-fetch <m3u8_url> --page-url <page_url> -o output.mp4
```

## What darkdm-py Adds
- Python implementation of CDP M3U8 capture
- Good for learning/prototyping
- Not production-ready (too slow for segment download)

## Next Steps
1. Keep darkdm-py for M3U8 capture only
2. Use existing Rust `darkdm cdp-fetch` for actual segment download
3. Or: integrate Playwright into darkdm-py (like capture.js)
