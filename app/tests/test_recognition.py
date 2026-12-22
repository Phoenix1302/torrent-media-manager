"""Regression corpus: 250 generated release variants, plus structure and API cases."""

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import database as db
import importer
import main
import qbit
import tmdb
import watcher
from services import import_manager
from services.recognition import recognize
from torrent_parser import bencode


def releases():
    # 20 films × 5 independent sources of false positives.
    films = [
        ('Брат 2', 2000), ('Интерстеллар', 2014), ('Дюна', 2021), ('Матрица', 1999),
        ('1917', 2019), ('2012', 2009), ('1984', 1984), ('2001 A Space Odyssey', 1968),
        ('Blade Runner 2049', 2017), ('Один дома', 1990), ('John Wick Chapter 4', 2023),
        ('F1 The Movie', 2025), ('Лёд 3', 2024), ('Dune Part Two', 2024), ('Брат', 1997),
        ('The Matrix', 1999), ('Kill Bill Vol 1', 2003), ('Season of the Witch', 2011),
        ('Дюна Часть вторая', 2024), ('Avatar', 2009),
    ]
    for title, year in films:
        for raw in [f'{title} ({year}) [HDRezka]', f'{title} ({year}) Disney+',
                    f'{title} ({year}) [TV]', f'{title.replace(" ", ".")}.{year}.1080p.LostFilm.mkv',
                    f'{title.replace(" ", "_")}_{year}_2160p_WEB-DL_x265']:
            yield raw, title, str(year), 'movie', 'movie', None, None
    # 10 series × 10 spellings of episode, season, special or pack.
    for title in ['Друзья', 'Фишер', 'Мир', 'Breaking Bad', 'Чернобыль', 'Игра престолов',
                  'The Last of Us', 'The 100', '24', '1899']:
        for suffix, season, episode in [('.S01E02.1080p', 1, 2), ('_S02E07_720p', 2, 7),
                                       ('.1x05.WEB-DL', 1, 5), (' (Сезон: 2)', 2, None),
                                       (' (2 сезон)', 2, None), (' [Season 3]', 3, None),
                                       ('.S00E03', 0, 3), (' [01-08 из 08]', None, 1),
                                       ('.E07.1080p', None, 7), ('.S02E04-E10', 2, 4)]:
            yield title + suffix, title, '', 'tv', 'tv', season, episode
    # Animated features vs episodes, independently of their Plex library.
    for title in ['Тачки', 'ВАЛЛ-И', 'Рататуй', 'Коко', 'Вверх', 'Головоломка', 'История игрушек',
                  'Король Лев', 'Зверополис', 'Моана']:
        yield f'{title} [Мультфильм]', title, '', 'cartoon', 'movie', None, None
    for title in ['Смешарики', 'Лунтик', 'Маша и Медведь', 'Фиксики', 'Симпсоны']:
        for tag, s, e in [('S02E03', 2, 3), ('1x04', 1, 4)]:
            yield f'{title}.{tag} [Мультсериал]', title, '', 'cartoon', 'tv', s, e
    for title in ['Наруто', 'Блич', 'Магическая битва', 'Атака титанов', 'Паразит',
                  'Ванпанчмен', 'Ван Пис', 'Сага о Винланде', 'Клинок', 'Тетрадь смерти']:
        yield f'[AniLibria] {title} [12 из 12]', title, '', 'anime', 'tv', None, 1
        yield f'[AniDub] {title}.S01E02', title, '', 'anime', 'tv', 1, 2
    for title, year in [('Унесённые призраками', 2001), ('Твоё имя', 2016), ('Акира', 1988),
                        ('Мой сосед Тоторо', 1988), ('Ходячий замок', 2004), ('Форма голоса', 2016),
                        ('Дитя погоды', 2019), ('Рыбка Поньо', 2008), ('Принцесса Мононоке', 1997), ('Паприка', 2006)]:
        yield f'[Аниме] {title} ({year}) [Movie]', title, str(year), 'anime', 'movie', None, None


@pytest.mark.parametrize('raw,title,year,library,layout,season,episode', list(releases()))
def test_release_corpus(raw, title, year, library, layout, season, episode):
    result = recognize(raw)
    assert result['cleaned_title'] == title, raw
    assert result['year'] == year, raw
    assert (result['media_type'], result['media_format']) == (library, layout), raw
    assert (result['season_info']['season'], result['season_info']['episode']) == (season, episode), raw


@pytest.mark.parametrize('names,layout,review', [
    (['Chernobyl.S01E01.mkv', 'Chernobyl.S01E02.mkv'], 'tv', False),
    (['Season 2/01.mkv', 'Season 2/02.mp4'], 'tv', False),
    (['01.mkv', '02.mkv'], 'tv', False),
    (['Chernobyl.mkv', 'extras/S01E02.mkv', 'trailer.mkv'], 'movie', False),
    (['Movie.CD1.mkv', 'Movie.CD2.mkv'], 'movie', True),
    (['Film (2000).mkv', 'Film 2 (2001).mkv'], 'movie', True),
])
def test_torrent_structure(names, layout, review, monkeypatch):
    monkeypatch.setattr(tmdb.config, 'TMDB_API_KEY', '')
    info = {b'name': b'Chernobyl.2019', b'files': [{b'path': [n.encode()], b'length': 1234} for n in names]}
    data = TestClient(main.app).post('/api/analyze', files={'torrent_file': ('test.torrent', bencode({b'info': info}))},
                                     data={'auto_type': True, 'media_type': 'movie'}).json()
    assert data['media_format'] == layout and data['conflict'] == review


@pytest.mark.parametrize('manual,expected', [(False, 'tv'), (True, 'movie')])
def test_ranked_tmdb_and_manual_lock(monkeypatch, manual, expected):
    calls = []

    async def search(query, kind):
        calls.append(kind)
        return [dict(id=13, title='Чернобыль', year='2019' if kind == 'tv' else '2021')]

    monkeypatch.setattr(main.downloads, 'search_tmdb', search)
    response = TestClient(main.app).post('/api/analyze', data=dict(auto_type=not manual, media_type='movie',
        magnet='magnet:?xt=urn:btih:' + 'a' * 40 + '&dn=Чернобыль.2019'))
    result = response.json()
    assert result['media_type'] == result['results'][0]['media_type'] == expected
    assert sorted(calls) == (['movie'] if manual else ['movie', 'tv'])


@pytest.mark.asyncio
async def test_ambiguous_tmdb_and_partial_failure():
    async def search(query, kind):
        if query == 'Offline' and kind == 'tv':
            raise RuntimeError('offline')
        return [dict(id=1, title=query, year='2020')]

    for query in ['Twin', 'Offline']:
        results, best, partial = await tmdb.ranked_search(search, [query], 'movie', '2020', True)
        assert best is None and partial == (query == 'Offline')
        assert len(results) == (1 if partial else 2)


@pytest.mark.parametrize('library,layout', [('anime','movie'), ('cartoon','tv')])
def test_animated_import_and_history(tmp_path, monkeypatch, library, layout):
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'db'))
    monkeypatch.setattr(importer, 'ANIME_PATH', str(tmp_path / 'anime'))
    monkeypatch.setattr(importer, 'CARTOONS_PATH', str(tmp_path / 'cartoon'))
    db.init_db()
    source = tmp_path / 'Show.S02E04.mkv'
    source.write_bytes(b'video')
    jid = db.upsert_job('test', library, 'Show', 'Show', media_format=layout, initial_status='importing')
    import_manager.create_plan(db.get_job_by_id(jid), source, 'normal_auto_import')
    result, = (tmp_path / library).rglob('*.mkv')
    assert ('S02E04' in result.name) == (layout == 'tv')
    assert db.list_history()[0]['details']['media_format'] == layout


@pytest.mark.parametrize('automatic', [True, False])
def test_magnet_after_restart(tmp_path, monkeypatch, automatic):
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'db'))
    db.init_db()
    jid = db.upsert_job('test', 'movie', 'Show', 'Show', initial_status='metadata', auto_recognize=automatic)
    db.init_db()
    monkeypatch.setattr(qbit, 'ensure_stopped', Mock())
    monkeypatch.setattr(qbit, 'get_torrent_by_hash', lambda key: {'name': 'Show'})
    monkeypatch.setattr(qbit, 'list_torrent_files_no_pause', lambda key: [{'name': 'Show_S02E04.mkv'}])
    watcher.stop_metadata()
    job = db.get_job_by_id(jid)
    assert job['status'] == 'queued_space'
    assert (job['media_type'], job['season'], job['episode']) == (('tv', 2, 4) if automatic else ('movie', 1, 1))


def test_anonymous_magnet_does_not_search_uri(monkeypatch):
    async def unexpected(*args):
        pytest.fail('magnet URI cannot be a search query')

    monkeypatch.setattr(main.downloads, 'search_tmdb', unexpected)
    result = TestClient(main.app).post('/api/analyze', data=dict(media_type='movie', auto_type=True,
        magnet='magnet:?xt=urn:btih:' + 'c' * 40 + '&tr=https://tracker.invalid/announce')).json()
    assert not result['query'] and result['info_hash'] == 'c' * 40


def test_tied_format_requests_review(monkeypatch):
    async def lookup(query, kind):
        return [dict(id=1, title='Twin', year='2021')]

    monkeypatch.setattr(main.downloads, 'search_tmdb', lookup)
    data = TestClient(main.app).post('/api/analyze', data=dict(media_type='movie', auto_type=True,
        magnet='magnet:?xt=urn:btih:' + 'b' * 40 + '&dn=Twin.2021')).json()
    assert data['conflict'] and data['confidence'] == 'low'
    assert {r['media_type'] for r in data['results']} == {'tv', 'movie'}


@pytest.mark.parametrize('title,year', [('Star Wars Episode 1 The Phantom Menace', '1999'),
                                        ('Звёздные войны: Эпизод 1 — Скрытая угроза', '1999')])
def test_episode_in_film_name(title, year):
    raw = f'{title} ({year})'
    result = recognize(raw, [{'path': raw + '.mkv'}])
    assert result['media_type'] == 'movie' and result['cleaned_title'] == title
    assert result['season_info']['episode'] is None
