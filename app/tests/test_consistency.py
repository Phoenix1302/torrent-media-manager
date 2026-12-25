"""Regressions from the full 1.3.1 audit."""
import asyncio
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

import config
import database as db
import importer
import main
import muxer
import qbit
import watcher
from media_scan import parse_episode_number_from_filename, scan_release
from services import import_manager as manager, staging
from services.recognition import recognize
from torrent_parser import bencode


@pytest.fixture(autouse=True)
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'test.db'))
    monkeypatch.setattr(config, 'IMPORT_MODE', 'copy')
    monkeypatch.setattr(config, 'DELETE_SOURCE_AFTER_IMPORT', False)
    monkeypatch.setattr(config, 'STAGING_PATH', str(tmp_path))
    monkeypatch.setattr(config, 'TMDB_API_KEY', '')
    monkeypatch.setattr(importer, 'TV_PATH', str(tmp_path / 'tv'))
    monkeypatch.setattr(watcher, 'run_auto_import_once', Mock())
    db.init_db()
    return TestClient(main.app)


def job(state='importing', **options):
    key = db.upsert_job('abc', 'tv', 'Show', 'Show', initial_status=state, **options)
    return db.get_job_by_id(key)


def season(root):
    folder = root / 'work'
    folder.mkdir()
    for number in (1, 2):
        (folder / f'S01E0{number}.mkv').write_bytes(b'one')
    return folder


@pytest.mark.parametrize('change', ['missing', 'extra', 'replacement', 'none'])
def test_mux_result_manifest(client, tmp_path, change):
    stage = season(tmp_path)
    result = stage / 'Result' / 'attempt'
    result.mkdir(parents=True)
    jid = job('muxing')['id']
    db.set_mux_info('abc', 'muxing', str(stage))
    items = []
    for source in stage.glob('*.mkv'):
        output = result / source.name
        output.write_bytes(b'mux')
        for path in (source, output):
            staging.register(jid, path)
        items.append(dict(output=str(output), video=str(source), identity=staging.identity(output)))
    staging.commit_mux(jid, dict(result_dir=str(result), selected_tracks={}, warnings=[], items=items))
    db.init_db()
    if change == 'missing':
        output.unlink()
    elif change == 'extra':
        (result / 'S01E03.mkv').write_bytes(b'new')
    elif change == 'replacement':
        other = tmp_path / 'other'
        other.write_bytes(b'bad')
        other.replace(output)
    response = client.post(f'/api/jobs/{jid}/confirm-mux')
    if change == 'none':
        assert response.status_code == 200 and not stage.exists()
        assert len(db.list_history()) == 1 and len(list((tmp_path / 'tv').rglob('*.mkv'))) == 2
    else:
        assert response.status_code == 409 and stage.exists()
        assert db.get_job_by_id(jid)['status'] == 'mux_review' and not db.list_history()


def test_unknown_file_blocks_cleanup_until_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(config, 'STAGING_CLEANUP_RETRY_SECONDS', 0)
    stage = season(tmp_path)
    current = job(review_required=True)
    for path in stage.iterdir():
        staging.register(current['id'], path)
    manager.create_plan(current, stage, 'selective_staging', stage)
    late = stage / 'unsaved.txt'
    late.write_bytes(b'notes')
    manager.edit_plan(db.get_job_by_id(current['id']), 0, [main.imports.Assignment(episode=n) for n in (1, 2)], True)
    manager.resume_pending()
    assert late.read_bytes() == b'notes' and len(db.list_history()) == 1
    assert manager.read_plan(current['id'])
    late.rename(tmp_path / 'saved')
    db.init_db()
    manager.run_cleanup()
    assert not stage.exists() and not manager.read_plan(current['id'])
    assert len(db.list_history()) == 1


def test_same_size_replacement_before_commit(tmp_path, monkeypatch):
    stage = season(tmp_path)
    publish = importer.import_file

    def replace(source, target, mode):
        result = publish(source, target, mode)
        if 'E02' in source.name:
            other = tmp_path / 'replacement'
            other.write_bytes(b'bad')
            other.replace(next(target.parent.glob('*E01.mkv')))
        return result

    monkeypatch.setattr(importer, 'import_file', replace)
    with pytest.raises(ValueError, match='изменён'):
        manager.create_plan(job(), stage, 'normal_auto_import')
    assert not db.list_history() and len(list(stage.iterdir())) == 2


@pytest.mark.parametrize('number', [0, 1, 300, 301, 999, 1000, 9999])
@pytest.mark.parametrize('pattern', ['S01E{}', '1x{}', 'Episode {}', 'Серия {}'])
def test_numbered_episodes(tmp_path, number, pattern):
    path = tmp_path / ('Show.' + pattern.format(number) + '.mkv')
    path.write_bytes(b'video')
    assert recognize(path.name)['season_info']['episode'] == number
    preview = importer.preview_import_from_path(path, 'tv', dict(title='Show'))
    assert preview['items'][0]['episode'] == number


@pytest.mark.parametrize('number', [0, 1, 1000])
def test_manual_numbers_survive_restart(client, tmp_path, number):
    data = dict(torrent_hash='abc', title='Show', media_type='tv', season=1, episode=number)
    assert client.post('/api/jobs', data=data).status_code == 200
    db.init_db()
    current = db.get_job_by_hash('abc')
    db.claim_job(current['id'], 'waiting', 'importing')
    source = tmp_path / 'S03E08.mkv'
    source.write_bytes(b'video')
    manager.create_plan(current, source, 'normal_auto_import')
    assert next((tmp_path / 'tv').rglob('*.mkv')).name == f'Show - S01E{number:02}.mkv'
    assert manager.read_plan(current['id']) is None


@pytest.mark.parametrize('folder', ['Extras', 'Bonus', 'Trailers', 'Бонусы', 'Sample'])
def test_extras_agree(tmp_path, folder):
    stage = season(tmp_path)
    (stage / folder).mkdir()
    (stage / 'S01E02.mkv').rename(stage / folder / 'S01E02.mkv')
    files = [dict(path=str(p.relative_to(stage))) for p in stage.rglob('*.mkv')]
    assert recognize('Show', files)['video_count'] == scan_release(stage)['video_count'] == 1
    result = manager.create_plan(job(), stage, 'normal_auto_import')
    assert result['result']['imported'] == 1


def test_mux_scan_excludes_opening_and_ending_clips_and_parses_series_number(tmp_path):
    for episode in range(1, 38):
        (tmp_path / f'[SOFCJ-Raws] Death Note - {episode:02} (BDRip).mkv').touch()
    extras = tmp_path / 'Creditless OP-ED'
    extras.mkdir()
    for kind, episode in [('ED', 1), ('ED', 20), ('ED', 37),
                          ('OP', 1), ('OP', 8), ('OP', 12), ('OP', 20)]:
        (extras / f'[SOFCJ-Raws] Death Note {kind} - {episode:02} [EP].mkv').touch()

    scan = scan_release(tmp_path)

    assert scan['video_count'] == 37
    assert parse_episode_number_from_filename(
        Path('[SOFCJ-Raws] Death Note - 01 (BDRip).mkv')
    ) == 1


@pytest.mark.parametrize('kind', ['magnet', 'torrent'])
@pytest.mark.parametrize('accepted', [True, False])
def test_retry_add_after_lost_response(client, monkeypatch, accepted, kind):
    lookup = Mock(side_effect=[None, {'hash':'present'} if accepted else None])
    send = Mock(side_effect=[RuntimeError('disconnected'), {}])
    monkeypatch.setattr(main.downloads, 'get_torrent_by_hash', lookup)
    data, files = {'media_type':'movie'}, {}
    if kind == 'magnet':
        data['magnet'] = 'magnet:?xt=urn:btih:' + 'a' * 40 + '&dn=Dune'
        monkeypatch.setattr(main.downloads, 'add_magnet', send)
    else:
        raw = bencode({b'info':{b'name':b'Dune.mkv', b'length':123}})
        files['torrent_file'] = ('test.torrent', raw)
        monkeypatch.setattr(main.downloads, 'add_torrent_file', send)
    assert client.post('/api/add', data=data, files=files).status_code == 503
    db.init_db()
    jid = db.list_jobs()[0]['id']
    assert client.post(f'/api/jobs/{jid}/retry').status_code == 200
    assert send.call_count == (1 if accepted else 2)
    assert send.call_args_list[0] == send.call_args_list[-1]
    assert db.get_job_by_id(jid)['status'] == ('metadata' if kind == 'magnet' else 'queued_space')
    with closing(db.get_conn()) as conn:
        assert not conn.execute('SELECT 1 FROM pending_add').fetchone()


def test_start_waits_for_ack(monkeypatch):
    starter = Mock()
    monkeypatch.setattr(qbit, 'start_torrent', starter)
    monkeypatch.setattr(config, 'JOB_RETRY_LIMIT', 1)
    monkeypatch.setattr(config, 'JOB_RETRY_DELAY_SECONDS', 10)
    jid = job('queued_space')['id']
    for clock in [100, 101, 102, 110, 111, 130]:
        monkeypatch.setattr(watcher.time, 'time', lambda: clock)
        current = db.get_job_by_id(jid)
        db.claim_job(jid, 'queued_space', 'checking')
        watcher.process_job(current, dict(state='stoppedDL', amount_left=30), [100])
    assert starter.call_count == 2 and db.get_job_by_id(jid)['status'] == 'error'
    assert not db.get_job_by_id(jid)['reserved_bytes']


def test_changed_format_clears_automatic_match(monkeypatch):
    jid = db.upsert_job('abc', 'movie', 'Show', 'Show', initial_status='metadata', auto_recognize=True,
                        tmdb_id=11, tmdb_type='movie', year='2020', year_source='tmdb')
    db.claim_job(jid, 'metadata', 'checking')
    monkeypatch.setattr(qbit, 'get_torrent_by_hash', lambda key: dict(name='Show.S02E01'))
    watcher.finish_metadata(db.get_job_by_id(jid), [dict(name='Show.S02E01.mkv', size=100)])
    current = db.get_job_by_id(jid)
    assert current['media_format'] == 'tv' and current['review_required']
    assert not current['tmdb_id'] and not current['tmdb_type'] and not current['year']


def test_failed_mux_restores_selection(tmp_path, monkeypatch):
    jid = job('muxing')['id']
    db.update_mux_selection(jid, 'muxing', mux_result_path='A', selected_tracks={'audio':['A']})
    monkeypatch.setattr(muxer, 'mux_release_async', Mock(side_effect=RuntimeError('failed')))
    asyncio.run(muxer.run_mux_job_async(jid, tmp_path, {'audio':['B']}, 'A'))
    current = db.get_job_by_id(jid)
    assert current['mux_result_path'] == 'A' and current['selected_tracks'] == {'audio':['A']}


def test_query_without_year_roundtrip(client, monkeypatch):
    monkeypatch.setattr(main.downloads, 'get_torrent_by_hash', lambda key: None)
    monkeypatch.setattr(main.downloads, 'add_magnet', Mock(return_value={}))
    magnet = 'magnet:?xt=urn:btih:' + 'a'*40 + '&dn=Other.1995'
    result = client.post('/api/analyze', data=dict(media_type='movie', magnet=magnet, manual_query='Dune')).json()
    data = dict(media_type='movie', magnet=magnet, title=result['query'], year=result['year'], year_source=result['year_source'])
    assert client.post('/api/add', data=data).status_code == 200
    assert db.list_jobs()[0]['year'] == ''


def test_schema_three_keeps_unfinished_plan(tmp_path):
    current = job(review_required=True, year='1994', year_source='manual')
    stage = season(tmp_path)
    manager.create_plan(current, stage, 'normal_auto_import')
    with closing(db.get_conn()) as conn, conn:
        for table in ('stage_files', 'mux_outputs', 'pending_add'):
            conn.execute(f'DROP TABLE {table}')
        for column in ('start_attempts', 'start_after', 'number_locks'):
            conn.execute(f'ALTER TABLE import_jobs DROP COLUMN {column}')
        conn.execute('ALTER TABLE import_files DROP COLUMN published')
        conn.execute('PRAGMA user_version=3')
    db.init_db()
    db.init_db()
    restored = db.get_job_by_id(current['id'])
    assert restored['status'] == 'import_review' and restored['year'] == '1994'
    plan = manager.read_plan(current['id'])
    assert {Path(i['source']) for i in plan['items']} == set(stage.iterdir())
    manager.edit_plan(restored, plan['revision'], [main.imports.Assignment(episode=n) for n in (1, 2)], True)
    manager.resume_pending()
    assert len(db.list_history()) == 1 and manager.read_plan(current['id']) is None


def test_multiple_exact_ids(client, monkeypatch):
    async def lookup(query, kind):
        return [dict(id=i, title='Twin', year='2020') for i in (1, 2)]
    monkeypatch.setattr(main.downloads, 'search_tmdb', lookup)
    result = client.post('/api/analyze', data=dict(media_type='movie', manual_query='Twin (2020)')).json()
    assert result['conflict'] and not result['tmdb_id'] and result['year_confidence'] == 'low'


@pytest.mark.parametrize('title,year,season', [('Friends (1994) S02E04','1994',''),
    ('Friends.1994.S03E04','1994',''), ('Friends.S03E04.1996','','1996')])
def test_premiere_before_season(title, year, season):
    result = recognize(title)
    assert (result['year'], result['season_year']) == (year, season)
