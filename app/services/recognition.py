"""Local release analysis. Library and episodic layout are independent decisions."""

import re
from pathlib import Path

from guessit import guessit

from media_scan import VIDEO_EXTENSIONS, is_extra, parse_episode_number_from_filename, season_number
from title_cleaner import extract_title_candidates, release_year
from services.years import parse_dates, valid_year


def episode_info(name):
    text = name.replace('_', ' ').replace('.', ' ')
    season = season_number(text)
    episode = parse_episode_number_from_filename(Path(text + '.mkv'), allow_numeric=False)
    if season is None and release_year(name) and re.search(r'(?i)\bepisode\s*\d+\b', text):
        episode = None
    end = None
    span = re.search(
        r'(?i)(?:\b(?:s\d{1,2}\s*e|\d{1,2}x|e|ep|episodes?|сери[ияй])\s*:?\s*|\[)'
        r'(\d{1,3})\s*[-–]\s*e?(\d{1,3})\b', text,
    ) or re.search(r'(?i)\b(\d{1,3})\s*[-–]\s*(\d{1,3})\s*(?:сери[ияй]|episodes?|из)\b', text)
    count = re.search(r'\[(\d{1,3})\s*(?:из|/)\s*\d{1,3}', text, re.I)
    if span:
        episode, end = map(int, span.groups())
    elif count and int(count[1]) > 1:
        episode, end = 1, int(count[1])
    pack = end is not None or (season is not None and episode is None)
    return dict(season=season, episode=episode, start_episode=episode if episode is not None else (1 if pack else None),
                end_episode=end, season_pack=pack)


def video_structure(files):
    """Use relative torrent paths only. No filesystem access, including for magnets."""
    videos = []
    for item in files or ():
        path = Path((item.get('path') or item.get('name') or '').replace('\\', '/'))
        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue
        if is_extra(path):
            continue
        videos.append((path, int(item.get('size') or 0)))

    sizes = sorted((size for _, size in videos), reverse=True)
    dominant = len(sizes) == 1 or (len(sizes) > 1 and sizes[0] > 8 * sizes[1])
    numbered = set()
    explicit = False
    parts = False
    video_years = set()
    for path, size in videos:
        if dominant and size < sizes[0]:
            continue
        file_year = release_year(path.stem)
        if file_year:
            video_years.add(file_year)
        if re.search(r'(?i)\b(?:cd|disc|disk|part|часть)\s*\d+\b', str(path).replace('_', ' ')):
            parts = True
        season = season_number(path)
        episode = parse_episode_number_from_filename(path, allow_numeric=False)
        if season is None and release_year(path.stem) and re.search(r'(?i)\bepisode[. ]*\d+\b', path.stem):
            episode = None
        explicit |= season is not None or episode is not None
        if episode is None and (season is not None or re.fullmatch(r'\d{1,3}', path.stem)):
            episode = parse_episode_number_from_filename(path)
        if episode is not None or season is not None:
            numbered.add((season, episode))
    consecutive = any((s, e + 1) in numbered for s, e in numbered if e is not None)
    episodic = explicit or (consecutive and not parts and not dominant)
    return len(videos), dominant, episodic, numbered, video_years


def animation_library(name, candidates):
    text = re.sub(r'[._]+', ' ', name.casefold())
    if re.search(r'\b(?:аниме|anime|anilibria|anidub|shiza(?: project)?|animevost|anistar|yummyanime|'
                 r'sovet romantica|subsplease|horriblesubs|erai-raws|gekijouban|isekai|shounen)\b', text):
        return 'anime', 'тег аниме или группа перевода'
    if getattr(candidates, 'romaji', '') and re.search(r'\b(?:ova|ona|oad|tv|тв)\b|\d\s*из\s*\d', text):
        return 'anime', 'японское название и теги аниме-релиза'
    if re.search(r'\b(?:мультфильм|мультсериал|мультик|анимация|анимационный|мультипликационный|cartoon|'
                 r'pixar|dreamworks animation|looney tunes|смешарики|три богатыря|лунтик|маша и медведь|animation)\b', text):
        return 'cartoon', 'признаки анимации'
    return '', ''


def recognize(name, files=None, candidates=None):
    candidates = candidates or extract_title_candidates(name)
    try:
        parsed = dict(guessit(name)) if name else {}
    except Exception:
        parsed = {}
    info = episode_info(name)
    dates = parse_dates(name)
    year = dates.year
    source = 'release' if year else ''
    count, dominant, file_series, numbered, file_years = video_structure(files)
    if not year and len(file_years) == 1:
        year = next(iter(file_years))
        source = 'file'
    guessed = str(parsed.get('year') or '')
    if not year and not file_years and not dates.edition_year and valid_year(guessed):
        if guessed not in candidates.primary and re.search(rf'\b{guessed}\s*г\.', name):
            year, source = guessed, 'guessit'
    library, animation_reason = animation_library(name, candidates)
    text = name.casefold().replace('_', ' ')
    series = info['season'] is not None or info['episode'] is not None or info['season_pack']
    tv_tag = bool(re.search(r'\b(?:сериал|мультсериал|tv[. ](?:series|show))\b', text))
    film_tag = bool(re.search(r'\b(?:фильм|полнометражный|movie)\b', text))
    reasons = []
    if animation_reason:
        reasons.append(animation_reason)
    if file_series:
        reasons.append('сезон или серии в списке файлов')
        first = min(numbered, key=lambda pair: (pair[0] or 0, pair[1] or 0))
        if first[0] is not None:
            info['season'] = first[0]
        if first[1] is not None:
            info['episode'] = info['start_episode'] = first[1]
        if count > 1:
            info['season_pack'] = True
    elif series or tv_tag:
        reasons.append('разметка сериала в названии')
    if dominant and not file_series:
        reasons.append('один основной видеофайл')
    if year:
        reasons.append('год ' + year)
    if film_tag:
        reasons.append('тег фильма')

    # Don't count the same SxxExx three times. A standalone Episode/Эпизод
    # can be a chapter in a film title; a release group is never a format.
    tv_score = max(100 if file_series else 0, 85 if series else 0, 70 if tv_tag else 0)
    movie_score = (30 if year else 0) + (20 if dominant else 0) + (60 if film_tag else 0)
    if not tv_score:
        if parsed.get('type') == 'episode' and parsed.get('episode') and not year and not film_tag:
            tv_score = 25
            reasons.append('GuessIt: возможная серия')
        elif parsed.get('type') == 'movie':
            movie_score += 15
            reasons.append('GuessIt: фильм')
    if library == 'anime' and not year and not film_tag and not dominant:
        tv_score = max(tv_score, 20)
    conflict = bool(dates.conflict or (film_tag and (file_series or series or tv_tag)) or
                    (count > 1 and not dominant and not file_series and not series))
    if conflict:
        reasons.append('проверьте формат и состав раздачи')
    layout = 'tv' if file_series or series or tv_score > movie_score else 'movie'
    if file_years - {year} and layout == 'movie':
        conflict = True
        reasons.append('расходятся годы раздачи и видео')
    season_year = ''
    marker = re.search(r'(?i)\b(?:s\d{1,2}(?:e\d+)?|\d{1,2}x\d+|(?:season|сезон)\s*:?\s*\d+|\d+\s*сезон)\b',
                       name.replace('_', ' ').replace('.', ' '))
    before_season = marker and source == 'release' and year and year in name[:marker.start()]
    if layout == 'tv' and (info['season'] or 0) > 1 and not dates.interval and year and not before_season:
        season_year, year, source = year, '', ''
        reasons.append('уточните год премьеры сериала')
    confidence = 'low'
    if not conflict:
        if tv_score >= 70 or movie_score >= 60:
            confidence = 'high'
        elif movie_score >= 30:
            confidence = 'medium'
    if not reasons:
        reasons.append('недостаточно признаков для уверенного выбора')
    return dict(media_type=library or layout, media_format=layout, year=year, season_info=info,
                season_year=season_year, edition_year=dates.edition_year, year_source=source,
                year_confidence='high' if year and not conflict else 'low',
                confidence=confidence, conflict=conflict, reasons=reasons, video_count=count,
                parsed=parsed, title_candidates=candidates, cleaned_title=candidates.primary)
