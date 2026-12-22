import os
import shutil
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import HTMLResponse, JSONResponse

import config
import database as db
from config import APP_VERSION

router = APIRouter()


def format_bytes(value: int | float):
    try:
        value = float(value)
    except Exception:
        return ""

    if value < 0:
        value = 0

    units = ["B", "KB", "MB", "GB", "TB", "PB"]
    index = 0

    while value >= 1024 and index < len(units) - 1:
        value /= 1024
        index += 1

    if index == 0:
        return f"{int(value)} {units[index]}"

    return f"{value:.2f} {units[index]}"


def get_main_data_disk_path():
    explicit_path = (os.environ.get("MAIN_DATA_DISK_PATH") or os.environ.get("MAIN_DATA_PATH") or "").strip()

    if explicit_path:
        return explicit_path

    staging_path = os.environ.get("STAGING_PATH", "/mnt/main_data/Media/InComplete").strip()

    if staging_path:
        path = Path(staging_path)

        if path.name.lower() == "incomplete":
            return str(path.parent)

        return str(path)

    return "/mnt/main_data/Media"


@router.get("/")
def index():
    return HTMLResponse(
        Path("static/index.html").read_text(encoding="utf-8").replace("__VERSION__", APP_VERSION)
    )


@router.get("/api/health")
def health():
    return {
        "status": "ok",
        "app": "torrent-media-manager",
        "version": APP_VERSION,
    }


@router.get("/api/disk")
def disk():
    path = get_main_data_disk_path()

    try:
        usage = shutil.disk_usage(path)
        total = int(usage.total)
        used = int(usage.used)
        free = int(usage.free)
        used_percent = round((used / total) * 100, 1) if total else 0
        free_percent = round((free / total) * 100, 1) if total else 0

        return {
            "status": "ok",
            "reserve": config.MIN_FREE_MEDIA_SPACE_BYTES,
            "downloads": download_disk(),
            "path": path,
            "total": total,
            "used": used,
            "free": free,
            "total_text": format_bytes(total),
            "used_text": format_bytes(used),
            "free_text": format_bytes(free),
            "used_percent": used_percent,
            "free_percent": free_percent,
        }

    except OSError as exc:
        return {
            "status": "error",
            "downloads": download_disk(),
            "path": path,
            "message": str(exc),
        }


def download_disk():
    from space_manager import get_download_disk_usage

    try:
        return get_download_disk_usage()
    except OSError as exc:
        return {"error": str(exc)}


@router.get("/api/health/ready")
def ready():
    from contextlib import closing

    from qbit import web_api_version

    checks = {"disk": disk(), "tmdb_configured": bool(config.TMDB_API_KEY)}
    try:
        with closing(db.get_conn()) as conn:
            checks["schema"] = conn.execute("PRAGMA user_version").fetchone()[0]
            checks["cleanup_pending"] = conn.execute("SELECT COUNT(*) FROM cleanup_queue").fetchone()[0]
        checks["qbit_api"] = web_api_version()
    except Exception as exc:
        checks["error"] = str(exc)
    ok = (
        "error" not in checks
        and checks.get("schema") == 4
        and checks["disk"]["status"] == "ok"
        and "error" not in checks["disk"]["downloads"]
    )
    return JSONResponse(dict(status="ok" if ok else "error", checks=checks), status_code=200 if ok else 503)
