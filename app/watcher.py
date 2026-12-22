import logging
import shutil
from pathlib import Path
from threading import Lock
from tempfile import mkdtemp

import requests
from apscheduler.schedulers.background import BackgroundScheduler

import config
import database as db
import qbit
from config import AUTO_IMPORT_INTERVAL_SECONDS, STAGING_PATH
from importer import cleanup_path, import_from_path, resolve_download_path
from media_inspector import scan_release_tracks
from media_scan import scan_release
from space_manager import (
    MediaSpaceError, get_available_download_bytes, get_job_required_download_bytes,
    reserve_media,
)

scheduler = BackgroundScheduler()
_tick = Lock()
log = logging.getLogger(__name__)


def is_torrent_complete(torrent):
    if not torrent:
        return False
    state = torrent.get('state', '').lower()
    if state.startswith(('checking', 'moving', 'allocating', 'meta', 'error', 'missing', 'unknown', 'forcedmeta')):
        return False
    return float(torrent.get('progress_raw') or 0) >= 1 and not torrent.get('amount_left')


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


def build_metadata(job: dict):
    title = job["plex_title"] or job["title"]

    return {
        "title": title,
        "original_title": job["title"],
        "year": job["year"] or "",
    }


def import_args(job):
    return dict(media_type=job['media_type'], metadata=build_metadata(job),
                season=job['season'], episode=job['episode'], episode_title=job['episode_title'],
                season_pack=bool(job['season_pack']), start_episode=job['start_episode'])


def finish_import(job, result, mode, staging=None):
    db.record_import_history(job, {'mode': mode, 'result': result}, finish=True)
    # Never turn a committed import back into a download on cleanup failure.
    try:
        if staging:
            cleanup_path(staging)
        elif config.IMPORT_MODE == 'move' or (
            config.IMPORT_MODE == 'copy' and config.DELETE_SOURCE_AFTER_IMPORT
        ):
            for item in result.get('imported_items') or [result['import']]:
                source = Path(item['source'])
                if item['status'] == 'imported' and source != Path(item['target']):
                    source.unlink(missing_ok=True)
    except OSError:
        log.exception('Cleanup pending for job %s', job['id'])


def selected_sources(torrent, ids):
    files = qbit.list_torrent_files_no_pause(torrent['hash'])
    selected = [item for item in files if item['index'] in ids]
    if {f['index'] for f in selected} != set(ids) or not all(f['is_downloaded'] for f in selected):
        return []
    root = resolve_download_path(torrent)
    results = []
    for item in selected:
        relative = Path(item['name'])
        if root.is_file():
            relative = Path(root.name)
            source = root
        else:
            if len(relative.parts) > 1 and relative.parts[0] in {root.name, torrent['name']}:
                relative = Path(*relative.parts[1:])
            source = root / relative
        if not source.is_file() or source.stat().st_size != item['size']:
            return []
        results.append((source, relative))
    return results


def prepare_stage(job, torrent, sources):
    stage = build_staging_path(job, torrent)
    required = sum(src.stat().st_size for src, _ in sources)
    with reserve_media(stage.parent, required):
        db.set_job_status_by_id(job['id'], 'staging')
        # A retry must never merge files from two different attempts.
        stage = Path(mkdtemp(prefix=stage.name + '_', dir=stage.parent))
        try:
            for src, rel in sources:
                target = stage / rel
                target.parent.mkdir(exist_ok=True, parents=True)
                shutil.copy2(src, target)
        except Exception:
            cleanup_path(stage)
            raise
    return stage


def process_completed(job, torrent):
    jid = job['id']
    stage = Path(job['staging_path']) if job['status'] == 'queued_media' and job['staging_path'] else None
    series = job['media_type'] in ('tv', 'anime')
    if stage and not stage.is_dir():
        stage = None
    if stage:
        source = stage
    elif job['file_selection_required']:
        sources = selected_sources(torrent, job['selected_file_ids'])
        if not sources:
            db.set_job_status_by_id(jid, 'waiting', 'Ожидание выбранных файлов')
            return
        stage = prepare_stage(job, torrent, sources)
        source = stage
        db.set_mux_info(job['torrent_hash'], 'staging', str(stage))
    else:
        source = resolve_download_path(torrent)
    if series and source.is_dir() and scan_release(source)['has_external_tracks']:
        if not stage:
            sources = [(p, p.relative_to(source)) for p in source.rglob('*') if p.is_file()]
            stage = prepare_stage(job, torrent, sources)
        db.set_mux_info(job['torrent_hash'], 'staging', str(stage))
        scan = scan_release_tracks(stage)
        db.set_mux_info(job['torrent_hash'], 'needs_mux', str(stage), '', scan, {}, '')
        return
    db.set_job_status_by_id(jid, 'importing')
    result = import_from_path(source, **import_args(job))
    finish_import(job, result, 'selective_staging' if stage else 'normal_auto_import', stage)


def process_job(job, torrent, budget):
    jid = job['id']
    key = job['torrent_hash']
    state = job['status']
    if not torrent:
        db.retry_transient(job, 'Раздача пока не найдена в qBittorrent')
        return
    if state == 'metadata':
        if not qbit.list_torrent_files_no_pause(key):
            db.set_job_status_by_id(jid, state)
            return
        qbit.ensure_stopped(key)
        if job['file_selection_required']:
            db.set_job_status_by_id(jid, 'waiting_files')
            return
        state = 'queued_space'
    if job['file_selection_required'] and not (job['file_selection_done'] and job['selected_file_ids']):
        if state == 'waiting_files' and not torrent['state'].lower().startswith(('paused','stopped')):
            qbit.ensure_stopped(key)
        db.set_job_status_by_id(jid, 'waiting_files')
        return
    if is_torrent_complete(torrent):
        process_completed(job, torrent)
        return
    if state == 'queued_space':
        if budget[0] is None:
            db.set_job_status_by_id(jid, state, 'Диск загрузок недоступен')
            return
        required = get_job_required_download_bytes(job, torrent)
        if 0 < required <= budget[0]:
            budget[0] -= required
            db.set_job_status_by_id(jid, 'starting')
            qbit.start_torrent(key)
            db.set_job_status_by_id(jid, 'waiting')
        else:
            db.set_job_status_by_id(jid, state, 'Ожидание размера или места на диске')
        return
    db.set_job_status_by_id(jid, 'waiting')


def run_auto_import_once():
    if not _tick.acquire(blocking=False):
        return
    try:
        jobs = db.get_queued_space_jobs() + db.get_waiting_jobs()
        if not jobs:
            return
        try:
            torrents = {item['hash']: item for item in qbit.list_torrents()}
        except (requests.RequestException, RuntimeError):
            log.exception('qBittorrent unavailable, preserving queue')
            return
        budget = [None]
        if any(job['status'] in ('queued_space','metadata') for job in jobs):
            try:
                budget[0] = get_available_download_bytes(torrents=torrents.values())['available']
            except OSError:
                log.exception('Download disk unavailable')
        for job in jobs:
            jid = job['id']
            torrent = torrents.get(job['torrent_hash'])
            if job['status'] == 'waiting_files' and torrent and torrent['state'].lower().startswith(('paused', 'stopped')):
                continue
            try:
                db.claim_job(jid, job['status'], 'checking')
                process_job(job, torrent, budget)
            except db.JobConflict:
                continue
            except MediaSpaceError as exc:
                db.set_job_status_by_id(jid, 'queued_media', str(exc))
            except requests.RequestException as exc:
                db.retry_transient(job, str(exc))
            except Exception as exc:
                log.exception('Auto import failed: %s', jid)
                db.set_job_status_by_id(jid, 'error', str(exc))
    finally:
        _tick.release()


def start_watcher():
    if not scheduler.running:
        scheduler.add_job(run_auto_import_once, 'interval', seconds=AUTO_IMPORT_INTERVAL_SECONDS,
                          id='auto_import_watcher', replace_existing=True, max_instances=1)
        scheduler.start()
