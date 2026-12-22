"""1.3.1: real-world dates, analysis, persistent jobs and Plex targets."""

from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import config
import database as db
import importer
import main
import qbit
import watcher
from services import import_manager
from services.recognition import recognize
from torrent_parser import bencode


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'db'))
    monkeypatch.setattr(config, 'TMDB_API_KEY', '')
    monkeypatch.setattr(main.downloads, 'get_torrent_by_hash', lambda key: None)
    monkeypatch.setattr(main.downloads, 'add_magnet', Mock(return_value={}))
    monkeypatch.setattr(main.downloads, 'add_torrent_file', Mock(return_value={}))
    monkeypatch.setattr(watcher, 'run_auto_import_once', Mock())
    db.init_db()
    return TestClient(main.app)


@pytest.mark.parametrize('name,year', [('Класс 1984','1982'), ('Wonder Woman 1984','2020'),
    ('Дюна','1984'), ('1917','2019'), ('Терминатор 2','1991')])
@pytest.mark.parametrize('pattern', ['{name} ({year})', '{name} [{year}] WEB-DL',
    '{name} ({year}) [Ремастер 2021]', '{name} ({year}) [Переиздание 2020]',
    '{name} ({year}) 4K Remastered (2017)', '{name} [США, {year}, фантастика] 1080p',
    '[{year}] {name} 1080p', '({year}) {name} WEB-DL'])
def test_title_year(name, year, pattern):
    raw = pattern.format(name=name, year=year)
    result = recognize(raw)
    assert (result['cleaned_title'], result['year']) == (name, year), raw


@pytest.mark.parametrize('title,year', [('Dune','1984'), ('Матрица','1999'), ('Batman','1989')])
@pytest.mark.parametrize('tail', ['Remastered.2021.1080p', '1080p.BT.2020.HDR', '1920.1080.BluRay',
    '1080p.2024.12.31', 'UHD.2160p.REMUX.2019', '1080p.BT2020.HDR', '1920x1080.HEVC'])
def test_technical_suffix(title, year, tail):
    result = recognize(f'{title}.{year}.{tail}')
    assert (result['cleaned_title'], result['year']) == (title, year)


@pytest.mark.parametrize('sep', ['-', '–', '—', ' — '])
@pytest.mark.parametrize('pattern', ['Friends (1994{}2004) S02E04', 'Friends.1994{}2004.S01-S10.1080p',
                                    'Friends [1994{}2004] Season 2', 'Friends (1994{}2004) Сезон: 2'])
def test_series_interval(sep, pattern):
    result = recognize(pattern.format(sep))
    assert (result['year'], result['cleaned_title'], result['media_format']) == ('1994','Friends','tv')


@pytest.mark.parametrize('route', ['/api/add', '/api/add-selective', '/api/jobs'])
@pytest.mark.parametrize('year', ['20O1', '0000', '1994–2004', '2021 (remaster)', '1887', '9999', '123', '-42'])
def test_invalid_year_before_side_effects(client, route, year):
    data = dict(media_type='movie', title='Test', year=year, torrent_hash='a'*40,
                magnet='magnet:?xt=urn:btih:' + 'a'*40 + '&dn=Test')
    assert client.post(route, data=data).status_code == 422
    assert not db.list_jobs()
    main.downloads.add_magnet.assert_not_called()


@pytest.mark.parametrize('route', ['/api/add','/api/add-selective'])
@pytest.mark.parametrize('year,expected', [('', '2021'), ('1984', '1984')])
def test_add_file(client, route, year, expected):
    raw = bencode({b'info':{b'name': b'Dune.2021.1080p.mkv', b'length':100}})
    response = client.post(route, files={'torrent_file':('Dune.torrent',raw)}, data=dict(media_type='movie',year=year))
    assert response.status_code == 200
    assert db.list_jobs()[0]['year'] == expected


@pytest.mark.parametrize('source,initial,expected', [('manual','1984','1984'), ('manual','',''),
                                                     ('tmdb','1984','1984'), ('','','2021')])
def test_magnet_date_after_restart(client, monkeypatch, source, initial, expected):
    data = dict(media_type='movie', title='Dune', year=initial, year_source=source, auto_recognize=True,
                magnet='magnet:?xt=urn:btih:' + 'a'*40 + '&dn=Dune')
    assert client.post('/api/add', data=data).status_code == 200
    monkeypatch.setattr(qbit, 'get_torrent_by_hash', lambda key: {'name':'Dune'})
    monkeypatch.setattr(qbit, 'ensure_stopped', Mock())
    monkeypatch.setattr(qbit, 'list_torrent_files_no_pause', lambda key: [dict(name='Dune.2021.mkv',size=3000),
                                                                          dict(name='trailer.1990.mkv',size=20)])
    db.init_db()
    watcher.stop_metadata()
    db.init_db()
    job = db.list_jobs()[0]
    assert job['year'] == expected and job['status'] == 'queued_space'


@pytest.mark.parametrize('manual,query,expected', [('Dune (1984)','Dune','1984'), ('Dune','Dune',''),
                                                   ('Dune.2021.1080p','Dune','2021')])
def test_manual_lookup(client, monkeypatch, manual, query, expected):
    async def lookup(q, kind):
        assert q == query
        return [dict(id=1,title='Dune',year='2021'),dict(id=2,title='Dune',year='1984')]

    monkeypatch.setattr(main.downloads,'search_tmdb',lookup)
    data = client.post('/api/analyze',data=dict(media_type='movie',manual_query=manual,
            magnet='magnet:?xt=urn:btih:'+'a'*40+'&dn=Other.1995')).json()
    assert data['query'] == query and data['year'] == expected and len(data['results']) == 2
    if expected:
        assert data['results'][0]['year'] == expected


def test_plex_seasons_share_premiere(client, monkeypatch, tmp_path):
    async def search(query, kind):
        return [dict(id=8,title='Friends',year='1994')]

    monkeypatch.setattr(main.downloads,'search_tmdb',search)
    monkeypatch.setattr(importer, 'TV_PATH', str(tmp_path / 'tv'))
    for season in (2, 3):
        raw = f'Friends.S0{season}E04.{1993+season}'
        result = client.post('/api/analyze',data=dict(media_type='tv',manual_query=raw)).json()
        assert result['year'] == '1994' and result['season_year'] == str(1993+season)
        data = dict(media_type='tv', title='Friends', torrent_hash=raw, season=season, episode=4,
                    **{k:result[k] for k in ('year','year_source','tmdb_id','season_year')})
        assert client.post('/api/jobs',data=data).status_code == 200
        job = db.get_job_by_hash(raw)
        db.set_job_status_by_id(job['id'],'importing')
        video = tmp_path / (raw+'.mkv')
        video.write_bytes(b'video')
        import_manager.create_plan(db.get_job_by_hash(raw),video,'normal_auto_import')
    assert len(list((tmp_path/'tv'/'Friends (1994)').rglob('*.mkv'))) == 2
    assert db.confirmed_year(8,'tv') == '1994' and not db.confirmed_year(8,'movie')


@pytest.mark.parametrize('name', ['Dune','Dune (2020)'])
def test_no_duplicate_year(name):
    metadata = dict(title=name,year='2020')
    assert Path(importer.build_movie_target(metadata,Path('x.mkv'),'/movies')).name == 'Dune (2020).mkv'
    assert 'Dune (2020) (2020)' not in str(importer.build_show_target(metadata,Path('x.mkv'),'/tv',2,4,''))


def test_discs_and_movie_word():
    result = recognize('Film', [dict(path='CD1/01.mkv'),dict(path='CD2/02.mkv')])
    assert result['media_format'] == 'movie' and result['conflict']
    raw = 'The.Movie.2022.S01E02.1080p.mkv'
    assert recognize(raw,[dict(path=raw)])['media_format'] == 'tv'


@pytest.mark.parametrize('title,expected', [('Друзья.2.серия.1994','Друзья'),
    ('Wonder.Woman.1984.2020.1080p','Wonder Woman 1984'),('Class.of.1984.1982.1080p','Class of 1984')])
def test_title_boundaries(title, expected):
    assert recognize(title)['cleaned_title'] == expected


@pytest.mark.parametrize('value', ['1994', '1996', ''])
def test_date_migration_from_schema_two(client, value):
    from contextlib import closing
    jid = db.upsert_job('old','anime','Series','Series',year=value,media_format='movie')
    with closing(db.get_conn()) as conn, conn:
        for column in ['year_source','season_year','edition_year','tmdb_type','tmdb_id']:
            conn.execute(f'ALTER TABLE import_jobs DROP COLUMN {column}')
        conn.execute('PRAGMA user_version=2')
    db.init_db()
    db.init_db()
    job = db.get_job_by_id(jid)
    assert job['media_format'] == 'movie' and job['year'] == value
    assert job['year_source'] == ('legacy' if value else '')


@pytest.mark.parametrize('manual_year', ['1984','1985'])
def test_same_tmdb_identity_history(client, monkeypatch, manual_year):
    db.record_import_history(dict(title='Dune',media_type='movie',year=manual_year),
        dict(tmdb_id=10,tmdb_type='movie',year_source='manual'))

    async def lookup(q, kind):
        return [dict(id=10,title='Dune',year='1984')]

    monkeypatch.setattr(main.downloads, 'search_tmdb', lookup)
    result = client.post('/api/analyze',data=dict(media_type='movie',manual_query='Dune (1984)')).json()
    assert result['year'] == manual_year and result['year_source'] == 'history'
    assert result['conflict'] == (manual_year != '1984')


@pytest.mark.parametrize('release,expected', [('Movie.1984', '1984'), ('Movie', '2021')])
def test_folder_vs_file_year(release, expected):
    result = recognize(release, [dict(path='Movie.2021.mkv', size=1000), dict(path='Bonus.2001.mkv', size=1)])
    assert result['year'] == expected
    assert result['conflict'] == (expected == '1984')


@pytest.mark.parametrize('filtered', ['exact', 'empty', 'wrong', 'late'])
def test_tmdb_http_year_filter_and_fallback(client, monkeypatch, filtered):
    import tmdb
    monkeypatch.setattr(config, 'TMDB_API_KEY', 'offline-test')
    monkeypatch.setattr(tmdb, '_cache', tmdb.OrderedDict())
    calls = []
    async def get(self, url, params):
        calls.append(params.get('primary_release_year'))
        matching = dict(id=42, title='Dune', release_date='1984-01-01')
        other = [dict(id=i,title=f'Other {i}',release_date='1984-01-01') for i in range(15)]
        rows = {'exact':[matching], 'empty':[], 'wrong':other, 'late':other+[matching]}[filtered]
        if not calls[-1]:
            rows = [matching]
        return tmdb.httpx.Response(200,json={'results': rows})
    monkeypatch.setattr(tmdb.httpx.AsyncClient, 'get', get)
    result = client.post('/api/analyze', data=dict(media_type='movie', manual_query='Dune (1984)')).json()
    assert result['results'][0]['id'] == 42
    assert calls == (['1984'] if filtered in ('exact','late') else ['1984',None])
