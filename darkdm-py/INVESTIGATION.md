# Investigation: darkdm-py CDP fetch performance

## Problem
- Downloading 641 segments takes **5+ hours** (30 seconds per segment)
- Root cause: `asyncio.Lock` serializes ALL CDP commands → only 1 segment downloads at a time

## Why the Lock was Added
- Multiple coroutines calling `send_command()` concurrently caused:
  ```
  cannot call recv while another coroutine is already running recv or recv_streaming
  ```
- The lock "fixed" this but killed concurrency

## How Rust darkdm Solves This
Uses a **reader/writer task pattern**:

1. **Writer task**: receives commands via channel, sends to WebSocket
2. **Reader task**: reads from WebSocket, routes responses to waiting coroutines via oneshot channels
3. **Pending map**: `HashMap<cmd_id, oneshot::Sender>` — maps command IDs to response channels

This allows **multiple requests in-flight** without WebSocket contention.

## Solution for Python
Implement the same pattern:
- Background reader task that continuously reads from WebSocket
- Pending responses dict: `{msg_id: asyncio.Future}`
- `send_command()` creates a Future, sends command, awaits Future
- Reader task resolves Futures when responses arrive

## Current Status
- ✅ M3U8 capture works (reload page + Network events)
- ✅ Navigate to correct page works
- ✅ Auto-click play works
- ✅ CDP fetch() via Runtime.evaluate works (correct cookies/headers)
- ❌ Concurrency broken (Lock serializes everything)

## Next Steps
1. Remove Lock
2. Add background reader task
3. Use asyncio.Future for pending responses
4. Test with 4 concurrent segments
