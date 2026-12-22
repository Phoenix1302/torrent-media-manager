import logging
import shutil
from pathlib import Path
from tempfile import mkdtemp
from threading import Lock

import requests
from apscheduler.schedulers.background import BackgroundScheduler

import database as db
import qbit
from services.categories import media_format
from services.recognition import recognize
from config import AUTO_IMPORT_INTERVAL_SECONDS, STAGING_PATH
from importer import resolve_download_path, same_contents
from contextlib import closing
import time
from services import staging
from media_inspector import scan_release_tracks
from media_scan import collect_files, scan_release, is_extra, VIDEO_EXTENSIONS
from services import import_manager
from space_manager import (
    MediaSpaceError,
    get_available_download_bytes,
    get_job_required_download_bytes,
    get_torrent_remaining_bytes,
    is_active_download,
    reserve_media,
    validate_selection,
)

scheduler = BackgroundScheduler()
_tick = Lock()
log = logging.getLogger(__name__)


def is_torrent_complete(torrent):
    if not torrent:
        return False
    state = torrent.get("state", "").lower()
    if state.startswith(
        ("checking", "moving", "allocating", "meta", "error", "missing", "unknown", "forcedmeta")
    ):
        return False
    return float(torrent.get("progress_raw") or 0) >= 1 and not torrent.get("amount_left")


def build_staging_path(job: dict, torrent: dict):
    job_id = job["id"]
    torrent_name = torrent.get("name") or job.get("plex_title") or job.get("title") or "release"

    safe = make_safe_folder_name(torrent_name)

    return Path(STAGING_PATH) / f"{job_id}_{safe}"


def make_safe_folder_name(value: str):
    value = value.strip()
    value = value.replace("/", "_").replace("\\", "_")
    value = value.replace(":", "_").replace("*", "_").replace("?", "_")
    value = value.replace('"', "_").replace("<", "_").replace(">", "_").replace("|", "_")
    value = "_".join(value.split())

    if not value:
        return "release"

    return value[:160]


def selected_sources(torrent, ids, files=None):
    if files is None:
        files = qbit.list_torrent_files_no_pause(torrent["hash"])
    selected = [item for item in files if item["index"] in ids]
    if (
        len(selected) != len(ids)
        or {f["index"] for f in selected} != set(ids)
        or not all(f["is_downloaded"] for f in selected)
    ):
        return []
    root = resolve_download_path(torrent)
    results = []
    for item in selected:
        relative = Path(item["name"])
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("Недопустимое имя файла раздачи")
        if root.is_file():
            relative = Path(root.name)
            source = root
        else:
            if len(relative.parts) > 1 and relative.parts[0] in {root.name, torrent.get("name")}:
                relative = Path(*relative.parts[1:])
            source = root / relative
        if (
            not source.resolve().is_relative_to(root.resolve())
            or not source.is_file()
            or source.stat().st_size != item["size"]
        ):
            return []
        results.append((source, relative))
    return results


def prepare_stage(job, torrent, sources):
    stage = build_staging_path(job, torrent)
    required = sum(src.stat().st_size for src, _ in sources)
    with reserve_media(stage.parent, required):
        # A retry must never merge files from two different attempts.
        stage = Path(mkdtemp(prefix=stage.name + "_", dir=stage.parent))
        with closing(db.get_conn()) as conn, conn:
            conn.execute("""UPDATE import_jobs SET status='copying_stage', resume_status='copying_stage',
                         staging_path=? WHERE id=?""", (str(stage), job['id']))
        try:
            for src, rel in sources:
                target = stage / rel
                target.parent.mkdir(exist_ok=True, parents=True)
                if target.exists():
                    raise ValueError(f'Повтор пути: {rel}')
                before = src.stat()
                shutil.copy2(src, target)
                if not same_contents(src, target) or not import_manager.stat_equal(before, src.stat()):
                    raise OSError(f"Ошибка проверки staging: {src}")
                staging.register(job['id'], target)
        except Exception as exc:
            raise ValueError(f'Копирование прервано. Проверьте {stage}: {exc}') from exc
        with closing(db.get_conn()) as conn, conn:
            conn.execute("UPDATE import_jobs SET status='staging',resume_status='waiting' WHERE id=?", (job['id'],))
    return stage


def process_completed(job, torrent):
    jid = job["id"]
    stage = Path(job["staging_path"]) if job["staging_path"] else None
    series = media_format(job['media_type'], job.get('media_format')) == 'tv'
    if stage and not stage.is_dir():
        stage = None
    if stage:
        source = stage
    else:
        source = resolve_download_path(torrent)
        if source.is_file() and torrent.get("size") and source.stat().st_size != torrent["size"]:
            db.set_job_status_by_id(jid, "waiting", "Размер файла не совпадает с qBittorrent")
            return
    if not stage and (job["file_selection_required"] or source.is_dir()):
        files = qbit.list_torrent_files_no_pause(torrent["hash"])
        ids = (
            job["selected_file_ids"]
            if job["file_selection_required"]
            else [item["index"] for item in files if item["selected"]]
        )
        if job["file_selection_required"]:
            try:
                validate_selection(files, ids)
            except ValueError as exc:
                db.set_file_selection_result(jid, [], "waiting_files", str(exc))
                return
        sources = selected_sources(torrent, ids, files)
        if not sources:
            db.set_job_status_by_id(jid, "waiting", "Ожидание выбранных файлов")
            return
        # An existing qBit job may already have skipped files or share its directory.
        # Never include unrelated files in a move or a mux.
        media = collect_files(source) if source.is_dir() else {}
        known = {path for path, _ in sources}
        unselected_bonus = job['review_required'] and source.is_dir() and any(
            path not in known and path.suffix.lower() in VIDEO_EXTENSIONS and is_extra(path.relative_to(source))
            for path in source.rglob('*')
        )
        extra = any(
            path not in known
            for key in ("video_files", "audio_files", "subtitle_files")
            for path in media.get(key, [])
        )
        if job["file_selection_required"] or extra or unselected_bonus:
            stage = prepare_stage(job, torrent, sources)
            source = stage
            db.set_mux_info(job["torrent_hash"], "staging", str(stage))
    if series and source.is_dir() and scan_release(source)["has_external_tracks"]:
        if not stage:
            stage = prepare_stage(job, torrent, sources)
        db.set_mux_info(job["torrent_hash"], "staging", str(stage))
        scan = scan_release_tracks(stage)
        db.set_mux_info(job["torrent_hash"], "needs_mux", str(stage), "", scan, {}, "")
        return
    db.set_job_status_by_id(jid, "importing")
    import_manager.create_plan(job, source, "selective_staging" if stage else "normal_auto_import", stage)


def finish_metadata(job, files):
    state = 'waiting_files' if job['file_selection_required'] else 'queued_space'
    if not job.get('auto_recognize'):
        db.set_job_status_by_id(job['id'], state)
        return
    torrent = qbit.get_torrent_by_hash(job['torrent_hash']) or {}
    result = recognize(torrent.get('name') or job['title'], files)
    if job['media_type'] in ('anime', 'cartoon'):
        result['media_type'] = job['media_type']
    if result['confidence'] != 'high' and not result['conflict']:
        result.update(media_type=job['media_type'], media_format=job['media_format'])
    db.finish_metadata(job, state, result)


def process_job(job, torrent, budget):
    jid = job["id"]
    key = job["torrent_hash"]
    state = job["status"]
    if not torrent:
        if state == "metadata":
            db.set_job_status_by_id(jid, state, "Ожидание раздачи в qBittorrent")
            return
        db.retry_transient(job, "Раздача пока не найдена в qBittorrent")
        return
    if state == "metadata":
        files = qbit.list_torrent_files_no_pause(key)
        if not files:
            db.set_job_status_by_id(jid, state)
            return
        try:
            qbit.ensure_stopped(key)
        except (RuntimeError, requests.RequestException) as exc:
            db.set_job_status_by_id(jid, "metadata", str(exc))
            return
        finish_metadata(job, files)
        return
    if job["file_selection_required"] and not (job["file_selection_done"] and job["selected_file_ids"]):
        if state == "waiting_files" and not torrent["state"].lower().startswith(("paused", "stopped")):
            qbit.ensure_stopped(key)
        db.set_job_status_by_id(jid, "waiting_files")
        return
    if is_torrent_complete(torrent):
        current = qbit.get_torrent_by_hash(key)
        if not is_torrent_complete(current):
            db.set_job_status_by_id(jid, state, "Повторная проверка раздачи")
            return
        db.reserve_start(jid, 0)
        process_completed(job, current)
        return
    if state == "queued_space" and torrent["state"].lower().startswith(("checking", "moving", "allocating")):
        db.set_job_status_by_id(jid, state, "Ожидание завершения проверки qBittorrent")
        return
    if state == "queued_space" and is_active_download(torrent):
        db.reserve_start(jid, 0)
        with closing(db.get_conn()) as conn, conn:
            conn.execute('UPDATE import_jobs SET start_attempts=0,start_after=0,attempts=0 WHERE id=?', (jid,))
        db.set_job_status_by_id(jid, "waiting")
        return
    if state == "queued_space":
        import config
        if job['start_after'] > time.time():
            db.set_job_status_by_id(jid, state, 'Ожидание подтверждения запуска')
            return
        if job['start_attempts'] > config.JOB_RETRY_LIMIT:
            db.reserve_start(jid, 0)
            db.set_job_status_by_id(jid, 'error', 'qBittorrent не подтвердил запуск. Проверьте раздачу.')
            return
        if budget[0] is None:
            db.set_job_status_by_id(jid, state, "Диск загрузок недоступен")
            return
        try:
            required = get_job_required_download_bytes(job, torrent)
        except ValueError as exc:
            if not job["file_selection_required"]:
                raise
            db.reserve_start(jid, 0)
            db.set_file_selection_result(jid, [], "waiting_files", str(exc))
            return
        if required is None:
            db.set_job_status_by_id(jid, state, "Ожидание размера раздачи")
            return
        delta = required - job["reserved_bytes"]
        if not required and not get_torrent_remaining_bytes(torrent):
            db.set_job_status_by_id(jid, state, "Ожидание подтверждения готовности файлов")
            return
        if delta <= budget[0]:
            budget[0] -= delta
            db.reserve_start(jid, required)
            delay = max(1, config.JOB_RETRY_DELAY_SECONDS) * 2 ** min(job['start_attempts'], 8)
            with closing(db.get_conn()) as conn, conn:
                conn.execute("""UPDATE import_jobs SET status='starting',start_attempts=start_attempts+1,
                             start_after=? WHERE id=?""", (time.time() + delay, jid))
            qbit.start_torrent(key)
            db.set_job_status_by_id(jid, "queued_space", "Ожидание подтверждения запуска")
        else:
            db.set_job_status_by_id(jid, state, f"Недостаточно места: нужно {required} байт")
        return
    db.set_job_status_by_id(jid, "waiting")


def run_auto_import_once():
    if not _tick.acquire(blocking=False):
        return
    try:
        import_manager.resume_pending()
        jobs = db.get_queued_space_jobs() + db.get_waiting_jobs()
        if not jobs:
            return
        try:
            torrents = {item["hash"]: item for item in qbit.list_torrents()}
        except (requests.RequestException, RuntimeError):
            log.exception("qBittorrent unavailable, preserving queue")
            return
        budget = [None]
        if any(job["status"] in ("queued_space", "metadata") for job in jobs):
            try:
                reserved = sum(
                    j["reserved_bytes"]
                    for j in db.list_jobs()
                    if j["status"] != "error" and not is_active_download(torrents.get(j["torrent_hash"], {}))
                )
                budget[0] = get_available_download_bytes(torrents=torrents.values())["available"] - reserved
            except (OSError, RuntimeError):
                log.exception("Download disk unavailable")
        for job in jobs:
            jid = job["id"]
            torrent = torrents.get(job["torrent_hash"])
            if (
                job["status"] == "waiting_files"
                and torrent
                and torrent["state"].lower().startswith(("paused", "stopped"))
            ):
                continue
            try:
                db.claim_job(jid, job["status"], "checking")
                process_job(job, torrent, budget)
            except db.JobConflict:
                continue
            except MediaSpaceError as exc:
                db.set_job_status_by_id(jid, "queued_media", str(exc))
            except (requests.RequestException, OSError) as exc:
                if import_manager.read_plan(jid):
                    db.retry_transient(dict(job, status="resume_import"), str(exc))
                elif job["status"] == "metadata":
                    db.set_job_status_by_id(jid, "metadata", str(exc))
                else:
                    db.retry_transient(job, str(exc))
            except Exception as exc:
                log.exception("Auto import failed: %s", jid)
                db.set_job_status_by_id(jid, "error", str(exc))
    finally:
        _tick.release()


def stop_metadata():
    for job in db.list_jobs("metadata"):
        try:
            files = qbit.list_torrent_files_no_pause(job['torrent_hash'])
            if files:
                db.claim_job(job["id"], "metadata", "checking")
                try:
                    qbit.ensure_stopped(job["torrent_hash"])
                    finish_metadata(job, files)
                except Exception as exc:
                    db.set_job_status_by_id(job["id"], "metadata", str(exc))
        except (requests.RequestException, RuntimeError):
            continue


def start_watcher():
    if not scheduler.running:
        scheduler.add_job(stop_metadata, "interval", seconds=2, id="metadata_stop", replace_existing=True)
        scheduler.add_job(
            run_auto_import_once,
            "interval",
            seconds=AUTO_IMPORT_INTERVAL_SECONDS,
            id="auto_import_watcher",
            replace_existing=True,
            max_instances=1,
        )
        scheduler.start()
