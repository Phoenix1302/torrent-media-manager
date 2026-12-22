import asyncio
import json
import threading
import time

from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

import config
from api.health import disk
from database import (
    list_jobs,
)
from muxer import progress_tracker
from qbit import (
    list_torrents,
)

router = APIRouter()

_snapshot_lock = threading.Lock()
_snapshot = {}
_snapshot_time = 0.0


def event_snapshot():
    global _snapshot_time, _snapshot
    with _snapshot_lock:
        if time.monotonic() - _snapshot_time < config.SSE_INTERVAL_SECONDS and _snapshot:
            return _snapshot
        state = {"type": "tick", "active_mux": progress_tracker.get_all_active(), "disk": disk()}
        for name, load in [("torrents", list_torrents), ("jobs", list_jobs)]:
            try:
                state[name] = load()
                state[name + "_updated"] = time.time()
            except Exception:
                state[name] = None
                state[name + "_updated"] = _snapshot.get(name + "_updated")
        _snapshot = state
        _snapshot_time = time.monotonic()
        return state


@router.get("/api/events")
async def sse_events(request: Request, once: bool = False):
    async def stream():
        while not await request.is_disconnected():
            payload = await asyncio.to_thread(serialized_snapshot)
            yield f"data: {payload}\n\n"
            if once:
                return
            await asyncio.sleep(config.SSE_INTERVAL_SECONDS)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def serialized_snapshot():
    return json.dumps(event_snapshot(), ensure_ascii=False)
