from fastapi import APIRouter, Body

import database as db
from api.common import failure
from qbit import (
    delete_torrent,
    list_torrents,
)
from qbit import (
    list_torrent_files_no_pause as list_torrent_files,
)

router = APIRouter()


@router.get("/api/torrents")
def torrents():
    return {
        "status": "ok",
        "items": list_torrents(),
    }


@router.get("/api/torrents/{torrent_hash}/files")
def torrent_files(torrent_hash: str):
    try:
        files = list_torrent_files(torrent_hash)

        return {
            "status": "ok",
            "torrent_hash": torrent_hash,
            "files": files,
            "count": len(files),
            "metadata_ready": len(files) > 0,
        }

    except Exception as exc:
        return failure(exc, 503)


@router.delete("/api/torrents/{torrent_hash}")
def delete_qbit_torrent(
    torrent_hash: str,
    delete_files: bool = False,
    confirmed_files: list[str] | None = Body(None),
):
    if torrent_hash.lower() == "all" or "|" in torrent_hash:
        return failure("Выберите одну раздачу", 422)
    if db.get_job_by_hash(torrent_hash):
        return failure("Сначала завершите или удалите задачу импорта", 409)
    if delete_files:
        files = list_torrent_files(torrent_hash)
        if not confirmed_files or sorted(confirmed_files) != sorted(item["name"] for item in files):
            return failure("Подтвердите актуальный список удаляемых файлов", 409)
    result = delete_torrent(
        torrent_hash=torrent_hash,
        delete_files=delete_files,
    )

    return {
        "status": "ok",
        "result": result,
    }
