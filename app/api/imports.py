from contextlib import closing

from fastapi import APIRouter, BackgroundTasks
from pydantic import BaseModel, Field

import database as db
import watcher
from api.common import failure
from services import import_manager

router = APIRouter(prefix="/api/jobs")


class Assignment(BaseModel):
    season: int = Field(default=1, ge=0, le=999)
    episode: int = Field(default=1, ge=0, le=9999)
    episode_title: str = Field(default="", max_length=180)
    included: bool = True


class Changes(BaseModel):
    revision: int
    items: list[Assignment]
    confirm: bool = False


@router.get("/{job_id}/plan")
def plan(job_id: int):
    result = import_manager.read_plan(job_id)
    if not result:
        return failure("План не найден", 404)
    return result


@router.post("/{job_id}/plan")
def save_plan(job_id: int, changes: Changes, background_tasks: BackgroundTasks):
    job = db.get_job_by_id(job_id)
    if not job:
        return failure("Задача не найдена", 404)
    try:
        import_manager.edit_plan(job, changes.revision, changes.items, changes.confirm)
    except ValueError as exc:
        return failure(exc)
    if changes.confirm:
        background_tasks.add_task(watcher.run_auto_import_once)
    return {"status": "queued" if changes.confirm else "saved"}


@router.post("/{job_id}/retry")
def retry(job_id: int, background_tasks: BackgroundTasks):
    from api.downloads import retry_add
    with closing(db.get_conn()) as conn, conn:
        pending = conn.execute('SELECT * FROM pending_add WHERE job_id=?', (job_id,)).fetchone()
        if pending:
            claimed = conn.execute("UPDATE import_jobs SET status='adding' WHERE id=? AND status='error'", (job_id,))
            if not claimed.rowcount:
                return failure('Добавление уже выполняется', 409)
    if pending:
        retry_add(job_id, pending)
        background_tasks.add_task(watcher.run_auto_import_once)
        return {'status': 'queued'}
    with closing(db.get_conn()) as conn, conn:
        interrupted = conn.execute("SELECT staging_path FROM import_jobs WHERE id=? AND status='error' AND resume_status='copying_stage'", (job_id,)).fetchone()
        if interrupted:
            from pathlib import Path
            if Path(interrupted[0]).exists():
                return failure(f'Переместите незавершённую рабочую папку перед повтором: {interrupted[0]}', 409)
            conn.execute("UPDATE import_jobs SET staging_path='',resume_status='waiting' WHERE id=?", (job_id,))
            conn.execute('DELETE FROM stage_files WHERE job_id=?', (job_id,))
        changed = conn.execute(
            """UPDATE import_jobs SET status=CASE
            WHEN id IN (SELECT job_id FROM import_plans) THEN 'resume_import'
            WHEN resume_status IN ('needs_mux','mux_review','metadata','waiting_files','queued_space','queued_media')
                THEN resume_status
            WHEN file_selection_required AND NOT file_selection_done THEN 'waiting_files'
            ELSE 'waiting' END, error='',attempts=0,start_after=0,start_attempts=0,cancel_requested=0,retry_at=0
            WHERE id=? AND status IN ('error','retry_pending')""",
            (job_id,),
        )
        if not changed.rowcount:
            return failure("Повтор сейчас недоступен", 409)
    background_tasks.add_task(watcher.run_auto_import_once)
    return {"status": "queued"}


@router.post("/{job_id}/cancel-import")
def cancel(job_id: int):
    with closing(db.get_conn()) as conn, conn:
        changed = conn.execute(
            "UPDATE import_jobs SET cancel_requested=1 WHERE id=? AND status='importing'", (job_id,)
        )
        if not changed.rowcount:
            return failure("Нет активного импорта", 409)
    return {"status": "stopping"}
