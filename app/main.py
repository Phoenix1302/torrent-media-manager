import asyncio
from contextlib import asynccontextmanager
import json
import os
import re
import shutil
import time
import base64
import threading
import requests
import watcher
import database as db
from fastapi.responses import JSONResponse, HTMLResponse
from pathlib import Path
from urllib.parse import parse_qs, unquote_plus, urlparse

from fastapi import APIRouter, BackgroundTasks, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from guessit import guessit

from config import APP_VERSION, UMASK
from database import (
    delete_job,
    get_job_by_id,
    init_db,
    list_history,
    list_jobs,
    set_file_selection_result,
    set_job_status_by_id,
    update_mux_selection,
    upsert_job,
)
from importer import import_from_path, import_from_staging_result
from muxer import get_mux_progress, progress_tracker, run_mux_job_async
from qbit import (
    add_magnet,
    get_torrent_by_hash,
    add_torrent_file,
    delete_torrent,
    list_torrent_files_no_pause as list_torrent_files,
    list_torrents,
    select_torrent_files,
)
from tmdb import search_tmdb
from title_cleaner import (
    clean_release_title,
    extract_title_candidates,
    recommend_media_type,
)
from torrent_parser import parse_torrent_bytes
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
downloads = APIRouter(prefix='/api')
mux = APIRouter(prefix='/api/jobs')
mux_tasks = {}


def failure(message, code=422):
    return JSONResponse({'status': 'error', 'message': str(message)}, status_code=code)


@app.exception_handler(db.JobConflict)
async def conflict(request, exc):
    return failure(exc, 409)


@app.exception_handler(requests.RequestException)
async def unavailable(request, exc):
    return failure('qBittorrent недоступен', 503)


app.mount("/static", StaticFiles(directory="static"), name="static")


def extract_info_hash_from_magnet(magnet: str) -> str:
    if not magnet or urlparse(magnet).scheme != "magnet":
        return ""
    for xt in parse_qs(urlparse(magnet).query).get('xt', []):
        if not xt.lower().startswith('urn:btih:'):
            continue
        token = xt.lower().removeprefix('urn:btih:')
        if re.fullmatch('[0-9a-f]{40}', token):
            return token
        if re.fullmatch('[a-z2-7]{32}', token):
            return base64.b32decode(token.upper()).hex()
    return ''


def extract_name_from_magnet(magnet: str) -> str:
    try:
        parsed = urlparse(magnet)
        params = parse_qs(parsed.query)
        dn = params.get("dn", [""])[0]

        if dn:
            value = dn

            for _ in range(3):
                decoded = unquote_plus(value)
                if decoded == value:
                    break
                value = decoded

            return value.strip()
    except Exception:
        pass

    return magnet.strip()




def parse_season_episode(raw_name: str) -> dict:
    text = raw_name.strip()
    low = text.lower()

    result = {
        "season": None,
        "episode": None,
        "start_episode": None,
        "end_episode": None,
        "season_pack": False,
    }

    match = re.search(
        r"\bS(?P<season>\d{1,2})\s*E(?P<episode>\d{1,3})(?:\s*[-–]\s*(?:E)?(?P<end_episode>\d{1,3}))?",
        text,
        re.IGNORECASE,
    )
    if match:
        season = int(match.group("season"))
        episode = int(match.group("episode"))
        end_episode = match.group("end_episode")

        result["season"] = season
        result["episode"] = episode
        result["start_episode"] = episode

        if end_episode:
            result["end_episode"] = int(end_episode)
            result["season_pack"] = True

        return result

    match = re.search(r"\bS(?P<season>\d{1,2})\b", text, re.IGNORECASE)
    if match:
        result["season"] = int(match.group("season"))
        result["season_pack"] = True
        result["start_episode"] = 1
        return result

    match = re.search(r"\bseason\s*(?P<season>\d{1,2})\b", low, re.IGNORECASE)
    if match:
        result["season"] = int(match.group("season"))
        result["season_pack"] = True
        result["start_episode"] = 1
        return result

    match = re.search(r"\bсезон\s*:?\s*(?P<season>\d{1,2})\b", low, re.IGNORECASE)
    if match:
        result["season"] = int(match.group("season"))
        result["season_pack"] = True
        result["start_episode"] = 1
        return result

    match = re.search(r"\b(?P<season>\d{1,2})\s*сезон\b", low, re.IGNORECASE)
    if match:
        result["season"] = int(match.group("season"))
        result["season_pack"] = True
        result["start_episode"] = 1
        return result

    match = re.search(
        r"(?:серии|серия|episodes?)\s*:?\s*(?P<start>\d{1,3})\s*[-–]\s*(?P<end>\d{1,3})",
        low,
        re.IGNORECASE,
    )
    if match:
        result["episode"] = int(match.group("start"))
        result["start_episode"] = int(match.group("start"))
        result["end_episode"] = int(match.group("end"))
        result["season_pack"] = True

    match = re.search(
        r"\b(?P<start>\d{1,3})\s*[-–]\s*(?P<end>\d{1,3})\s*(?:серии|серия|episodes?)\b",
        low,
        re.IGNORECASE,
    )
    if match:
        result["episode"] = int(match.group("start"))
        result["start_episode"] = int(match.group("start"))
        result["end_episode"] = int(match.group("end"))
        result["season_pack"] = True

    return result


def get_tmdb_query(raw_name: str, manual_query: str = "") -> str:
    if manual_query.strip():
        return manual_query.strip()

    cleaned = clean_release_title(raw_name)

    try:
        parsed = guessit(raw_name)
        guessed = parsed.get("title")

        if guessed:
            guessed_str = str(guessed).strip()

            bad_fragments = [
                "боевик",
                "комедия",
                "драма",
                "приключения",
                "ужасы",
                "триллер",
                "сша",
                "великобритания",
                "франция",
                "германия",
            ]

            if len(guessed_str) >= 3 and not any(x in guessed_str.lower() for x in bad_fragments):
                if cleaned and len(cleaned) >= 3:
                    return cleaned

                return guessed_str
    except Exception:
        pass

    return cleaned


def normalize_media_type(media_type: str, fallback="movie") -> str:
    if not media_type:
        return fallback
    cleaned = str(media_type).strip().lower()
    category_to_type = {
        "films": "movie",
        "film": "movie",
        "movie": "movie",
        "movies": "movie",
        "кино": "movie",
        "фильм": "movie",
        "фильмы": "movie",

        "serials": "tv",
        "serial": "tv",
        "tv": "tv",
        "series": "tv",
        "шоу": "tv",
        "сериал": "tv",
        "сериалы": "tv",

        "anime": "anime",
        "аниме": "anime",

        "mults": "cartoon",
        "mult": "cartoon",
        "cartoon": "cartoon",
        "cartoons": "cartoon",
        "animation": "cartoon",
        "мультфильм": "cartoon",
        "мультфильмы": "cartoon",
        "мультики": "cartoon",
        "мульт": "cartoon",
    }
    return category_to_type.get(cleaned, fallback)


def parse_selected_tracks_json(value: str):
    if not value.strip():
        return {
            "audio": [],
            "subtitles": [],
        }

    data = json.loads(value)
    if not isinstance(data, dict):
        raise ValueError('Ожидался объект с настройками дорожек')

    if "audio" not in data:
        data["audio"] = []

    if "subtitles" not in data:
        data["subtitles"] = []

    return data


def parse_selected_file_ids(value: str):
    if not value.strip():
        return []

    try:
        parsed = json.loads(value)
    except Exception:
        parsed = [
            int(item.strip()) if item.strip().isdigit() else None
            for item in value.split(",")
            if item.strip()
        ]

    if not isinstance(parsed, list):
        return []

    if any(type(item) is not int or item < 0 for item in parsed):
        return []
    return sorted(set(parsed))


def get_category_for_media_type(media_type: str):
    category_map = {
        "movie": "films",
        "tv": "serials",
        "anime": "anime",
        "cartoon": "mults",
    }

    return category_map.get(media_type, "media")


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
    explicit_path = (
        os.environ.get("MAIN_DATA_DISK_PATH")
        or os.environ.get("MAIN_DATA_PATH")
        or ""
    ).strip()

    if explicit_path:
        return explicit_path

    staging_path = os.environ.get("STAGING_PATH", "/mnt/main_data/Media/InComplete").strip()

    if staging_path:
        path = Path(staging_path)

        if path.name.lower() == "incomplete":
            return str(path.parent)

        return str(path)

    return "/mnt/main_data/Media"


@app.get("/")
def index():
    return HTMLResponse(Path('static/index.html').read_text(encoding='utf-8').replace('__VERSION__', APP_VERSION))


@app.get("/api/health")
def health():
    return {
        "status": "ok",
        "app": "torrent-media-manager",
        "version": APP_VERSION,
    }


@app.get("/api/disk")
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

    except Exception as exc:
        return {
            "status": "error",
            "path": path,
            "message": str(exc),
        }




@downloads.get('/clean-title')
def clean_title(title: str):
    return {'status': 'ok', 'cleaned_title': clean_release_title(title),
            'recommended_media_type': recommend_media_type(title).media_type}


@downloads.post('/analyze')
async def analyze(
    magnet: str = Form(None),
    torrent_file: UploadFile = File(None),
    media_type: str = Form(...),
    manual_query: str = Form(""),
    auto_type: bool = Form(False),
):
    has_file = torrent_file is not None and bool(getattr(torrent_file, "filename", None))
    has_magnet = bool(magnet and magnet.strip())

    if (has_file and has_magnet) or (not has_file and not has_magnet):
        return failure("Either magnet or torrent_file must be provided, but not both")

    media_type = normalize_media_type(media_type)

    if has_file:
        file_bytes = await torrent_file.read()
        if not file_bytes:
            return failure("Uploaded .torrent file is empty")
        try:
            parsed_torrent = parse_torrent_bytes(file_bytes)
        except Exception as exc:
            return failure(f"Failed to parse .torrent file: {exc}")
        raw_name = parsed_torrent.get("name") or ""
        info_hash = parsed_torrent.get("info_hash") or ""
    else:
        raw_name = extract_name_from_magnet(magnet)
        info_hash = extract_info_hash_from_magnet(magnet)

    try:
        parsed = guessit(raw_name) if raw_name else {}
    except Exception:
        parsed = {}

    candidates = extract_title_candidates(raw_name)
    rec = recommend_media_type(raw_name, candidates)
    recommended_media_type = rec.category
    rec_reason = rec.reason
    if auto_type:
        media_type = rec.media_type

    try:
        query = get_tmdb_query(raw_name, manual_query)
    except Exception:
        query = manual_query or (candidates.primary if candidates else raw_name) or ""

    try:
        season_info = parse_season_episode(raw_name) if raw_name else {}
    except Exception:
        season_info = {}

    if media_type in {"movie", "cartoon"}:
        tmdb_type = "movie"
    else:
        tmdb_type = "tv"

    results = []
    tmdb_warning = ""

    try:
        try:
            results = await search_tmdb(str(query), tmdb_type, candidates=candidates)
        except TypeError:
            results = await search_tmdb(str(query), tmdb_type)

        if not results:
            from config import TMDB_API_KEY
            if not TMDB_API_KEY:
                tmdb_warning = "TMDB_API_KEY не задан в .env. Релиз можно добавить с ручным указанием названия."
            elif query:
                tmdb_warning = f"В TMDB ничего не найдено по запросу: '{query}'"
    except Exception as exc:
        tmdb_warning = f"Ошибка связи с TMDB: {exc}"

    return {
        "status": "ok",
        "raw_name": raw_name,
        "cleaned_query": query,
        "parsed": parsed,
        "season_info": season_info,
        "query": query,
        "media_type": media_type,
        "tmdb_type": tmdb_type,
        "results": results,
        "info_hash": info_hash,
        "tmdb_warning": tmdb_warning,
        "recommended_media_type": recommended_media_type,
        "recommendation_reason": rec_reason,
        "title_candidates": candidates,
    }


@downloads.post('/add')
@downloads.post('/add-selective')
def add(
    request: Request, background_tasks: BackgroundTasks,
    magnet: str = Form(''), torrent_file: UploadFile = File(None),
    media_type: str = Form(...), title: str = Form(''), plex_title: str = Form(''),
    year: str = Form(''), season: int = Form(1), episode: int = Form(1),
    episode_title: str = Form(''), season_pack: bool = Form(False), start_episode: int = Form(1),
):
    selective = request.url.path.endswith('/add-selective')
    if bool(torrent_file and torrent_file.filename) == bool(magnet.strip()):
        return failure('Either magnet or torrent_file must be provided, but not both')
    media_type = normalize_media_type(media_type)
    category = get_category_for_media_type(media_type)
    if torrent_file:
        data = torrent_file.file.read()
        try:
            parsed = parse_torrent_bytes(data)
        except Exception as exc:
            return failure(f'Failed to parse .torrent file: {exc}')
        key = parsed['info_hash']
        name = parsed['name']
    else:
        key = extract_info_hash_from_magnet(magnet)
        if not key:
            return failure('Для magnet нужен BTIH (hex или base32)')
        name = extract_name_from_magnet(magnet)
    label = plex_title.strip() or title.strip() or clean_release_title(name)
    if get_torrent_by_hash(key):
        return failure('Раздача уже есть в qBittorrent. Создайте задачу из списка раздач.', 409)
    job = dict(torrent_hash=key, media_type=media_type, title=title.strip() or label,
               plex_title=label, year=year.strip(), season=season, episode=episode,
               episode_title=episode_title.strip(), season_pack=season_pack,
               start_episode=start_episode, file_selection_required=selective)
    jid = upsert_job(**job, initial_status='adding')
    try:
        if torrent_file:
            result = add_torrent_file(file_bytes=data, filename=torrent_file.filename,
                                      category=category, stopped=True)
        else:
            result = add_magnet(magnet, category)
    except Exception as exc:
        set_job_status_by_id(jid, 'error', str(exc))
        return failure(exc, 503)
    state = ('waiting_files' if selective else 'queued_space') if torrent_file else 'metadata'
    set_job_status_by_id(jid, state)
    background_tasks.add_task(watcher.run_auto_import_once)
    return {'status': 'waiting_files' if selective else 'added', 'state': state, 'qbit': result, 'job': job}


@app.get("/api/torrents")
def torrents():
    return {
        "status": "ok",
        "items": list_torrents(),
    }


@app.get("/api/torrents/{torrent_hash}/files")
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


@app.delete("/api/torrents/{torrent_hash}")
def delete_qbit_torrent(
    torrent_hash: str,
    delete_files: bool = False,
):
    if db.get_job_by_hash(torrent_hash):
        return failure('Сначала завершите или удалите задачу импорта', 409)
    result = delete_torrent(
        torrent_hash=torrent_hash,
        delete_files=delete_files,
    )

    return {
        "status": "ok",
        "result": result,
    }


@app.get("/api/jobs")
def jobs():
    return {
        "status": "ok",
        "items": list_jobs(),
    }


@app.post("/api/jobs/trigger-check")
def trigger_jobs_check(background_tasks: BackgroundTasks):
    from watcher import run_auto_import_once
    background_tasks.add_task(run_auto_import_once)
    return {
        "status": "ok",
        "message": "Auto-import check triggered in background",
    }


@app.get("/api/history")
def history(limit: int = 50):
    items = list_history(limit=limit)
    return {
        "status": "ok",
        "items": items,
        "count": len(items),
    }


_snapshot_lock = threading.Lock()
_snapshot = {}
_snapshot_time = 0.0


def event_snapshot():
    global _snapshot_time, _snapshot
    with _snapshot_lock:
        if time.monotonic() - _snapshot_time < 1 and _snapshot:
            return _snapshot
        state = {'type': 'tick', 'active_mux': progress_tracker.get_all_active(), 'disk': disk()}
        for name, load in [('torrents', list_torrents), ('jobs', list_jobs)]:
            try:
                state[name] = load()
                state[name + '_updated'] = time.time()
            except Exception:
                state[name] = None
                state[name + '_updated'] = _snapshot.get(name + '_updated')
        _snapshot = state
        _snapshot_time = time.monotonic()
        return state


@app.get('/api/events')
async def sse_events(request: Request, once: bool = False):
    async def stream():
        while not await request.is_disconnected():
            payload = await asyncio.to_thread(event_snapshot)
            yield f'data: {json.dumps(payload, ensure_ascii=False)}\n\n'
            if once:
                return
            await asyncio.sleep(1)
    return StreamingResponse(stream(), media_type='text/event-stream',
                             headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'})


@app.post("/api/jobs")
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
):
    if media_type == 'auto':
        torrent = get_torrent_by_hash(torrent_hash) or {}
        category = torrent.get('category')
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
    )

    return {
        "status": "ok",
        "message": "Import job saved",
        "torrent_hash": torrent_hash,
    }


@app.delete("/api/jobs/{job_id}")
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


@app.post('/api/jobs/{job_id}/select-files')
def select_files_for_job(job_id: int, background_tasks: BackgroundTasks,
                         selected_file_ids_json: str = Form(...)):
    job = get_job_by_id(job_id)
    if not job:
        return failure('Job not found', 404)
    ids = parse_selected_file_ids(selected_file_ids_json)
    if not ids:
        return failure('No selected files')
    db.claim_job(job_id, 'waiting_files', 'selecting')
    try:
        confirmed = select_torrent_files(job['torrent_hash'], ids)
        set_file_selection_result(job_id, confirmed, 'queued_space')
    except Exception as exc:
        set_job_status_by_id(job_id, 'waiting_files', str(exc))
        return failure(exc, 422 if isinstance(exc, ValueError) else 503)
    background_tasks.add_task(watcher.run_auto_import_once)
    return {'status': 'queued_space', 'selected_file_ids': confirmed, 'job_id': job_id}


@mux.get("/{job_id}/tracks")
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
        return failure('Job not found', 404)
    expected = 'mux_review' if confirm else 'needs_mux'
    if not job.get('staging_path'):
        return failure('Job has no staging_path', 409)
    db.claim_job(job_id, expected, 'importing')
    try:
        stage = job['staging_path']
        if confirm:
            result = import_from_staging_result(staging_path=stage, **watcher.import_args(job))
        else:
            result = import_from_path(source_path=stage, **watcher.import_args(job))
        watcher.finish_import(job, result, 'confirm_mux' if confirm else 'skip_mux', stage)
        return {'status': 'ok', 'result': result}
    except Exception as exc:
        set_job_status_by_id(job_id, expected, str(exc))
        return failure(exc, 409)


@mux.post('/{job_id}/skip-mux')
def skip_mux_and_import(job_id: int):
    return import_mux(job_id, False)


@mux.post('/{job_id}/confirm-mux')
def confirm_mux(job_id: int):
    return import_mux(job_id, True)


@mux.post('/{job_id}/cancel-mux')
async def cancel_mux(job_id: int):
    task = mux_tasks.get(job_id)
    if not task or task.done():
        return failure('Нет активной склейки', 409)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    if task.cancelled():
        # Cancellation before the coroutine's first instruction skips its finally block.
        db.claim_job(job_id, 'muxing', 'needs_mux')
    return {'status': 'ok'}


@mux.post('/{job_id}/start-mux')
async def start_mux(job_id: int, selected_tracks_json: str = Form(...)):
    job = await asyncio.to_thread(get_job_by_id, job_id)
    if not job:
        return failure('Job not found', 404)
    if not job.get('staging_path'):
        return failure('Job has no staging_path', 409)
    try:
        tracks = parse_selected_tracks_json(selected_tracks_json)
    except (ValueError, TypeError) as exc:
        return failure(exc)
    await asyncio.to_thread(db.claim_job, job_id, 'needs_mux', 'muxing')
    try:
        update_mux_selection(job_id=job_id, status='muxing', selected_tracks=tracks)
        task = asyncio.create_task(run_mux_job_async(job_id=job_id, staging_path=job['staging_path'],
                                                     selected_tracks=tracks))
        mux_tasks[job_id] = task
        task.add_done_callback(lambda done: mux_tasks.pop(job_id, None))
    except Exception as exc:
        set_job_status_by_id(job_id, 'needs_mux', str(exc))
        return failure(exc, 503)
    return {'status': 'started', 'message': 'Muxing started in background', 'job_id': job_id}


@mux.get("/{job_id}/mux-progress")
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


app.include_router(downloads)
app.include_router(mux)
