"""Resolve premiere dates before stripping release tags from the title."""

import re
from dataclasses import dataclass
from datetime import date


YEAR = r'(?:18|19|20)[0-9]{2}'
NUMBER = re.compile(rf'(?<![^\W_]){YEAR}(?![^\W_])')
RANGE = re.compile(rf'\b({YEAR})\s*[-–—]\s*({YEAR})\b')
EDITION = r'(?:re-?master(?:ed)?|reissue|реставрация|ремастер\w*|переиздание)'
TECH = re.compile(r'(?i)\b(?:bt[. ]?2020|rec[. ]?2020|1920[. x×]1080|(?:19|20)\d\d[.-]\d\d[.-]\d\d)\b')
GROUP = re.compile(r'\[[^\]]*\]|\([^)]*\)')


def valid_year(value):
    return isinstance(value, str) and bool(re.fullmatch(YEAR, value)) and 1888 <= int(value) <= date.today().year + 2


def validate_year(value):
    value = value.strip()
    if value and not valid_year(value):
        raise ValueError(f'Год должен быть от 1888 до {date.today().year + 2} или пустым')
    return value


@dataclass
class DateParts:
    title: str
    year: str = ''
    edition_year: str = ''
    interval: bool = False
    conflict: bool = False


def parse_dates(raw):
    text = raw.replace('_', ' ')
    parts = DateParts(text)
    explicit = []
    bare = []
    remove = []
    groups = list(GROUP.finditer(text))
    technical = list(TECH.finditer(text))
    remove.extend(m.span() for m in technical)
    ranges = list(RANGE.finditer(text))
    for match in ranges:
        if valid_year(match[1]) and valid_year(match[2]):
            parts.interval = True
            explicit.append(match[1])
            remove.append(match.span())
    for match in NUMBER.finditer(text):
        year = match[0]
        if not valid_year(year) or any(a <= match.start() < b for a, b in remove):
            continue
        group = next((g for g in groups if g.start() <= match.start() < g.end()), None)
        prefix = text[:match.start()]
        marker = re.search(EDITION + r'[ .:(\[\-]*$', prefix, re.I)
        if marker or (group and re.search(EDITION, group[0], re.I)):
            parts.edition_year = year
            start = min(marker.start(), group.start()) if marker and group else (marker or group).start()
            remove.append((start, group.end() if group else match.end()))
        elif group:
            explicit.append(year)
            remove.append(group.span())
        elif re.search(r'\w', GROUP.sub('', prefix)):
            bare.append(match)
    if explicit:
        parts.year = explicit[0]
        parts.conflict = len(set(explicit)) > 1
    elif bare:
        chosen = bare[-1]
        for candidate in bare[:-1]:
            if re.search(r'(?i)\b(?:uhd|remux|\d{3,4}p|blu-?ray|web-dl)\b', text[candidate.end():chosen.start()]):
                chosen = candidate
                break
        parts.year = chosen[0]
        remove.append((chosen.start(), len(text)))
    for match in ranges:
        if parts.interval:
            remove.extend(g.span() for g in groups if g.start() < match.start() < g.end())
    if remove:
        chars = list(text)
        for start, end in remove:
            chars[start:end] = ' ' * (end - start)
        parts.title = ''.join(chars).strip(' .')
    return parts


def plex_title(title, year):
    if year and title.endswith(f' ({year})'):
        return title[:-7].rstrip() or title
    return title


def job_dates(result, supplied, source, tmdb_id, layout, season_year='', edition_year=''):
    supplied = validate_year(supplied)
    season_year = validate_year(season_year)
    edition_year = validate_year(edition_year)
    if source not in ('', 'manual', 'tmdb', 'history', 'release', 'file', 'query', 'guessit'):
        raise ValueError('Неизвестный источник года')
    if tmdb_id < 0 or tmdb_id > 2147483647:
        raise ValueError('Неверный идентификатор TMDB')
    if supplied or source in ('manual', 'query', 'tmdb'):
        year = supplied
        source = source or 'manual'
    else:
        year = result['year']
        source = result['year_source']
    return dict(year=year, year_source=source, tmdb_id=tmdb_id, tmdb_type=layout if tmdb_id else '',
                season_year=(season_year or ('' if source == 'query' else result['season_year'])) if layout == 'tv' else '',
                edition_year=edition_year or ('' if source == 'query' else result['edition_year']))
