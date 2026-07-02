#!/usr/bin/env python3
"""Simple CDP test - just capture M3U8 from existing Chrome tab."""

import asyncio
import json
import websockets

async def main():
    # Get tabs
    import aiohttp
    async with aiohttp.ClientSession() as session:
        async with session.get("http://127.0.0.1:9222/json") as resp:
            tabs = await resp.json()
    
    # Find pelisjuanita tab
    tab = None
    for t in tabs:
        if t.get("type") == "page" and "pelisjuanita" in t.get("url", "").lower():
            tab = t
            break
    
    if not tab:
        print("No pelisjuanita tab found")
        return
    
    print(f"Using tab: {tab['title']}")
    
    # Connect to WebSocket
    ws_url = tab["webSocketDebuggerUrl"]
    async with websockets.connect(ws_url) as ws:
        # Enable Network FIRST
        await ws.send(json.dumps({"id": 1, "method": "Network.enable"}))
        await ws.recv()  # response
        
        # Reload page to capture M3U8 from scratch
        print("Reloading page...")
        await ws.send(json.dumps({"id": 2, "method": "Page.reload", "params": {"ignoreCache": True}}))
        await ws.recv()
        
        await asyncio.sleep(5)  # Wait for page to load
        
        # Click play button to trigger M3U8 load
        print("Clicking play button...")
        js = """
        (function() {
            const selectors = ['button[aria-label*="Play"]', 'button[class*="play"]', '.player-button-play'];
            for (const sel of selectors) {
                const el = document.querySelector(sel);
                if (el) { el.click(); return true; }
            }
            return false;
        })()
        """
        await ws.send(json.dumps({"id": 3, "method": "Runtime.evaluate", "params": {"expression": js}}))
        await ws.recv()
        
        print("Listening for M3U8...")
        
        # Listen for 30s
        start = asyncio.get_event_loop().time()
        while asyncio.get_event_loop().time() - start < 30:
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=1)
                data = json.loads(msg)
                
                if data.get("method") == "Network.responseReceived":
                    url = data["params"]["response"]["url"]
                    if ".m3u8" in url:
                        print(f"Found M3U8: {url}")
                        request_id = data["params"]["requestId"]
                        
                        # Get M3U8 body
                        await ws.send(json.dumps({
                            "id": 100,
                            "method": "Network.getResponseBody",
                            "params": {"requestId": request_id}
                        }))
                        
                        # Wait for response
                        while True:
                            resp_msg = await ws.recv()
                            resp_data = json.loads(resp_msg)
                            if resp_data.get("id") == 100:
                                import base64
                                body_b64 = resp_data.get("result", {}).get("body", "")
                                base64_encoded = resp_data.get("result", {}).get("base64Encoded", False)
                                
                                if body_b64:
                                    if base64_encoded:
                                        body = base64.b64decode(body_b64).decode('utf-8')
                                    else:
                                        body = body_b64
                                    
                                    # Count segments
                                    segments = [l.strip() for l in body.split('\n') if l.strip() and not l.startswith('#')]
                                    print(f"\nM3U8 captured: {len(body)} bytes, {len(segments)} segments")
                                    print(f"First segment: {segments[0] if segments else 'none'}")
                                break
            except asyncio.TimeoutError:
                pass

if __name__ == "__main__":
    asyncio.run(main())
