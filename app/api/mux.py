import asyncio
import json
from pathlib import Path

from fastapi import APIRouter, Form

import database as db
from api.common import failure
from database import (
    get_job_by_id,
    set_job_status_by_id,
    update_mux_selection,
)
from muxer import get_mux_progress, run_mux_job_async
from services import import_manager

router = APIRouter()

mux_tasks = {}


def parse_selected_tracks_json(value: str):
    if not value.strip():
        return {
            "audio": [],
            "subtitles": [],
        }

    data = json.loads(value)
    if not isinstance(data, dict):
        raise ValueError("Ожидался объект с настройками дорожек")

    if "audio" not in data:
        data["audio"] = []

    if "subtitles" not in data:
        data["subtitles"] = []

    return data


@router.get("/{job_id}/tracks")
def get_job_tracks(job_id: int):
    job = get_job_by_id(job_id)

    if not job:
        return failure("Job not found", 404)

    ext_tracks = job.get("external_tracks") or {}

    return {
        "status": "ok",
        "job": job,
        "external_tracks": ext_tracks,
        "internal_tracks": ext_tracks.get("internal_tracks") or {},
        "selected_tracks": job.get("selected_tracks") or {},
    }


def import_mux(job_id, confirm):
    job = get_job_by_id(job_id)
    if not job:
        return failure("Job not found", 404)
    expected = "mux_review" if confirm else "needs_mux"
    if not job.get("staging_path"):
        return failure("Job has no staging_path", 409)
    db.claim_job(job_id, expected, "importing")
    try:
        stage = job["staging_path"]
        source = (job.get("mux_result_path") or Path(stage) / "Result") if confirm else stage
        if (
            confirm
            and Path(source) == Path(stage) / "Result"
            and any(p.is_dir() for p in Path(source).iterdir())
        ):
            raise ValueError(
                "В старом Result несколько попыток. Повторите склейку для выбора точного результата."
            )
        result = import_manager.create_plan(job, source, "confirm_mux" if confirm else "skip_mux", stage)
        if result["status"] == "error":
            return failure(result["message"], 409)
        return result
    except Exception as exc:
        current = get_job_by_id(job_id)
        if current and current["status"] == "importing":
            state = "error" if import_manager.read_plan(job_id) else expected
            set_job_status_by_id(job_id, state, str(exc))
        return failure(exc, 409)


@router.post("/{job_id}/skip-mux")
def skip_mux_and_import(job_id: int):
    return import_mux(job_id, False)


@router.post("/{job_id}/confirm-mux")
def confirm_mux(job_id: int):
    return import_mux(job_id, True)


@router.post("/{job_id}/cancel-mux")
async def cancel_mux(job_id: int):
    task = mux_tasks.get(job_id)
    if not task or task.done():
        return failure("Нет активной склейки", 409)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    if task.cancelled():
        # Cancellation before the coroutine's first instruction skips its finally block.
        job = await asyncio.to_thread(get_job_by_id, job_id)
        if job and job["status"] == "muxing":
            await asyncio.to_thread(
                db.claim_job, job_id, "muxing", "mux_review" if job["mux_result_path"] else "needs_mux"
            )
    return {"status": "ok"}


@router.post("/{job_id}/start-mux")
async def start_mux(job_id: int, selected_tracks_json: str = Form(...)):
    if job_id in mux_tasks:
        return failure("Предыдущая склейка ещё не завершена", 409)
    job = await asyncio.to_thread(get_job_by_id, job_id)
    if not job:
        return failure("Job not found", 404)
    if not job.get("staging_path"):
        return failure("Job has no staging_path", 409)
    try:
        tracks = parse_selected_tracks_json(selected_tracks_json)
    except (ValueError, TypeError) as exc:
        return failure(exc)
    expected = job["status"] if job["status"] == "mux_review" else "needs_mux"
    await asyncio.to_thread(db.claim_job, job_id, expected, "muxing")
    try:
        await asyncio.to_thread(
            update_mux_selection,
            job_id=job_id,
            status="muxing",
            selected_tracks=tracks,
            mux_result_path=job.get("mux_result_path") or "",
        )
        task = asyncio.create_task(
            run_mux_job_async(
                job_id=job_id,
                staging_path=job["staging_path"],
                selected_tracks=tracks,
                previous_result=job.get("mux_result_path") or "",
            )
        )
        mux_tasks[job_id] = task

        def forget(done):
            if mux_tasks.get(job_id) is done:
                mux_tasks.pop(job_id)

        task.add_done_callback(forget)
    except Exception as exc:
        await asyncio.to_thread(set_job_status_by_id, job_id, expected, str(exc))
        return failure(exc, 503)
    return {"status": "started", "message": "Muxing started in background", "job_id": job_id}


@router.get("/{job_id}/mux-progress")
def get_job_mux_progress(job_id: int):
    progress = get_mux_progress(job_id)
    if progress is None:
        job = get_job_by_id(job_id)
        if not job:
            return failure("Job not found", 404)
        status = job.get("status") or ""
        is_done = status in {"mux_review", "imported"}
        return {
            "job_id": job_id,
            "status": status,
            "current_file_index": 0,
            "total_files": 0,
            "current_percent": 100.0 if is_done else 0.0,
            "overall_percent": 100.0 if is_done else 0.0,
            "current_file_name": "",
            "log": [],
            "error": job.get("error") or None,
        }
    return progress
