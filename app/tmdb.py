import asyncio
import re
import time
from collections import OrderedDict
from threading import Lock

import httpx

import config

# Fallback reference
TMDB_API_KEY = getattr(config, "TMDB_API_KEY", "")


TMDB_BASE = "https://api.themoviedb.org/3"
TMDB_IMAGE_BASE = "https://image.tmdb.org/t/p/w342"
_cache = OrderedDict()
_lock = Lock()


async def _execute_single_tmdb_search(query: str, media_type: str, year='') -> list[dict]:
    """Executes a single TMDB search request for one query string."""
    api_key = getattr(config, "TMDB_API_KEY", "") or TMDB_API_KEY
    if not api_key:
        return []

    clean_query = str(query).strip() if query else ""
    if not clean_query:
        return []
    key = (media_type, clean_query.casefold(), year)
    with _lock:
        cached = _cache.get(key)
        if cached and cached[0] > time.monotonic():
            return cached[1]

    if media_type == "movie":
        endpoint = "/search/movie"
    else:
        endpoint = "/search/tv"

    params = {
        "api_key": api_key,
        "query": clean_query,
        "language": "ru-RU",
        "include_adult": "false",
    }

    if year and media_type == 'movie':
        params['primary_release_year'] = year
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.get(TMDB_BASE + endpoint, params=params)
            if response.status_code != 200:
                raise RuntimeError(f"TMDB HTTP {response.status_code}")
            data = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise RuntimeError("Сервис TMDB временно недоступен") from exc

    results = []

    for item in data.get("results", []):
        title = item.get("title") or item.get("name") or ""
        original_title = item.get("original_title") or item.get("original_name") or ""
        date = item.get("release_date") or item.get("first_air_date") or ""
        year = date[:4] if date else ""

        poster_path = item.get("poster_path")
        poster_url = TMDB_IMAGE_BASE + poster_path if poster_path else ""

        results.append(
            {
                "id": item.get("id"),
                "title": title,
                "original_title": original_title,
                "year": year,
                "overview": item.get("overview") or "",
                "poster_url": poster_url,
                "media_type": media_type,
                "animation": 16 in (item.get('genre_ids') or []),
                "japanese": item.get('original_language') == 'ja' or 'JP' in (item.get('origin_country') or []),
                "source": "tmdb",
                "vote_average": item.get("vote_average"),
            }
        )

    with _lock:
        _cache[key] = (time.monotonic() + 600, results)
        _cache.move_to_end(key)
        if len(_cache) > 256:
            _cache.popitem(last=False)
    return results


def normalized(text):
    return re.sub(r'[\W_]', '', (text or '').casefold().replace('ё', 'е'))


async def ranked_search(search, queries, layout, year, both):
    """Keep useful results when only one endpoint fails; don't auto-pick tied titles."""
    kinds = [layout]
    if both:
        kinds.append('movie' if layout == 'tv' else 'tv')
    names = {normalized(q) for q in queries if q}
    names.discard('')

    async def lookup(kind):
        found = {}
        for q in queries[:3]:
            rows = []
            if kind == 'movie' and year and search is search_tmdb and config.TMDB_API_KEY:
                rows = await _execute_single_tmdb_search(q, kind, year)
            if not any(normalized(row.get(k)) in names and row.get('year') == year
                       for row in rows for k in ('title', 'original_title')):
                rows = rows + await search(q, kind)
            for row in rows:
                exact = any(normalized(row.get(k)) in names for k in ('title', 'original_title'))
                same_year = bool(year and row.get('year') == year)
                score = 4 * exact + 2 * same_year + (kind == layout)
                item = dict(row, media_type=kind, exact=exact, same_year=same_year, score=score)
                if item['id'] not in found or found[item['id']]['score'] < score:
                    found[item['id']] = item
            if any(x['exact'] and (not year or x['same_year']) for x in found.values()):
                break
        return list(found.values())

    pages = await asyncio.gather(*(lookup(kind) for kind in kinds), return_exceptions=True)
    failures = [page for page in pages if isinstance(page, Exception)]
    rows = [item for page in pages if isinstance(page, list) for item in page]
    if failures and not rows:
        raise failures[0]
    rows.sort(key=lambda item: item['score'], reverse=True)
    matched = [item for item in rows if item['exact'] and item['same_year']]
    best = matched[0] if len(matched) == 1 and not failures else None
    return rows[:24], best, bool(failures)


async def search_tmdb(
    query: str | list[str],
    media_type: str,
    candidates: list[str] | None = None,
) -> list[dict]:
    """Searches TMDB with multi-candidate search fallback.

    If searching primary cleaned title yields 0 results, tries secondary candidate
    (e.g. English title) before giving up.
    """
    if not (getattr(config, "TMDB_API_KEY", "") or TMDB_API_KEY):
        return []

    queries_to_try: list[str] = []

    if isinstance(query, (list, tuple)):
        for q in query:
            clean_q = str(q).strip()
            if clean_q and clean_q not in queries_to_try:
                queries_to_try.append(clean_q)
    elif query:
        clean_q = str(query).strip()
        if clean_q and clean_q not in queries_to_try:
            queries_to_try.append(clean_q)

    if candidates:
        for c in candidates:
            clean_c = str(c).strip()
            if clean_c and clean_c not in queries_to_try:
                queries_to_try.append(clean_c)

    if not queries_to_try:
        return []

    for q in queries_to_try:
        results = await _execute_single_tmdb_search(q, media_type)
        if results:
            return results

    return []
