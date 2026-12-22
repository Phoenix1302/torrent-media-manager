import asyncio
import os
from contextlib import asynccontextmanager

import requests
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

import database as db
import watcher
from api import downloads, events, health, history, imports, jobs, mux, torrents
from api.common import failure
from api.mux import mux_tasks
from config import APP_VERSION, UMASK
from database import (
    init_db,
)
from watcher import start_watcher


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        os.umask(UMASK)
    except Exception:
        pass
    init_db()
    start_watcher()
    try:
        yield
    finally:
        tasks = list(mux_tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if watcher.scheduler.running:
            await asyncio.to_thread(watcher.scheduler.shutdown)


app = FastAPI(title="Torrent Media Manager", version=APP_VERSION, lifespan=lifespan)


@app.exception_handler(db.JobConflict)
async def conflict(request, exc):
    return failure(exc, 409)


@app.exception_handler(requests.RequestException)
async def unavailable(request, exc):
    return failure("qBittorrent недоступен", 503)


app.mount("/static", StaticFiles(directory="static"), name="static")


@app.exception_handler(RuntimeError)
async def service_error(request, exc):
    return failure(exc, 503)


for component in (health, jobs, torrents, imports, history, events):
    app.include_router(component.router)
app.include_router(downloads.router, prefix="/api")
app.include_router(mux.router, prefix="/api/jobs")
