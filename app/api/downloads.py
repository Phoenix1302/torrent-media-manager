import asyncio
import base64
import re
from urllib.parse import parse_qs, unquote_plus, urlparse

from fastapi import APIRouter, BackgroundTasks, File, Form, Request, UploadFile

import config
from contextlib import closing
import database as db
from services.years import job_dates, valid_year
import watcher
from services.recognition import recognize, episode_info
from services.categories import media_format as resolve_format
from qbit import list_torrent_files_no_pause
from api.common import failure
from database import (
    set_job_status_by_id,
    upsert_job,
)
from qbit import (
    add_magnet,
    add_torrent_file,
    get_torrent_by_hash,
)
from services.categories import get_category_for_media_type, normalize_media_type
from title_cleaner import clean_release_title
from tmdb import search_tmdb, ranked_search
from torrent_parser import parse_torrent_bytes

router = APIRouter()


def extract_info_hash_from_magnet(magnet: str) -> str:
    if not magnet or urlparse(magnet).scheme != "magnet":
        return ""
    hashes = set()
    for xt in parse_qs(urlparse(magnet).query).get("xt", []):
        if not xt.lower().startswith("urn:btih:"):
            continue
        token = xt.lower().removeprefix("urn:btih:")
        if re.fullmatch("[0-9a-f]{40}", token):
            hashes.add(token)
        if re.fullmatch("[a-z2-7]{32}", token):
            hashes.add(base64.b32decode(token.upper()).hex())
    return hashes.pop() if len(hashes) == 1 else ""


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

    return ''


def parse_season_episode(raw_name: str) -> dict:
    return episode_info(raw_name)


def get_tmdb_query(raw_name: str, manual_query: str = "") -> str:
    return manual_query.strip() or clean_release_title(raw_name)


@router.get("/clean-title")
def clean_title(title: str, category: str = "", torrent_hash: str = ''):
    files = list_torrent_files_no_pause(torrent_hash) if torrent_hash else []
    result = recognize(title, [f for f in files if f.get('selected', True)])
    return {
        **result,
        "status": "ok",
        "category_type": normalize_media_type(category, ""),
        "recommended_media_type": result['media_type'],
    }


@router.post("/analyze")
async def analyze(
    magnet: str = Form(None),
    torrent_file: UploadFile = File(None),
    media_type: str = Form(...),
    manual_query: str = Form(""),
    auto_type: bool = Form(False),
    media_format: str = Form('', pattern='^(movie|tv)?$'),
):
    has_file = torrent_file is not None and bool(getattr(torrent_file, "filename", None))
    has_magnet = bool(magnet and magnet.strip())

    if (has_file and has_magnet) or (not has_file and not has_magnet and not manual_query.strip()):
        return failure("Either magnet or torrent_file must be provided, but not both")

    media_type = normalize_media_type(media_type)

    if has_file:
        file_bytes = await torrent_file.read()
        if not file_bytes:
            return failure("Uploaded .torrent file is empty")
        try:
            parsed_torrent = await asyncio.to_thread(parse_torrent_bytes, file_bytes)
        except Exception as exc:
            return failure(f"Failed to parse .torrent file: {exc}")
        raw_name = parsed_torrent.get("name") or ""
        info_hash = parsed_torrent.get("info_hash") or ""
    elif has_magnet:
        raw_name = extract_name_from_magnet(magnet)
        info_hash = extract_info_hash_from_magnet(magnet)
    else:
        raw_name = manual_query.strip()
        info_hash = ""

    recognition = await asyncio.to_thread(recognize, raw_name, parsed_torrent['files'] if has_file else [])
    candidates = recognition['title_candidates']
    recommended_media_type = recognition['media_type']
    if auto_type:
        media_type = recommended_media_type
    if manual_query.strip():
        manual = recognition if not (has_magnet or has_file) else await asyncio.to_thread(recognize, manual_query.strip())
        candidates = manual['title_candidates']
        recognition['year'] = manual['year']
        recognition['year_source'] = 'query'
        recognition['year_confidence'] = manual['year_confidence']
        if manual is not recognition:
            recognition['season_year'] = manual['season_year']
            recognition['edition_year'] = manual['edition_year']
        recognition['reasons'] = [reason for reason in recognition['reasons'] if not reason.startswith('год ')]
    query = candidates.primary
    queries = [name for name in candidates if name]
    tmdb_type = resolve_format(media_type, media_format or recognition['media_format'])
    flexible = auto_type or media_type in ('anime', 'cartoon')
    both = flexible and not media_format and (recognition['confidence'] != 'high' or tmdb_type == 'movie')

    results = []
    best = None
    tmdb_warning = ""
    tmdb_state = "ok"

    try:
        results, best, partial = await ranked_search(search_tmdb, queries, tmdb_type, recognition['year'], both)
        exact = [row for row in results if row['exact']]
        if not partial and not best and len(exact) == 1 and exact[0]['media_type'] == tmdb_type:
            candidate = exact[0]
            premiere = candidate.get('year', '')
            if valid_year(premiere) and not recognition['year']:
                best = candidate
            elif premiere and recognition['year'] and premiere != recognition['year']:
                recognition.update(conflict=True, confidence='low', year_confidence='low')
                recognition['reasons'].append(f'год TMDB {premiere} отличается от года раздачи')
        if partial:
            tmdb_warning = 'TMDB: доступна только часть результатов'
        matches = {row['media_type'] for row in results if row['exact'] and
                   (not recognition['year'] or row['same_year'])}
        if len(matches) > 1:
            recognition.update(confidence='low', conflict=True)
            recognition['reasons'].append('TMDB: найдены и фильм, и сериал')
        elif len({row['id'] for row in exact if not recognition['year'] or row['same_year']}) > 1:
            recognition.update(confidence='low', year_confidence='low', conflict=True)
            recognition['reasons'].append('TMDB: несколько совпадений. Выберите карточку вручную.')
        if best and not recognition['conflict']:
            previous = await asyncio.to_thread(db.confirmed_year, best['id'], best['media_type'])
            recognition.update(year=previous or best['year'], year_source='history' if previous else 'tmdb',
                               year_confidence='high')
            if previous and previous != best['year']:
                recognition['reasons'].append(f"история: {previous}, TMDB: {best['year']}; проверьте год")
                recognition.update(year_confidence='low', conflict=True)
            if recognition['season_year'] and recognition['season_year'] != recognition['year']:
                recognition['reasons'].append('для папки сериала выбран год премьеры')
            tmdb_type = best['media_type']
            if recommended_media_type in ('movie', 'tv'):
                recommended_media_type = tmdb_type
                if best.get('animation'):
                    recommended_media_type = 'anime' if best.get('japanese') else 'cartoon'
            if auto_type:
                media_type = recommended_media_type
            recognition['confidence'] = 'low' if recognition['conflict'] else 'high'
            recognition['reasons'].append('TMDB: найдено совпадение')

        if not queries:
            tmdb_state = 'empty'
            tmdb_warning = 'В magnet нет названия. Введите его для поиска.'
        elif not results:
            tmdb_state = "empty" if config.TMDB_API_KEY else "disabled"
            from config import TMDB_API_KEY

            if not TMDB_API_KEY:
                tmdb_warning = (
                    "TMDB_API_KEY не задан в .env. Релиз можно добавить с ручным указанием названия."
                )
            elif query:
                tmdb_warning = f"В TMDB ничего не найдено по запросу: '{query}'"
    except Exception as exc:
        best = None
        tmdb_state = "unavailable"
        tmdb_warning = f"Ошибка связи с TMDB: {exc}"

    return {
        "status": "ok",
        "raw_name": raw_name,
        "cleaned_query": query,
        "parsed": recognition['parsed'],
        "season_info": recognition['season_info'],
        "year": recognition['year'],
        'year_source': recognition['year_source'],
        'year_confidence': recognition['year_confidence'],
        'season_year': recognition['season_year'],
        'edition_year': recognition['edition_year'],
        'tmdb_id': best['id'] if best and not recognition['conflict'] else 0,
        "confidence": recognition['confidence'],
        "conflict": recognition['conflict'],
        "video_count": recognition['video_count'],
        "media_format": tmdb_type,
        "query": query,
        "media_type": media_type,
        "tmdb_type": tmdb_type,
        "results": results,
        "info_hash": info_hash,
        "tmdb_warning": tmdb_warning,
        "tmdb_state": tmdb_state,
        "recommended_media_type": recommended_media_type,
        "recommendation_reason": '; '.join(recognition['reasons']),
        "title_candidates": candidates,
    }


@router.post("/add")
@router.post("/add-selective")
def add(
    request: Request,
    background_tasks: BackgroundTasks,
    magnet: str = Form(""),
    torrent_file: UploadFile = File(None),
    media_type: str = Form(...),
    title: str = Form(""),
    plex_title: str = Form(""),
    year: str = Form(""),
    season: int | None = Form(None, ge=0, le=999),
    episode: int | None = Form(None, ge=0, le=9999),
    episode_title: str = Form(""),
    season_pack: bool = Form(False),
    start_episode: int | None = Form(None, ge=0, le=9999),
    number_locks: int | None = Form(None, ge=0, le=7),
    review_required: bool = Form(False),
    media_format: str = Form('', pattern='^(movie|tv)?$'),
    auto_recognize: bool = Form(False),
    year_source: str = Form(''),
    season_year: str = Form(''),
    edition_year: str = Form(''),
    tmdb_id: int = Form(0),
):
    selective = request.url.path.endswith("/add-selective")
    if bool(torrent_file and torrent_file.filename) == bool(magnet.strip()):
        return failure("Either magnet or torrent_file must be provided, but not both")
    media_type = normalize_media_type(media_type)
    category = get_category_for_media_type(media_type)
    if torrent_file:
        data = torrent_file.file.read()
        try:
            parsed = parse_torrent_bytes(data)
        except Exception as exc:
            return failure(f"Failed to parse .torrent file: {exc}")
        key = parsed["info_hash"]
        name = parsed["name"]
    else:
        key = extract_info_hash_from_magnet(magnet)
        if not key:
            return failure("Для magnet нужен BTIH (hex или base32)")
        name = extract_name_from_magnet(magnet)
    label = plex_title.strip() or title.strip() or clean_release_title(name)
    try:
        dates = job_dates(recognize(name, parsed['files'] if torrent_file else []), year, year_source,
                          tmdb_id, resolve_format(media_type, media_format), season_year, edition_year)
    except ValueError as exc:
        return failure(exc)
    if get_torrent_by_hash(key):
        return failure("Раздача уже есть в qBittorrent. Создайте задачу из списка раздач.", 409)
    job = dict(
        torrent_hash=key,
        media_type=media_type,
        title=title.strip() or label,
        plex_title=label,
        **dates,
        number_locks=number_locks if number_locks is not None else sum(
            bit for bit, value in ((1, season), (2, episode), (4, start_episode)) if value is not None),
        season=season if season is not None else 1,
        episode=episode if episode is not None else 1,
        episode_title=episode_title.strip(),
        season_pack=season_pack,
        start_episode=start_episode if start_episode is not None else 1,
        file_selection_required=selective,
        review_required=review_required,
        media_format=resolve_format(media_type, media_format),
        auto_recognize=auto_recognize and not torrent_file,
    )
    state = ("waiting_files" if selective else "queued_space") if torrent_file else "metadata"
    pending = (category, magnet.strip(), torrent_file.filename if torrent_file else '', data if torrent_file else None)
    jid = upsert_job(**job, initial_status="adding", resume_status=state, pending_add=pending)
    try:
        if torrent_file:
            result = add_torrent_file(
                file_bytes=data, filename=torrent_file.filename, category=category, stopped=True
            )
        else:
            result = add_magnet(magnet, category)
    except Exception as exc:
        set_job_status_by_id(jid, "error", str(exc))
        return failure(exc, 503)
    complete_add(jid, state)
    background_tasks.add_task(watcher.run_auto_import_once)
    return {"status": "waiting_files" if selective else "added", "state": state, "qbit": result, "job": job}


def complete_add(jid, state):
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE import_jobs SET status=?,error='' WHERE id=? AND status='adding'", (state, jid))
        conn.execute('DELETE FROM pending_add WHERE job_id=?', (jid,))


def retry_add(jid, row):
    job = db.get_job_by_id(jid)
    try:
        if not get_torrent_by_hash(job['torrent_hash']):
            if row['magnet']:
                add_magnet(row['magnet'], row['category'])
            else:
                add_torrent_file(file_bytes=row['payload'], filename=row['filename'], category=row['category'], stopped=True)
        complete_add(jid, job['resume_status'])
    except Exception as exc:
        set_job_status_by_id(jid, 'error', str(exc))
        raise RuntimeError(str(exc)) from exc
