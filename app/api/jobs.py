import json

from fastapi import APIRouter, BackgroundTasks, Form

import database as db
import watcher
from api.common import failure
from database import (
    delete_job,
    get_job_by_id,
    list_jobs,
    set_file_selection_result,
    set_job_status_by_id,
    upsert_job,
)
from qbit import (
    get_torrent_by_hash,
    select_torrent_files,
)
from services.categories import normalize_media_type
from title_cleaner import (
    recommend_media_type,
)

router = APIRouter()


def parse_selected_file_ids(value: str):
    if not value.strip():
        return []

    try:
        parsed = json.loads(value)
    except Exception:
        parsed = [
            int(item.strip()) if item.strip().isdigit() else None for item in value.split(",") if item.strip()
        ]

    if not isinstance(parsed, list):
        return []

    if any(type(item) is not int or item < 0 for item in parsed):
        return []
    return sorted(set(parsed))


@router.get("/api/jobs")
def jobs():
    return {
        "status": "ok",
        "items": list_jobs(),
    }


@router.post("/api/jobs/trigger-check")
def trigger_jobs_check(background_tasks: BackgroundTasks):
    from watcher import run_auto_import_once

    background_tasks.add_task(run_auto_import_once)
    return {
        "status": "ok",
        "message": "Auto-import check triggered in background",
    }


@router.post("/api/jobs")
def create_job_for_existing_torrent(
    torrent_hash: str = Form(...),
    media_type: str = Form(...),
    title: str = Form(...),
    plex_title: str = Form(""),
    year: str = Form(""),
    season: int = Form(1),
    episode: int = Form(1),
    episode_title: str = Form(""),
    season_pack: bool = Form(False),
    start_episode: int = Form(1),
    review_required: bool = Form(False),
):
    if media_type == "auto":
        torrent = get_torrent_by_hash(torrent_hash) or {}
        category = torrent.get("category")
        media_type = normalize_media_type(category, recommend_media_type(title).media_type)
    else:
        media_type = normalize_media_type(media_type)

    final_title = plex_title.strip() or title.strip()

    upsert_job(
        torrent_hash=torrent_hash,
        media_type=media_type,
        title=title.strip(),
        plex_title=final_title,
        year=year.strip(),
        season=season,
        episode=episode,
        episode_title=episode_title.strip(),
        season_pack=season_pack,
        start_episode=start_episode,
        file_selection_required=False,
        review_required=review_required,
    )

    return {
        "status": "ok",
        "message": "Import job saved",
        "torrent_hash": torrent_hash,
    }


@router.delete("/api/jobs/{job_id}")
def delete_import_job(job_id: int):
    try:
        delete_job(job_id)
    except LookupError as exc:
        return failure(exc, 404)

    return {
        "status": "ok",
        "message": "Import job deleted",
        "job_id": job_id,
    }


@router.post("/api/jobs/{job_id}/select-files")
def select_files_for_job(
    job_id: int, background_tasks: BackgroundTasks, selected_file_ids_json: str = Form(...)
):
    job = get_job_by_id(job_id)
    if not job:
        return failure("Job not found", 404)
    ids = parse_selected_file_ids(selected_file_ids_json)
    if not ids:
        return failure("No selected files")
    db.claim_job(job_id, "waiting_files", "selecting")
    try:
        confirmed = select_torrent_files(job["torrent_hash"], ids)
        set_file_selection_result(job_id, confirmed, "queued_space")
    except Exception as exc:
        set_job_status_by_id(job_id, "waiting_files", str(exc))
        return failure(exc, 422 if isinstance(exc, ValueError) else 503)
    background_tasks.add_task(watcher.run_auto_import_once)
    return {"status": "queued_space", "selected_file_ids": confirmed, "job_id": job_id}
