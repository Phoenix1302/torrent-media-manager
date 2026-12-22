import math
import shutil
from collections import defaultdict
from contextlib import contextmanager
from pathlib import Path
from threading import Lock

import config
from config import (
    DOWNLOAD_DISK_PATH,
    MIN_FREE_DLC_SPACE_BYTES,
    QBIT_PREALLOCATE_DISK_SPACE,
)
from qbit import list_torrent_files_no_pause, list_torrents

ACTIVE_DOWNLOAD_STATES = {
    "downloading",
    "forceddl",
    "stalleddl",
    "metadl",
    "allocating",
    "checkingdl",
    "queuedl",
    "queueddl",
}


def get_download_disk_usage():
    usage = shutil.disk_usage(DOWNLOAD_DISK_PATH)

    return {
        "path": DOWNLOAD_DISK_PATH,
        "total": int(usage.total),
        "used": int(usage.used),
        "free": int(usage.free),
        "reserve": int(MIN_FREE_DLC_SPACE_BYTES),
        "preallocate": bool(QBIT_PREALLOCATE_DISK_SPACE),
    }


def get_torrent_remaining_bytes(torrent: dict):
    if torrent.get('amount_left') is not None:
        return max(0, int(torrent['amount_left']))
    total = int(torrent.get('size') or torrent.get('total_size') or 0)
    if total <= 0:
        return None
    # Lifetime traffic can include re-downloads and is not a completion counter.
    return max(0, math.ceil(total * (1 - float(torrent.get('progress_raw') or 0))))


def is_active_download(torrent: dict):
    state = str(torrent.get("state") or "").lower()
    progress = float(torrent.get("progress_raw") or 0)

    if progress >= 1:
        return False

    return state in ACTIVE_DOWNLOAD_STATES


def additional_bytes(torrent, remaining, files=None):
    """Credit only physical blocks on the measured device, never apparent file size."""
    if not QBIT_PREALLOCATE_DISK_SPACE or not remaining:
        return remaining
    root = torrent.get('download_path') or torrent.get('save_path')
    if not root:
        return remaining
    try:
        device = Path(DOWNLOAD_DISK_PATH).stat().st_dev
        if files is None:
            files = [f for f in list_torrent_files_no_pause(torrent['hash']) if f['selected']]
        missing = 0
        if sum(item['size'] for item in files) < remaining:
            return remaining
        for item in files:
            path = Path(root) / item['name']
            if not path.exists():
                path = path.with_name(path.name + '.!qB')
            st = path.stat()
            if st.st_dev != device or path.is_symlink():
                return remaining
            missing += max(0, item['size'] - st.st_blocks * 512)
        return min(remaining, missing) if files else remaining
    except (OSError, RuntimeError, KeyError):
        return remaining


def get_active_reserved_bytes(exclude_hash='', torrents=None):
    total_reserved = 0
    details = []

    for torrent in list_torrents() if torrents is None else torrents:
        torrent_hash = torrent.get("hash") or ""

        if exclude_hash and torrent_hash == exclude_hash:
            continue

        if not is_active_download(torrent):
            continue

        remaining = get_torrent_remaining_bytes(torrent)

        if not remaining:
            continue

        total_reserved += additional_bytes(torrent, remaining)
        details.append(
            {
                "hash": torrent_hash,
                "name": torrent.get("name") or "",
                "state": torrent.get("state") or "",
                "remaining": remaining,
            }
        )

    return {
        "reserved": total_reserved,
        "items": details,
    }


def get_available_download_bytes(exclude_hash="", torrents=None):
    usage = get_download_disk_usage()
    active = get_active_reserved_bytes(exclude_hash, torrents)

    active_reserved_used_in_formula = active['reserved']
    available = usage["free"] - usage["reserve"] - active_reserved_used_in_formula

    return {
        "path": usage["path"],
        "total": usage["total"],
        "used": usage["used"],
        "free": usage["free"],
        "reserve": usage["reserve"],
        "preallocate": bool(QBIT_PREALLOCATE_DISK_SPACE),
        "active_reserved": active["reserved"],
        "active_reserved_used_in_formula": active_reserved_used_in_formula,
        "available": max(available, 0),
        "active_items": active["items"],
    }


def validate_selection(files, selected_file_ids):
    selected_set = set(selected_file_ids)
    if len({f['index'] for f in files}) != len(files) or len(selected_set) != len(selected_file_ids):
        raise ValueError('Повтор индекса файла. Повторите выбор.')
    if {f['index'] for f in files if f['selected']} != selected_set:
        raise ValueError('Приоритеты файлов изменились в qBittorrent. Повторите выбор.')


def calculate_selected_files_size(torrent_hash: str, selected_file_ids: list[int]):
    selected_set = {int(item) for item in selected_file_ids}
    files = list_torrent_files_no_pause(torrent_hash)
    validate_selection(files, selected_file_ids)

    total_size = 0
    matched_ids = []

    for item in files:
        file_id = int(item.get("index", -1))

        if file_id not in selected_set:
            continue

        total_size += math.ceil(int(item['size']) * (1 - float(item.get('progress_raw', 0))))
        matched_ids.append(file_id)

    return {
        "size": total_size,
        "matched_ids": matched_ids,
        "files": [f for f in files if f["index"] in selected_set],
        "total_files": len(files),
    }


def get_job_required_download_bytes(job: dict, torrent: dict | None = None):
    selected_file_ids = job.get("selected_file_ids") or []
    torrent_hash = job.get("torrent_hash") or ""

    if selected_file_ids and torrent_hash:
        selected = calculate_selected_files_size(
            torrent_hash=torrent_hash,
            selected_file_ids=[int(item) for item in selected_file_ids],
        )

        return additional_bytes(torrent or {}, selected['size'], selected['files'])

    if torrent:
        remaining = get_torrent_remaining_bytes(torrent)
        return additional_bytes(torrent, remaining) if remaining is not None else None

    return None


class MediaSpaceError(RuntimeError):
    pass


_reservations = defaultdict(int)
_lock = Lock()


def media_root(folder):
    root = Path(folder)
    while not root.exists() and root.parent != root:
        root = root.parent
    if root in (Path('/'),Path('/mnt'),Path('/mnt/main_data')) or not root.is_dir():
        raise MediaSpaceError(f'Диск недоступен: {folder}')
    return root


def check_media(folder, size):
    root = media_root(folder)
    device = root.stat().st_dev
    if _reservations[device] + size + config.MIN_FREE_MEDIA_SPACE_BYTES > shutil.disk_usage(root).free:
        raise MediaSpaceError(f'Недостаточно места: {root}, требуется {size} байт')


@contextmanager
def reserve_media(folder, size):
    root = media_root(folder)
    device = root.stat().st_dev
    with _lock:
        check_media(root, size)
        Path(folder).mkdir(parents=True, exist_ok=True)
        _reservations[device] += size
    try:
        yield
    finally:
        with _lock:
            _reservations[device] -= size
