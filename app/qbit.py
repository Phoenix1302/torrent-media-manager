import math
import threading
import time
from typing import Any

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from config import QBITTORRENT_HOST, QBITTORRENT_PASS, QBITTORRENT_USER

_SESSION_LOCK = threading.Lock()
_SHARED_SESSION: requests.Session | None = None
_IS_LOGGED_IN: bool = False


def _create_pooled_session() -> requests.Session:
    session = requests.Session()
    adapter = HTTPAdapter(
        pool_connections=10,
        pool_maxsize=20,
        max_retries=Retry(total=2, backoff_factor=0.2, status_forcelist=[502, 503, 504]),
    )
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


def _do_login(session: requests.Session) -> None:
    login_url = f"{QBITTORRENT_HOST}/api/v2/auth/login"

    response = session.post(
        login_url,
        data={
            "username": QBITTORRENT_USER,
            "password": QBITTORRENT_PASS,
        },
        timeout=15,
    )

    response_text = response.text.strip().lower()

    if response.status_code not in {200, 204}:
        raise RuntimeError(
            f"qBittorrent login failed: HTTP {response.status_code} {response.text}"
        )

    if response_text == "fails.":
        raise RuntimeError(
            f"qBittorrent login failed: HTTP {response.status_code} {response.text}"
        )


def get_session(force_relogin: bool = False) -> requests.Session:
    """Returns a persistent requests.Session with connection pooling and re-login on demand."""
    global _SHARED_SESSION, _IS_LOGGED_IN
    with _SESSION_LOCK:
        if _SHARED_SESSION is None:
            _SHARED_SESSION = _create_pooled_session()
            _IS_LOGGED_IN = False

        if not _IS_LOGGED_IN or force_relogin:
            _do_login(_SHARED_SESSION)
            _IS_LOGGED_IN = True

        return _SHARED_SESSION


def reset_session() -> None:
    """Closes and resets the shared session. Useful for tests and reconnecting."""
    global _SHARED_SESSION, _IS_LOGGED_IN
    with _SESSION_LOCK:
        if _SHARED_SESSION is not None:
            try:
                _SHARED_SESSION.close()
            except Exception:
                pass
            _SHARED_SESSION = None
            _IS_LOGGED_IN = False


def qbit_post(path: str, data: dict | None = None, files: Any = None):
    session = get_session()
    url = f"{QBITTORRENT_HOST}{path}"

    response = session.post(
        url,
        data=data or {},
        files=files,
        timeout=30,
    )

    if response.status_code in {401, 403}:
        session = get_session(force_relogin=True)
        response = session.post(
            url,
            data=data or {},
            files=files,
            timeout=30,
        )

    if response.status_code not in {200, 204}:
        raise RuntimeError(
            f"qBittorrent POST failed: {path} HTTP {response.status_code} {response.text}"
        )

    if path == '/api/v2/torrents/add' and response.text.strip().lower().startswith('fail'):
        raise RuntimeError('qBittorrent отклонил раздачу')
    return response


def qbit_get(path: str, params: dict | None = None):
    session = get_session()
    url = f"{QBITTORRENT_HOST}{path}"

    response = session.get(
        url,
        params=params or {},
        timeout=30,
    )

    if response.status_code in {401, 403}:
        session = get_session(force_relogin=True)
        response = session.get(
            url,
            params=params or {},
            timeout=30,
        )

    if response.status_code != 200:
        raise RuntimeError(
            f"qBittorrent GET failed: {path} HTTP {response.status_code} {response.text}"
        )

    return response


def format_eta(seconds: int | float | None):
    if seconds is None:
        return ""

    try:
        seconds = int(seconds)
    except Exception:
        return ""

    if seconds < 0 or seconds >= 8640000:
        return "∞"

    if seconds == 0:
        return ""

    hours = seconds // 3600
    minutes = (seconds % 3600) // 60

    if hours > 0:
        return f"{hours}ч {minutes}м"

    return f"{minutes}м"


def is_torrent_complete(torrent):
    if not torrent:
        return False
    state = torrent.get("state", "").lower()
    if state.startswith(
        ("checking", "moving", "allocating", "meta", "error", "missing", "unknown", "forcedmeta")
    ):
        return False
    return float(torrent.get("progress_raw") or 0) >= 1 and not torrent.get("amount_left")


def normalize_torrent(item: dict[str, Any]):
    progress_float = float(item.get("progress", 0) or 0)
    progress_percent = round(progress_float * 100, 1)
    eta = item.get("eta")

    return {
        "hash": item.get("hash", ""),
        "name": item.get("name", ""),
        "state": item.get("state", ""),
        "progress": progress_percent,
        "progress_raw": progress_float,
        "amount_left": item.get("amount_left"),
        "size": item.get("size", 0),
        "total_size": item.get("total_size", item.get("size", 0)),
        "downloaded": item.get("downloaded", 0),
        "uploaded": item.get("uploaded", 0),
        "dlspeed": item.get("dlspeed", 0),
        "upspeed": item.get("upspeed", 0),
        "eta": eta,
        "eta_text": format_eta(eta),
        "category": item.get("category", ""),
        "download_path": item.get("download_path", ""),
        "save_path": item.get("save_path", ""),
        "content_path": item.get("content_path", ""),
        "added_on": item.get("added_on", 0),
        "completion_on": item.get("completion_on", 0),
    }


def list_torrents():
    response = qbit_get("/api/v2/torrents/info")
    items = response.json()
    return [normalize_torrent(item) for item in items]


def get_torrent_by_hash(torrent_hash: str):
    response = qbit_get('/api/v2/torrents/info', params={'hashes': torrent_hash})
    for item in response.json():
        if item.get('hash') == torrent_hash:
            return normalize_torrent(item)

    return None


def web_api_version():
    return tuple(int(n) for n in qbit_get('/api/v2/app/webapiVersion').text.strip().split('.'))


def add_magnet(magnet: str, category: str = ''):
    native = web_api_version() >= (2, 8, 15)
    data = {'urls': magnet, 'category': category}
    if native:
        data['stopCondition'] = 'MetadataReceived'
    response = qbit_post('/api/v2/torrents/add', data=data)
    return {'status': 'ok', 'message': response.text, 'native_stop': native}


def add_torrent_file(
    file_bytes: bytes,
    filename: str = "upload.torrent",
    category: str = "",
    stopped: bool = False,
) -> dict:
    """
    Добавляет .torrent файл в qBittorrent через multipart/form-data.
    """
    files = {
        "torrents": (filename, file_bytes, "application/x-bittorrent"),
    }
    data = {
        "category": category,
        "stopped": "true" if stopped else "false",
        "paused": "true" if stopped else "false",
        "autoTMM": "false",
    }

    response = qbit_post("/api/v2/torrents/add", data=data, files=files)

    return {
        "status": "ok",
        "message": response.text,
        "filename": filename,
        "stopped": stopped,
    }


def delete_torrent(torrent_hash: str, delete_files: bool = False):
    data = {
        "hashes": torrent_hash,
        "deleteFiles": "true" if delete_files else "false",
    }

    response = qbit_post("/api/v2/torrents/delete", data=data)

    return {
        "status": "ok",
        "message": response.text,
        "torrent_hash": torrent_hash,
        "delete_files": delete_files,
    }


def stop_torrent(torrent_hash: str):
    data = {
        "hashes": torrent_hash,
    }

    try:
        response = qbit_post("/api/v2/torrents/stop", data=data)

        return {
            "status": "ok",
            "method": "stop",
            "message": response.text,
        }
    except Exception:
        response = qbit_post("/api/v2/torrents/pause", data=data)

        return {
            "status": "ok",
            "method": "pause",
            "message": response.text,
        }


def start_torrent(torrent_hash: str):
    data = {
        "hashes": torrent_hash,
    }

    try:
        response = qbit_post("/api/v2/torrents/start", data=data)

        return {
            "status": "ok",
            "method": "start",
            "message": response.text,
        }
    except Exception:
        response = qbit_post("/api/v2/torrents/resume", data=data)

        return {
            "status": "ok",
            "method": "resume",
            "message": response.text,
        }


def normalize_torrent_file(item: dict[str, Any], index: int):
    size = int(item.get("size", 0) or 0)
    progress = float(item.get("progress", 0) or 0)
    priority = int(item.get("priority", 0) or 0)

    return {
        "index": int(item.get("index", index)),
        "name": item.get("name", ""),
        "size": size,
        "size_text": format_size(size),
        "progress": round(progress * 100, 1),
        "progress_raw": progress,
        "priority": priority,
        "selected": priority > 0,
        "is_downloaded": progress >= 1,
    }


def list_torrent_files_no_pause(torrent_hash: str):
    """
    То же самое, что list_torrent_files(), но без постановки на паузу.
    Используется watcher-ом перед импортом.
    """
    response = qbit_get(
        "/api/v2/torrents/files",
        params={
            "hash": torrent_hash,
        },
    )

    items = response.json()

    return [
        normalize_torrent_file(item, index)
        for index, item in enumerate(items)
    ]


def set_file_priority(torrent_hash: str, file_ids: list[int], priority: int):
    if not file_ids:
        return {
            "status": "ok",
            "message": "No file ids provided",
        }

    data = {
        "hash": torrent_hash,
        "id": "|".join(str(file_id) for file_id in file_ids),
        "priority": str(priority),
    }

    response = qbit_post("/api/v2/torrents/filePrio", data=data)

    return {
        "status": "ok",
        "message": response.text,
        "torrent_hash": torrent_hash,
        "file_ids": file_ids,
        "priority": priority,
    }


def ensure_stopped(torrent_hash):
    stop_torrent(torrent_hash)
    for _ in range(10):
        item = get_torrent_by_hash(torrent_hash)
        if item and item['state'].lower().startswith(('stopped', 'paused')):
            return
        time.sleep(0.2)
    raise RuntimeError('qBittorrent не подтвердил остановку')


def select_torrent_files(torrent_hash, selected_file_ids):
    ensure_stopped(torrent_hash)
    files = list_torrent_files_no_pause(torrent_hash)
    selected = set(selected_file_ids)
    all_ids = {item['index'] for item in files}
    if not selected or not selected <= all_ids or len(all_ids) != len(files):
        raise ValueError('Неизвестный индекс файла')
    set_file_priority(torrent_hash, sorted(selected), 1)
    set_file_priority(torrent_hash, sorted(all_ids - selected), 0)
    for _ in range(10):
        current = list_torrent_files_no_pause(torrent_hash)
        if (len(current) == len(all_ids) and {f['index'] for f in current} == all_ids and
                {f['index'] for f in current if f['selected']} == selected):
            return sorted(selected)
        time.sleep(0.2)
    raise RuntimeError('qBittorrent не подтвердил выбор файлов')


def format_size(size: int | float | None):
    if size is None:
        return ""

    try:
        size = float(size)
    except Exception:
        return ""

    if size <= 0:
        return "0 B"

    units = ["B", "KB", "MB", "GB", "TB"]
    power = min(int(math.log(size, 1024)), len(units) - 1)
    value = size / (1024 ** power)

    if power == 0:
        return f"{int(value)} {units[power]}"

    return f"{value:.2f} {units[power]}"
