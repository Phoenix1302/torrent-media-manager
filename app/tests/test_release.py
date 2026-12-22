import asyncio
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import database as db
import importer
import main
import muxer
import qbit
import space_manager
import watcher


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_PATH', str(tmp_path / 'temp.db'))
    monkeypatch.setattr(importer, 'MOVIES_PATH', str(tmp_path / 'movies'))
    monkeypatch.setattr(importer, 'TV_PATH', str(tmp_path / 'shows'))
    monkeypatch.setattr(watcher, 'STAGING_PATH', str(tmp_path / 'stage'))
    db.init_db()


def test_failed_publication(tmp_path, monkeypatch):
    src, dst = tmp_path / 'in', tmp_path / 'out'
    src.write_bytes(b'new')
    for data in [b'old', b'original']:
        dst.write_bytes(data)
        with pytest.raises(FileExistsError):
            importer.import_file(src, dst)
        assert dst.read_bytes() == data
    dst.unlink()

    def fail(source, target):
        target.write_bytes(b'n')
        raise OSError('disk full')

    monkeypatch.setattr(importer.shutil, 'copy2', fail)
    with pytest.raises(OSError):
        importer.import_file(src, dst, 'copy')
    assert src.read_bytes() == b'new' and not dst.exists()


def test_precise_progress():
    torrent = qbit.normalize_torrent({'state': 'downloading', 'progress': .9996})
    assert torrent['progress'] == 100 and not watcher.is_torrent_complete(torrent)
    assert not watcher.is_torrent_complete(dict(torrent, state='checkingUP', progress_raw=1))


def test_claim_once_and_history(tmp_path):
    jid = db.upsert_job('x', 'movie', 'Film', 'Film')

    def claim(_):
        try:
            db.claim_job(jid, 'waiting', 'importing')
            return True
        except db.JobConflict:
            return False

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(claim, range(2))) == 1
    with pytest.raises(db.JobConflict):
        db.delete_job(jid)
    with pytest.raises(db.JobConflict):
        db.upsert_job('x', 'movie', 'Other', 'Other')
    job = db.get_job_by_id(jid)
    db.record_import_history(job, finish=True)
    with pytest.raises(db.JobConflict):
        db.record_import_history(job, finish=True)
    assert len(db.list_history()) == 1 and not db.list_jobs()


def test_movie_override_and_title(monkeypatch):
    client = TestClient(main.app)
    monkeypatch.setattr(main, 'get_torrent_by_hash', lambda key: {'category': 'serials'})
    assert client.get('/api/clean-title', params={'title': 'Movie.1080p'}).status_code == 200
    for kind in ('movie', 'tv', 'anime', 'cartoon'):
        data = dict(media_type=kind, title='Example', torrent_hash=kind)
        assert client.post('/api/jobs', data=data).status_code == 200
        assert db.get_job_by_hash(kind)['media_type'] == kind
    assert client.post('/api/jobs/888/skip-mux').status_code == 404


def test_remaining(monkeypatch):
    monkeypatch.setattr(space_manager, 'list_torrent_files_no_pause',
                        lambda key: [dict(index=4, progress_raw=.9, size=1000)])
    assert space_manager.get_job_required_download_bytes({'torrent_hash':'abc', 'selected_file_ids':[4]}) == 100


def test_selective_import(tmp_path, monkeypatch):
    root = tmp_path / 'Show'
    root.mkdir()
    selected = root / 'single.mkv'
    selected.write_bytes(b'movie')
    peer = root / 'E01.mkv'
    peer.write_bytes(b'unselected')
    other = tmp_path / 'E01.mkv'
    other.write_bytes(b'other')
    torrent = dict(hash='abc', content_path=str(root), name='Show', state='uploading', progress_raw=1)
    jid = db.upsert_job('abc', 'tv', 'Show', 'Show', episode=7, episode_title='Test', file_selection_required=True)
    db.set_file_selection_result(jid, [7])
    monkeypatch.setattr(qbit, 'list_torrents', lambda: [torrent])
    monkeypatch.setattr(qbit, 'list_torrent_files_no_pause', lambda key: [
        dict(index=7, name='Show/single.mkv', size=5, is_downloaded=True),
        dict(index=9, name='Show/E01.mkv', size=10, is_downloaded=True)])
    watcher.run_auto_import_once()
    assert len(db.list_history()) == 1
    assert (tmp_path / 'shows' / 'Show' / 'Season 01' / 'Show - S01E07 - Test.mkv').read_bytes() == b'movie'
    assert other.read_bytes() == b'other' and peer.read_bytes() == b'unselected'


def test_skip_wrong_episode():
    path = Path('E02.mka')
    assert muxer.match_external_file(Path('E01.mkv'), 0, [path], {2:path}, {0:path}) is None


def test_repeat_real_mux(tmp_path):
    subtitle = tmp_path / 'sub.srt'
    subtitle.write_text('1\n00:00:00,000 --> 00:00:01,000\nHello\n')
    root = tmp_path / 'stage'
    root.mkdir()
    subprocess.run(['mkvmerge', '-o', str(root / 'E01.mkv'), str(subtitle)], check=True)
    for _ in range(2):
        result = asyncio.run(muxer.mux_release_async(root, {
            'keep_internal_subtitle_ids': [0], 'forced_internal_subtitle_ids': [0]}))
        assert len(result['items']) == 1
        output = muxer.inspect_file_with_mkvmerge(Path(result['items'][0]['output']))
        assert output['subtitle_tracks'][0]['forced_track']
