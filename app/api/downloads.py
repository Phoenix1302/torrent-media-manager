import asyncio
import base64
import re
from pathlib import Path
from urllib.parse import parse_qs, unquote_plus, urlparse

from fastapi import APIRouter, BackgroundTasks, File, Form, Request, UploadFile
from guessit import guessit

import config
import watcher
from media_scan import season_number, parse_episode_number_from_filename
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
from title_cleaner import (
    clean_release_title,
    extract_title_candidates,
    recommend_media_type,
)
from tmdb import search_tmdb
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

    result["season"] = season_number(text)
    result["episode"] = parse_episode_number_from_filename(Path(text + ".mkv"))
    if result["season"] is not None:
        result["season_pack"] = result["episode"] is None
        result["start_episode"] = result["episode"] or 1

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


@router.get("/clean-title")
def clean_title(title: str, category: str = ""):
    return {
        "status": "ok",
        "cleaned_title": clean_release_title(title),
        "category_type": normalize_media_type(category, ""),
        "recommended_media_type": recommend_media_type(title).media_type,
    }


@router.post("/analyze")
async def analyze(
    magnet: str = Form(None),
    torrent_file: UploadFile = File(None),
    media_type: str = Form(...),
    manual_query: str = Form(""),
    auto_type: bool = Form(False),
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

    try:
        parsed = await asyncio.to_thread(guessit, raw_name) if raw_name else {}
    except Exception:
        parsed = {}

    candidates = extract_title_candidates(raw_name)
    rec = recommend_media_type(raw_name, candidates)
    recommended_media_type = rec.media_type
    rec_reason = rec.reason
    if auto_type:
        media_type = rec.media_type

    try:
        query = await asyncio.to_thread(get_tmdb_query, raw_name, manual_query)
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
    tmdb_state = "ok"

    try:
        try:
            results = await search_tmdb(str(query), tmdb_type, candidates=candidates)
        except TypeError:
            results = await search_tmdb(str(query), tmdb_type)

        if not results:
            tmdb_state = "empty" if config.TMDB_API_KEY else "disabled"
            from config import TMDB_API_KEY

            if not TMDB_API_KEY:
                tmdb_warning = (
                    "TMDB_API_KEY не задан в .env. Релиз можно добавить с ручным указанием названия."
                )
            elif query:
                tmdb_warning = f"В TMDB ничего не найдено по запросу: '{query}'"
    except Exception as exc:
        tmdb_state = "unavailable"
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
        "tmdb_state": tmdb_state,
        "recommended_media_type": recommended_media_type,
        "recommendation_reason": rec_reason,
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
    season: int = Form(1),
    episode: int = Form(1),
    episode_title: str = Form(""),
    season_pack: bool = Form(False),
    start_episode: int = Form(1),
    review_required: bool = Form(False),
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
    if get_torrent_by_hash(key):
        return failure("Раздача уже есть в qBittorrent. Создайте задачу из списка раздач.", 409)
    job = dict(
        torrent_hash=key,
        media_type=media_type,
        title=title.strip() or label,
        plex_title=label,
        year=year.strip(),
        season=season,
        episode=episode,
        episode_title=episode_title.strip(),
        season_pack=season_pack,
        start_episode=start_episode,
        file_selection_required=selective,
        review_required=review_required,
    )
    state = ("waiting_files" if selective else "queued_space") if torrent_file else "metadata"
    jid = upsert_job(**job, initial_status="adding", resume_status=state)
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
    set_job_status_by_id(jid, state)
    background_tasks.add_task(watcher.run_auto_import_once)
    return {"status": "waiting_files" if selective else "added", "state": state, "qbit": result, "job": job}
