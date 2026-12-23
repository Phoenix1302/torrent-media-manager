import asyncio
import base64
import errno
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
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
import space_manager as space
import watcher
from api import downloads, events
from services import import_manager as manager


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "jobs.db"))
    monkeypatch.setattr(config, "STAGING_PATH", str(tmp_path))
    monkeypatch.setattr(config, "IMPORT_MODE", "copy")
    monkeypatch.setattr(config, "MIN_FREE_MEDIA_SPACE_BYTES", 0)
    monkeypatch.setattr(importer, "TV_PATH", str(tmp_path / "shows"))
    monkeypatch.setattr(importer, "MOVIES_PATH", str(tmp_path / "movies"))
    db.init_db()


def job(**options):
    jid = db.upsert_job("abc", "tv", "Demo", "Demo", **options)
    return db.get_job_by_id(jid)


def season(root, count=2):
    source = root / "source"
    source.mkdir()
    for number in range(1, count + 1):
        (source / f"S01E{number:02}.mkv").write_bytes(bytes([number]))
    return source


@pytest.mark.parametrize("mode", ["copy", "move", "hardlink"])
def test_restart_on_episode_17(tmp_path, monkeypatch, mode):
    source = season(tmp_path, 24)
    j = job(initial_status="importing")
    monkeypatch.setattr(config, "IMPORT_MODE", mode)
    publish = importer.import_file

    def interrupt(src, *args):
        if "E17" in src.name:
            raise SystemExit(1)
        return publish(src, *args)

    monkeypatch.setattr(importer, "import_file", interrupt)
    with pytest.raises(SystemExit):
        manager.create_plan(j, source, "normal_auto_import")
    assert not db.list_history()
    assert len(list(source.glob("*.mkv"))) == 24
    assert db.list_jobs()[0]["progress"]["done_files"] == 16
    monkeypatch.setattr(importer, "import_file", publish)
    copy = Mock(wraps=importer.shutil.copy2)
    monkeypatch.setattr(importer.shutil, "copy2", copy)
    db.init_db()
    watcher.run_auto_import_once()
    db.init_db()
    watcher.run_auto_import_once()
    assert copy.call_count == (8 if mode == "copy" else 0)
    assert len(list((tmp_path / "shows").rglob("*.mkv"))) == 24
    assert len(list(source.glob("*.mkv"))) == (0 if mode == "move" else 24)
    assert not db.list_jobs() and len(db.list_history()) == 1
    assert len(db.list_history()[0]["details"]["result"]["imported_items"]) == 24


def test_crash_before_history_commit(tmp_path, monkeypatch):
    source = season(tmp_path)
    j = job(initial_status="importing")
    for path in source.iterdir():
        manager.staging.register(j['id'], path)
    with monkeypatch.context() as m:
        m.setattr(db, "record_import_history", Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            manager.create_plan(j, source, "skip_mux", source)
    assert source.exists()
    db.init_db()
    manager.resume_pending()
    assert not source.exists() and len(db.list_history()) == 1


def test_cleanup_retries(tmp_path, monkeypatch):
    stage = season(tmp_path)
    for path in stage.iterdir():
        manager.staging.register(1, path)
    monkeypatch.setattr(config, "STAGING_CLEANUP_RETRY_SECONDS", 0)
    with monkeypatch.context() as m:
        m.setattr(manager.staging, 'remove_owned', Mock(side_effect=OSError('busy')))
        manager.create_plan(job(initial_status="importing"), stage, "skip_mux", stage)
    assert not db.list_jobs() and stage.exists()
    db.init_db()
    manager.resume_pending()
    assert not stage.exists() and len(db.list_history()) == 1


@pytest.mark.parametrize("method", ["copy", "move", "hardlink"])
def test_no_link_publication(tmp_path, monkeypatch, method):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.write_bytes(b"hello")
    monkeypatch.setattr(os, "link", Mock(side_effect=OSError(errno.EOPNOTSUPP, "no links")))
    importer.import_file(src, dst, method)
    assert src.read_bytes() == dst.read_bytes()
    other = tmp_path / "other"
    other.write_bytes(b"other")
    with pytest.raises(FileExistsError):
        importer.publish_copy(other, dst)
    assert dst.read_bytes() == b"hello" and other.exists()


def test_conflicting_numbers_review_edit_confirm(tmp_path):
    source = season(tmp_path)
    (source / "S01E02.mkv").rename(source / "A.S01E01.mkv")
    j = job(initial_status="importing")
    assert manager.create_plan(j, source, "normal_auto_import")["status"] == "import_review"
    client = TestClient(main.app)
    url = f"/api/jobs/{j['id']}/plan"
    body = dict(revision=0, items=[{}, {}])
    assert client.post(url, json=body).status_code == 422
    body["items"][1] = dict(season=2, episode=8, episode_title="Title")
    assert client.post(url, json=body).status_code == 200
    db.init_db()
    assert "S02E08 - Title" in client.get(url).json()["items"][1]["target"]
    assert client.post(url, json=body).status_code == 409
    body.update(revision=1, confirm=True)
    body["items"][0]["included"] = False
    assert client.post(url, json=body).status_code == 200
    assert len(list((tmp_path / "shows").rglob("*.mkv"))) == 1
    assert len(db.list_history()) == 1


def test_media_queue_without_qbit(tmp_path, monkeypatch):
    j = job(initial_status="importing")
    monkeypatch.setattr(config, "MIN_FREE_MEDIA_SPACE_BYTES", 10**18)
    manager.create_plan(j, season(tmp_path), "normal_auto_import")
    monkeypatch.setattr(qbit, "list_torrents", Mock(side_effect=AssertionError))
    watcher.run_auto_import_once()
    assert db.list_jobs()[0]["status"] == "queued_media"
    monkeypatch.setattr(config, "MIN_FREE_MEDIA_SPACE_BYTES", 0)
    watcher.run_auto_import_once()
    assert len(db.list_history()) == 1


def test_cancel_and_retry(tmp_path):
    j = job(initial_status="importing")
    client = TestClient(main.app)
    assert client.post("/api/jobs/1/cancel-import").status_code == 200
    with pytest.raises(ValueError):
        manager.create_plan(j, season(tmp_path), "normal_auto_import")
    assert client.post("/api/jobs/1/retry").status_code == 200
    assert len(db.list_history()) == 1


@pytest.mark.parametrize(
    "state,expected",
    [
        ("checking", "waiting"),
        ("starting", "queued_space"),
        ("staging", "waiting"),
        ("muxing", "needs_mux"),
        ("selecting", "waiting_files"),
        ("adding", "error"),
        ("importing", "error"),
        ("import_review", "import_review"),
    ],
)
def test_restart_state(state, expected):
    job(initial_status=state)
    with closing(db.get_conn()) as conn, conn:
        conn.execute("UPDATE import_jobs SET resume_status='waiting'")
    db.init_db()
    assert db.list_jobs()[0]["status"] == expected


def test_retry_limit(monkeypatch):
    j = job(initial_status="metadata")
    monkeypatch.setattr(db.time, "time", lambda: 100)
    for attempt in range(4):
        db.retry_transient(j, "offline")
        j = db.get_job_by_id(1)
        assert j["status"] == ("retry_pending" if attempt < 3 else "error")
        assert j["retry_at"] == 100 + 60 * 2**attempt
        assert j["resume_status"] == "metadata"
        if attempt < 3:
            j = dict(j, status="metadata")


@pytest.mark.parametrize(
    "enabled,allocated,expected", [(False, True, 8192), (True, True, 0), (True, False, 8192)]
)
def test_preallocation(tmp_path, monkeypatch, enabled, allocated, expected):
    monkeypatch.setattr(space, "DOWNLOAD_DISK_PATH", str(tmp_path))
    monkeypatch.setattr(space, "QBIT_PREALLOCATE_DISK_SPACE", enabled)
    with (tmp_path / "file").open("wb") as f:
        if allocated:
            f.write(b"A" * 8192)
        else:
            f.truncate(8192)
    assert space.additional_bytes({"save_path": tmp_path}, 8192, [dict(name="file", size=8192)]) == expected


def test_reserve_until_start_confirmed(monkeypatch):
    job(initial_status="queued_space")
    db.upsert_job("b", "movie", "B", "B", initial_status="queued_space")
    torrents = [dict(hash=k, state="stoppedDL", amount_left=500) for k in ["abc", "b"]]
    monkeypatch.setattr(qbit, "list_torrents", lambda: torrents)
    start = Mock()
    monkeypatch.setattr(qbit, "start_torrent", start)
    monkeypatch.setattr(watcher, "get_available_download_bytes", lambda **kwargs: dict(available=750))
    watcher.run_auto_import_once()
    db.init_db()
    watcher.run_auto_import_once()
    assert db.get_job_by_hash("abc")["reserved_bytes"] == 500
    assert not db.get_job_by_hash("b")["reserved_bytes"]
    torrents[0]["state"] = "downloading"
    watcher.run_auto_import_once()
    assert db.get_job_by_hash("abc")["status"] == "waiting"


@pytest.mark.parametrize(
    "state", ["checkingUP", "checkingDL", "moving", "error", "missingFiles", "unknown", "allocating"]
)
def test_recheck_before_publication(tmp_path, monkeypatch, state):
    job()
    initial = dict(hash="abc", state="uploading", progress_raw=1, content_path=str(season(tmp_path)))
    monkeypatch.setattr(qbit, "list_torrents", lambda: [initial])
    monkeypatch.setattr(qbit, "get_torrent_by_hash", lambda key: dict(initial, state=state))
    watcher.run_auto_import_once()
    assert not db.list_history() and db.list_jobs()[0]["status"] == "waiting"


@pytest.mark.parametrize("layout", ["configured", "custom", "missing", "folder", "no_content"])
def test_wait_for_qbit_final_location(tmp_path, monkeypatch, layout):
    pending = tmp_path / "InComplete"
    final = tmp_path / "Complete" / "Movies"
    pending.mkdir()
    final.mkdir(parents=True)
    source = pending / "Film.mkv"
    if layout == "folder":
        source = pending / "Film"
        source.mkdir()
        (source / "Film.mkv").write_bytes(b"movie")
    else:
        source.write_bytes(b"movie")
    completed = final / source.name
    monkeypatch.setattr(config, "DELETE_SOURCE_AFTER_IMPORT", False)
    monkeypatch.setattr(config, "QBIT_INCOMPLETE_PATH", str(pending if layout != "custom" else tmp_path / "temp"))
    monkeypatch.setattr(config, "QBIT_COMPLETE_PATH", str(final.parent))
    jid = db.upsert_job("abc", "movie", "Film", "Film")
    torrent = dict(hash="abc", name=source.name, state="uploading", progress_raw=1, amount_left=0,
                   content_path=str(source), download_path=str(pending), save_path=str(final), size=5)
    if layout == "configured":
        torrent.update(download_path="", save_path="")
    if layout == "no_content":
        torrent["content_path"] = ""
    if layout in ("missing", "no_content"):
        source.rename(completed)
    monkeypatch.setattr(qbit, "list_torrents", lambda: [torrent])
    monkeypatch.setattr(qbit, "get_torrent_by_hash", lambda key: torrent)
    files = Mock(return_value=[dict(index=0, name="Film/Film.mkv", selected=True, is_downloaded=True, size=5)])
    monkeypatch.setattr(qbit, "list_torrent_files_no_pause", files)
    for _ in range(config.JOB_RETRY_LIMIT + 1):
        watcher.run_auto_import_once()
        waiting = db.get_job_by_id(jid)
        assert waiting["status"] == "waiting" and waiting["attempts"] == 0
        assert "qBittorrent" in waiting["error"] and not manager.read_plan(jid)
    files.assert_not_called()
    assert not db.list_history() and not (tmp_path / "movies").exists()
    if source.exists():
        source.rename(completed)
    torrent["content_path"] = str(completed)
    watcher.run_auto_import_once()
    watcher.run_auto_import_once()
    assert not db.list_jobs() and len(db.list_history()) == 1
    item = db.list_history()[0]["details"]["result"]["imported_items"][0]
    assert Path(item["source"]).is_relative_to(final) and Path(item["target"]).read_bytes() == b"movie"


def test_magnet_identity():
    parse = downloads.extract_info_hash_from_magnet
    key = "abcdef01" * 5
    encoded = base64.b32encode(bytes.fromhex(key)).decode()
    assert parse("magnet:?xt=urn:btih:" + encoded) == key
    assert not parse("magnet:?xt=urn:btih:" + key + "&xt=urn:btih:" + "0" * 40)


@pytest.mark.parametrize("version,native", [((2, 8, 0), False), ((2, 11, 4), True)])
def test_magnet_stop_condition(monkeypatch, version, native):
    monkeypatch.setattr(qbit, "web_api_version", lambda: version)
    post = Mock()
    monkeypatch.setattr(qbit, "qbit_post", post)
    qbit.add_magnet("magnet:?xt=urn:btih:" + "1" * 40)
    assert ("stopCondition" in post.call_args.kwargs["data"]) == native


def test_reordered_selection(monkeypatch):
    monkeypatch.setattr(qbit, "ensure_stopped", Mock())
    monkeypatch.setattr(qbit, "set_file_priority", Mock())
    files = [dict(index=7, selected=True), dict(index=3, selected=False)]
    monkeypatch.setattr(qbit, "list_torrent_files_no_pause", Mock(side_effect=[files, files[::-1]]))
    assert qbit.select_torrent_files("a", [7]) == [7]


def test_ten_sse_clients(monkeypatch):
    load = Mock(return_value=[{"hash": "abc"}])
    monkeypatch.setattr(events, "list_torrents", load)
    monkeypatch.setattr(events, "_snapshot", {})
    monkeypatch.setattr(events, "_snapshot_time", 0)

    def connect(_):
        return TestClient(main.app).get("/api/events?once=true").text

    with ThreadPoolExecutor(10) as pool:
        results = list(pool.map(connect, range(10)))
    assert len(set(results)) == 1 and load.call_count == 1
    previous = events.event_snapshot()["torrents_updated"]
    events._snapshot_time = 0
    load.side_effect = RuntimeError("offline")
    assert events.event_snapshot()["torrents"] is None
    assert events.event_snapshot()["torrents_updated"] == previous


@pytest.mark.parametrize("auto,expected", [(True, "tv"), (False, "movie")])
def test_tmdb_choice_and_failure(monkeypatch, auto, expected):
    async def offline(query, media_type, **kwargs):
        raise RuntimeError("offline")

    monkeypatch.setattr(downloads, "search_tmdb", offline)
    response = TestClient(main.app).post(
        "/api/analyze",
        data={
            "auto_type": auto,
            "media_type": "movie",
            "magnet": "magnet:?xt=urn:btih:" + "2" * 40 + "&dn=Series.S01E02",
        },
    )
    assert response.json()["tmdb_type"] == expected
    assert response.json()["tmdb_state"] == "unavailable"


@pytest.mark.parametrize(
    "field,value", [("default_track", False), ("forced_track", True), ("language", "eng"), ("name", "other")]
)
def test_verify_mux_detects_changes(field, value):
    track = dict(
        id=0, name="Track", language="rus", language_ietf="ru", default_track=True, forced_track=False
    )
    original = dict(video_tracks=[], audio_tracks=[], subtitle_tracks=[track])
    output = dict(original, subtitle_tracks=[dict(track, **{field: value})])
    with pytest.raises(ValueError):
        muxer.verify_tracks(original, output, {"keep_internal_subtitle_ids": [0]}, [], [])


def test_real_external_flags_and_failed_repeat(tmp_path, monkeypatch):
    source = tmp_path / "sub.srt"
    source.write_text("1\n00:00:00,000 --> 00:00:01,000\nHi\n")
    root = tmp_path / "stage"
    root.mkdir()
    subprocess.run(["mkvmerge", "-o", str(root / "E01.mkv"), str(source)], check=True)
    source.rename(root / "E01.srt")
    group = muxer.scan_release(root)["subtitle_groups"][0]
    settings = {
        "keep_internal_subtitle_ids": [0],
        "default_subtitle_track_spec": [1, 0],
        "subtitles": [{"group_id": group["id"], "language": "rus", "is_forced": True}],
    }
    result = asyncio.run(muxer.mux_release_async(root, settings))
    target = Path(result["items"][0]["output"])
    before = target.read_bytes()

    async def fail(*args, **kwargs):
        raise RuntimeError("disk failure")

    monkeypatch.setattr(muxer, "run_cmd_async_with_progress", fail)
    with pytest.raises(RuntimeError):
        asyncio.run(muxer.mux_release_async(root, settings))
    assert target.read_bytes() == before
    tracks = muxer.inspect_file_with_mkvmerge(target)["subtitle_tracks"]
    assert not tracks[0]["default_track"] and tracks[1]["default_track"] and tracks[1]["forced_track"]


@pytest.mark.asyncio
async def test_subprocess_timeout(monkeypatch):
    monkeypatch.setattr(config, "MUX_TIMEOUT_SECONDS", 0.2)
    with pytest.raises(TimeoutError):
        await muxer.run_cmd_async_with_progress(
            [sys.executable, "-c", "import time;time.sleep(10)"], job_id=1, tracker=None
        )


def test_no_unconfirmed_file_deletion(monkeypatch):
    delete = Mock(return_value={"status": "ok"})
    monkeypatch.setattr(main.torrents, "delete_torrent", delete)
    monkeypatch.setattr(main.torrents, "list_torrent_files", lambda key: [{"name": "E01.mkv"}])
    client = TestClient(main.app)
    url = "/api/torrents/abc?delete_files=true"
    assert client.delete(url).status_code == 409
    assert client.request("DELETE", url, json=["E02.mkv"]).status_code == 409
    delete.assert_not_called()
    assert client.request("DELETE", url, json=["E01.mkv"]).status_code == 200
    delete.assert_called_once()


def test_selective_job_never_imports_unconfirmed_ids(tmp_path, monkeypatch):
    j = job(file_selection_required=True)
    db.claim_job(j["id"], "waiting_files", "selecting")
    db.init_db()
    torrent = dict(hash="abc", state="stoppedUP", progress_raw=1, content_path=str(season(tmp_path)))
    monkeypatch.setattr(qbit, "list_torrents", lambda: [torrent])
    watcher.run_auto_import_once()
    assert db.list_jobs()[0]["status"] == "waiting_files" and not db.list_history()


def test_cannot_start_again_before_confirmation():
    job(initial_status="mux_review")
    db.claim_job(1, "mux_review", "muxing")
    with pytest.raises(db.JobConflict):
        db.claim_job(1, "mux_review", "importing")


def test_last_file_cancel(tmp_path, monkeypatch):
    source = season(tmp_path, 1)
    publish = importer.import_file

    def cancel_after_publish(*args):
        result = publish(*args)
        assert TestClient(main.app).post("/api/jobs/1/cancel-import").status_code == 200
        return result

    monkeypatch.setattr(config, "IMPORT_MODE", "move")
    monkeypatch.setattr(importer, "import_file", cancel_after_publish)
    with pytest.raises(ValueError):
        manager.create_plan(job(initial_status="importing"), source, "normal_auto_import")
    assert db.list_jobs()[0]["status"] == "error" and not db.list_history()
    assert (source / "S01E01.mkv").exists()
    monkeypatch.setattr(importer, "import_file", publish)
    assert TestClient(main.app).post("/api/jobs/1/retry").status_code == 200
    assert len(db.list_history()) == 1 and not list(source.glob("*.mkv"))


def test_restart_after_publish_before_journal(tmp_path, monkeypatch):
    source = season(tmp_path, 1)
    with monkeypatch.context() as m:
        m.setattr(importer, "sync_directory", Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            manager.create_plan(job(initial_status="importing"), source, "normal_auto_import")
    assert db.list_jobs()[0]["progress"]["done_files"] == 0
    assert len(list((tmp_path / "shows").rglob("*.mkv"))) == 1
    db.init_db()
    monkeypatch.setattr(importer.shutil, "copy2", Mock(side_effect=AssertionError))
    manager.resume_pending()
    assert len(db.list_history()) == 1


def interrupted_movie(tmp_path, monkeypatch, method="copy"):
    incomplete = tmp_path / "InComplete"
    incomplete.mkdir()
    source = incomplete / "Film.mkv"
    source.write_bytes(b"movie")
    current = tmp_path / source.name
    jid = db.upsert_job("abc", "movie", "Film", "Film", initial_status="importing")
    monkeypatch.setattr(config, "IMPORT_MODE", method)
    monkeypatch.setattr(config, "DELETE_SOURCE_AFTER_IMPORT", False)
    with monkeypatch.context() as m:
        m.setattr(importer, "import_file", Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            manager.create_plan(db.get_job_by_id(jid), source, "normal_auto_import")
    target = Path(manager.read_plan(jid)["items"][0]["target"])
    db.set_job_status_by_id(jid, "error", "No such file or directory")
    db.init_db()
    source.rename(current)
    torrent = dict(hash="abc", content_path=str(current), state="uploading", progress_raw=1, amount_left=0, size=5)
    lookup = Mock(return_value=torrent)
    monkeypatch.setattr(qbit, "get_torrent_by_hash", lookup)
    return jid, source, current, target, lookup


@pytest.mark.parametrize("method", ["copy", "move", "hardlink"])
def test_retry_after_qbit_move(tmp_path, monkeypatch, method):
    jid, source, current, target, lookup = interrupted_movie(tmp_path, monkeypatch, method)
    client = TestClient(main.app)
    assert client.post(f"/api/jobs/{jid}/retry").status_code == 200
    lookup.assert_called_once_with("abc")
    assert target.read_bytes() == b"movie" and not source.exists()
    assert current.exists() == (method != "move")
    if method == "hardlink":
        assert target.samefile(current)
    db.init_db()
    watcher.run_auto_import_once()
    assert client.post(f"/api/jobs/{jid}/retry").status_code == 409
    assert len(db.list_history()) == 1 and not db.list_jobs()
    imported = db.list_history()[0]["details"]["result"]["imported_items"]
    assert len(imported) == 1 and imported[0]["source"] == str(current)


@pytest.mark.parametrize("case", [
    "moving", "incomplete", "different_inode", "changed", "symlink", "missing", "directory",
    "no_parent", "no_path", "size_mismatch", "offline",
])
def test_retry_rejects_unverified_source(tmp_path, monkeypatch, case):
    jid, source, current, target, lookup = interrupted_movie(tmp_path, monkeypatch)
    torrent = lookup.return_value
    if case == "different_inode":
        original = current.rename(tmp_path / "other")
        importer.shutil.copy2(original, current)
    elif case == "changed":
        modified = current.stat().st_mtime_ns + 10**9
        os.utime(current, ns=(modified, modified))
    elif case == "symlink":
        original = current.rename(tmp_path / "other")
        current.symlink_to(original)
    elif case == "directory":
        current.rename(tmp_path / "other")
        current.mkdir()
    elif case == "no_parent":
        source.parent.rmdir()
    elif case == "no_path":
        torrent.update(content_path="", name=current.name, save_path=str(tmp_path))
    elif case == "moving":
        torrent["state"] = "moving"
    elif case == "incomplete":
        torrent.update(progress_raw=0.99, amount_left=1)
    elif case == "size_mismatch":
        torrent["size"] += 1
    elif case == "offline":
        lookup.side_effect = RuntimeError("offline")
    elif case == "missing":
        lookup.return_value = None
    assert TestClient(main.app).post(f"/api/jobs/{jid}/retry").status_code == 200
    lookup.assert_called_once_with("abc")
    assert not target.exists() and not db.list_history() and current.exists()
    assert manager.read_plan(jid)["items"][0]["source"] == str(source)
    expected = "resume_import" if case == "moving" else "retry_pending"
    assert db.get_job_by_id(jid)["status"] == expected


def test_old_plan_waits_even_while_incomplete_file_exists(tmp_path, monkeypatch):
    jid, source, current, target, lookup = interrupted_movie(tmp_path, monkeypatch, "move")
    current.rename(source)
    monkeypatch.setattr(config, "QBIT_INCOMPLETE_PATH", str(source.parent))
    lookup.return_value.update(content_path=str(source), save_path=str(current.parent))
    assert TestClient(main.app).post(f"/api/jobs/{jid}/retry").status_code == 200
    assert source.exists() and not target.exists() and not db.list_history()
    assert db.get_job_by_id(jid)["status"] == "resume_import"
    source.rename(current)
    watcher.run_auto_import_once()
    assert current.exists() and not target.exists() and not db.list_history()
    lookup.return_value["content_path"] = str(current)
    db.init_db()
    watcher.run_auto_import_once()
    assert target.read_bytes() == b"movie" and not current.exists()
    assert len(db.list_history()) == 1 and not db.list_jobs()


def test_relocated_source_persisted_before_publication(tmp_path, monkeypatch):
    jid, source, current, target, lookup = interrupted_movie(tmp_path, monkeypatch)
    monkeypatch.setattr(config, "JOB_RETRY_DELAY_SECONDS", 0)
    with monkeypatch.context() as m:
        m.setattr(importer, "import_file", Mock(side_effect=FileNotFoundError(current)))
        assert TestClient(main.app).post(f"/api/jobs/{jid}/retry").status_code == 200
    assert db.get_job_by_id(jid)["status"] == "retry_pending"
    assert manager.read_plan(jid)["items"][0]["source"] == str(current)
    assert not source.exists() and not target.exists() and not db.list_history()
    db.init_db()
    watcher.run_auto_import_once()
    lookup.assert_called_once_with("abc")
    assert target.read_bytes() == current.read_bytes() and len(db.list_history()) == 1


@pytest.mark.parametrize("staged", [False, True])
def test_missing_staged_or_multi_file_source_never_relocated(tmp_path, monkeypatch, staged):
    folder = season(tmp_path, 1 if staged else 2)
    j = job(initial_status="importing")
    with monkeypatch.context() as m:
        m.setattr(importer, "import_file", Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            manager.create_plan(j, folder, "selective_staging" if staged else "normal_auto_import", folder if staged else None)
    source = folder / "S01E01.mkv"
    current = source.rename(tmp_path / source.name)
    lookup = Mock()
    monkeypatch.setattr(qbit, "get_torrent_by_hash", lookup)
    db.init_db()
    manager.resume_pending()
    lookup.assert_not_called()
    assert current.exists() and not db.list_history() and not (tmp_path / "shows").exists()
    assert db.get_job_by_id(j["id"])["status"] == "error"


def test_cancel_during_qbit_lookup(tmp_path, monkeypatch):
    jid, source, current, target, lookup = interrupted_movie(tmp_path, monkeypatch, "move")
    client = TestClient(main.app)

    def cancel(key):
        assert client.post(f"/api/jobs/{jid}/cancel-import").status_code == 200
        return lookup.return_value

    lookup.side_effect = cancel
    assert client.post(f"/api/jobs/{jid}/retry").status_code == 200
    assert db.get_job_by_id(jid)["status"] == "error"
    assert manager.read_plan(jid)["items"][0]["source"] == str(source)
    assert current.exists() and not target.exists() and not db.list_history()


def test_replaced_source_before_retry(tmp_path, monkeypatch):
    source = season(tmp_path, 1)
    with monkeypatch.context() as m:
        m.setattr(importer, "import_file", Mock(side_effect=SystemExit))
        with pytest.raises(SystemExit):
            manager.create_plan(job(initial_status="importing"), source, "normal_auto_import")
    original = source / "S01E01.mkv"
    replacement = source / "other"
    importer.shutil.copy2(original, replacement)
    replacement.replace(original)
    db.init_db()
    manager.resume_pending()
    assert db.list_jobs()[0]["status"] == "error" and not db.list_history()
    assert original.exists() and not (tmp_path / "shows").exists()


def test_history_transaction_failure(tmp_path, monkeypatch):
    source = season(tmp_path, 1)
    manager.staging.register(1, source / 'S01E01.mkv')
    job(initial_status="needs_mux")
    db.set_mux_info("abc", "needs_mux", str(source))
    with closing(db.get_conn()) as conn, conn:
        conn.execute("""CREATE TRIGGER fail BEFORE INSERT ON import_history
                        BEGIN SELECT RAISE(ABORT,'full'); END""")
    client = TestClient(main.app)
    assert client.post("/api/jobs/1/skip-mux").status_code == 409
    assert source.exists() and not db.list_history() and db.get_job_by_id(1)["status"] == "error"
    with closing(db.get_conn()) as conn, conn:
        assert not conn.execute("SELECT * FROM cleanup_queue").fetchall()
        conn.execute("DROP TRIGGER fail")
    assert client.post("/api/jobs/1/retry").status_code == 200
    assert not source.exists() and len(db.list_history()) == 1


def test_copy_publication_race(tmp_path):
    target = tmp_path / "published"

    def publish(data):
        source = tmp_path / data
        source.write_text(data)
        try:
            importer.import_file(source, target, "copy")
            return data
        except FileExistsError:
            return None

    with ThreadPoolExecutor(2) as pool:
        winners = list(filter(None, pool.map(publish, ["A", "B"])))
    assert winners == [target.read_text()]
    assert (tmp_path / "A").exists() and (tmp_path / "B").exists()


def test_shared_qbit_folder_without_explicit_selection(tmp_path, monkeypatch):
    source = season(tmp_path, 2)
    j = job(initial_status="checking")
    torrent = dict(hash="abc", content_path=str(source))
    files = [
        dict(name=p.name, selected=i == 0, size=1, index=i, is_downloaded=True)
        for i, p in enumerate(sorted(source.iterdir()))
    ]
    monkeypatch.setattr(qbit, "list_torrent_files_no_pause", lambda key: files)
    monkeypatch.setattr(watcher, "STAGING_PATH", str(tmp_path))
    monkeypatch.setattr(config, "IMPORT_MODE", "move")
    prepare = Mock(wraps=watcher.prepare_stage)
    monkeypatch.setattr(watcher, "prepare_stage", prepare)
    watcher.process_completed(j, torrent)
    prepare.assert_called_once()
    assert len(list(source.glob("*.mkv"))) == 2
    assert [p.read_bytes() for p in (tmp_path / "shows").rglob("*.mkv")] == [b"\x01"]


def test_corrupt_stage_not_imported(tmp_path, monkeypatch):
    source = season(tmp_path, 1)
    monkeypatch.setattr(watcher, "STAGING_PATH", str(tmp_path / "stage"))
    monkeypatch.setattr(watcher.shutil, "copy2", lambda src, dst: dst.write_bytes(b"x"))
    with pytest.raises(ValueError, match='Копирование прервано'):
        watcher.prepare_stage(job(), {}, [(source / "S01E01.mkv", Path("episode.mkv"))])
    db.init_db()
    interrupted = db.get_job_by_id(1)
    assert interrupted['status'] == 'error' and not db.list_history()
    assert Path(interrupted['staging_path']).exists()


def test_qbit_changed_priorities(monkeypatch):
    job(file_selection_required=True)
    db.set_file_selection_result(1, [2], "queued_space")
    monkeypatch.setattr(space, "list_torrent_files_no_pause", lambda key: [dict(index=2, selected=False)])
    monkeypatch.setattr(qbit, "start_torrent", Mock(side_effect=AssertionError))
    watcher.process_job(db.get_job_by_id(1), dict(state="stoppedDL"), [10000])
    current = db.get_job_by_id(1)
    assert current["status"] == "waiting_files" and not current["file_selection_done"]
    db.set_file_selection_result(1, [2], "waiting")
    monkeypatch.setattr(qbit, "list_torrent_files_no_pause", space.list_torrent_files_no_pause)
    watcher.process_completed(db.get_job_by_id(1), dict(hash="abc", content_path=__file__))
    assert db.get_job_by_id(1)["status"] == "waiting_files" and not db.list_history()


def test_qbit_http_200_failure(monkeypatch):
    session = Mock()
    session.post.return_value = Mock(status_code=200, text="Fails.")
    monkeypatch.setattr(qbit, "get_session", lambda: session)
    with pytest.raises(RuntimeError):
        qbit.add_torrent_file(b"invalid")


def test_metadata_stop_retries_without_page(monkeypatch):
    job(file_selection_required=True, initial_status="metadata")
    monkeypatch.setattr(qbit, "list_torrent_files_no_pause", Mock(side_effect=[[], [{}], [{}]]))
    monkeypatch.setattr(qbit, "ensure_stopped", Mock(side_effect=[RuntimeError("timeout"), None]))
    for expected in ["metadata", "metadata", "waiting_files"]:
        watcher.stop_metadata()
        assert db.get_job_by_id(1)["status"] == expected


def test_magnet_reverse_order_and_duplicate(monkeypatch):
    client = TestClient(main.app)
    monkeypatch.setattr(downloads, "get_torrent_by_hash", lambda key: None)
    monkeypatch.setattr(downloads, "add_magnet", Mock(return_value={}))
    monkeypatch.setattr(watcher, "run_auto_import_once", Mock())

    def add(key):
        return client.post(
            "/api/add-selective",
            data={"media_type": "movie", "title": key, "magnet": "magnet:?xt=urn:btih:" + key * 40},
        )

    with ThreadPoolExecutor(2) as pool:
        assert all(r.status_code == 200 for r in pool.map(add, ["a", "b"]))
    assert add("a").status_code == 409
    monkeypatch.setattr(qbit, "list_torrent_files_no_pause", lambda key: [{}] if key == "b" * 40 else [])
    monkeypatch.setattr(qbit, "ensure_stopped", Mock())
    watcher.stop_metadata()
    assert db.get_job_by_hash("b" * 40)["status"] == "waiting_files"
    assert db.get_job_by_hash("a" * 40)["status"] == "metadata"


def test_manual_mapping_unique(tmp_path):
    mapping = {"E01.mkv": "sub.srt", "E02.mkv": "sub.srt"}
    group = {"files": [tmp_path / "sub.srt"], "mapping": mapping, "used": set()}
    assert muxer.resolve_track(group, tmp_path, tmp_path / "E01.mkv", 0) == tmp_path / "sub.srt"
    with pytest.raises(ValueError):
        muxer.resolve_track(group, tmp_path, tmp_path / "E02.mkv", 1)
    unnamed = [tmp_path / "Alpha.srt", tmp_path / "Beta.srt"]
    order = muxer.build_order_map(unnamed)
    assert muxer.match_external_file(tmp_path / "E01.mkv", 0, unnamed, {}, order) is None
    assert muxer.match_external_file(tmp_path / "Beta.mkv", 0, unnamed, {}, order) == unnamed[1]


def test_two_season_mux_preserves_folder(tmp_path):
    subtitle = tmp_path / "sample.srt"
    subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\nText\n")
    for season_id in (1, 2):
        folder = tmp_path / f"Season {season_id}"
        folder.mkdir()
        subprocess.run(["mkvmerge", "-o", str(folder / "E01.mkv"), str(subtitle)], check=True)
    result = asyncio.run(muxer.mux_release_async(tmp_path, {"keep_internal_subtitle_ids": [0]}))
    preview = importer.preview_import_from_path(result["result_dir"], "tv", {"title": "Title"})
    assert [item["season"] for item in preview["items"]] == [1, 2]


def test_mux_layout_mismatch_before_output(tmp_path, monkeypatch):
    source = season(tmp_path)
    with monkeypatch.context() as m:
        m.setenv("PATH", str(tmp_path))
        with pytest.raises(RuntimeError, match="binary not found"):
            asyncio.run(muxer.mux_release_async(source, {}))
    assert not (source / "Result").exists()

    def inspect(video):
        return dict(video_tracks=[], audio_tracks=[dict(id=int(video.stem[-1]))], subtitle_tracks=[])

    monkeypatch.setattr(muxer, "inspect_file_with_mkvmerge", inspect)
    with pytest.raises(ValueError):
        asyncio.run(muxer.mux_release_async(source, {}))
    assert not (source / "Result").exists()


@pytest.mark.asyncio
async def test_mux_workers_bounded_and_released(monkeypatch, tmp_path):
    active = peak = 0

    async def attempt(path, tracks, jid, tracker):
        nonlocal active, peak
        tracker.start_job(jid, 1)
        active += 1
        peak = max(active, peak)
        await asyncio.sleep(0)
        active -= 1
        return {"warnings": ["warning"], "result_dir": "result"}

    update = Mock()
    monkeypatch.setattr(muxer.stage_files, 'commit_mux', update)
    monkeypatch.setattr(muxer, "mux_release_async", attempt)
    monkeypatch.setattr(muxer, "_slots", asyncio.Semaphore(2))
    await asyncio.gather(*(muxer.run_mux_job_async(jid, tmp_path, {}) for jid in range(100)))
    assert peak == 2 and update.call_count == 100
    assert all(call.args[1]['warnings'] == ['warning'] for call in update.call_args_list)
    assert all(muxer.get_mux_progress(jid) is None for jid in range(100))


@pytest.mark.asyncio
async def test_cancel_mux_restores_review(tmp_path, monkeypatch):
    monkeypatch.setattr(main, 'start_watcher', lambda: None)
    monkeypatch.setattr(main, 'mux_tasks', {})
    pidfile = tmp_path / 'child.pid'

    async def wait(*args):
        await muxer.run_cmd_async_with_progress([
            sys.executable, '-c',
            'import os,time,sys; from pathlib import Path; Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(30)',
            str(pidfile),
        ])

    monkeypatch.setattr(muxer, "mux_release_async", wait)
    async with main.lifespan(main.app):
        job(initial_status="muxing")
        main.mux_tasks[1] = asyncio.create_task(muxer.run_mux_job_async(1, tmp_path, {}, "previous"))
        async with asyncio.timeout(5):
            while not pidfile.exists() or not pidfile.stat().st_size:
                await asyncio.sleep(0.01)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pidfile.read_text()), 0)
    current = db.get_job_by_id(1)
    assert current["status"] == "mux_review" and current["mux_result_path"] == "previous"


def test_disk_reservations_released_on_error(tmp_path, monkeypatch):
    monkeypatch.setattr(space.shutil, "disk_usage", lambda path: Mock(free=100))
    with pytest.raises(space.MediaSpaceError):
        with space.reserve_media(tmp_path / "stage", 60):
            with space.reserve_media(tmp_path / "library", 50):
                pytest.fail("Over-reservation")
    with space.reserve_media(tmp_path / "library", 100):
        assert (tmp_path / "library").exists()


def test_add_crash_before_response():
    job(initial_status="adding", resume_status="metadata", file_selection_required=True)
    db.init_db()
    assert db.get_job_by_id(1)["status"] == "metadata"


def test_zero_unknown_and_repeated_traffic():
    assert space.get_torrent_remaining_bytes({"amount_left": 0}) == 0
    assert space.get_torrent_remaining_bytes({"size": 0}) is None
    assert space.get_torrent_remaining_bytes({"size": 100, "progress_raw": 0.5, "downloaded": 200}) == 50


def test_download_missing_selection(monkeypatch):
    monkeypatch.setattr(space, "list_torrent_files_no_pause", lambda key: [dict(index=1, size=100, selected=True)])
    with pytest.raises(ValueError):
        space.calculate_selected_files_size("abc", [1, 2])
    with pytest.raises(ValueError):
        space.validate_selection([dict(index=1, selected=True)] * 2, [1])


@pytest.mark.parametrize("code", [1, 2])
def test_mkvmerge_return_codes(tmp_path, monkeypatch, code):
    source = season(tmp_path, 1)

    async def run(cmd, **kw):
        Path(cmd[cmd.index("-o") + 1]).write_bytes(b"output")
        return dict(returncode=code, stdout="", stderr="mux message")

    monkeypatch.setattr(muxer, "run_cmd_async_with_progress", run)
    monkeypatch.setattr(
        muxer,
        "inspect_file_with_mkvmerge",
        lambda p: dict(video_tracks=[dict(id=0)], audio_tracks=[], subtitle_tracks=[]),
    )
    job(initial_status="muxing")
    asyncio.run(muxer.run_mux_job_async(1, source, {}))
    current = db.get_job_by_id(1)
    assert current["status"] == ("mux_review" if code == 1 else "needs_mux")
    assert "mux message" in current["error"]
    assert muxer.has_result_files(source) == (code == 1)


def test_auto_category_precedence(monkeypatch):
    monkeypatch.setattr(main.jobs, "get_torrent_by_hash", lambda key: dict(category="serials"))
    client = TestClient(main.app)
    for key, choice, expected in [("a", "auto", "tv"), ("b", "movie", "movie")]:
        response = client.post("/api/jobs", data=dict(torrent_hash=key, media_type=choice, title="Movie"))
        assert response.status_code == 200 and db.get_job_by_hash(key)["media_type"] == expected
    data = client.get("/api/clean-title", params=dict(title="Show.S01E02", category="other")).json()
    assert not data["category_type"] and data["recommended_media_type"] == "tv"


def test_responsive_during_slow_sse(monkeypatch):
    from threading import Event

    entered, release = Event(), Event()

    def slow():
        entered.set()
        assert release.wait(timeout=5)
        return []

    monkeypatch.setattr(events, "_snapshot", {})
    monkeypatch.setattr(events, "_snapshot_time", 0)
    monkeypatch.setattr(events, "list_torrents", slow)
    monkeypatch.setattr(main, "start_watcher", lambda: None)
    with TestClient(main.app) as client, ThreadPoolExecutor(2) as pool:
        request = pool.submit(client.get, "/api/events?once=true")
        try:
            assert entered.wait(timeout=2)
            health = pool.submit(client.get, "/api/health").result(timeout=2)
            assert health.status_code == 200 and not request.done()
        finally:
            release.set()
        assert request.result().status_code == 200


def test_ambiguous_movie_requires_one_choice(tmp_path):
    jid = db.upsert_job("movie", "movie", "Original", "Original", initial_status="importing")
    result = manager.create_plan(db.get_job_by_id(jid), season(tmp_path), "normal_auto_import")
    assert result["status"] == "import_review"
    client = TestClient(main.app)
    url = f"/api/jobs/{jid}/plan"
    data = dict(revision=0, confirm=True, items=[{}, dict(episode_title="Other")])
    assert client.post(url, json=data).status_code == 422
    data["items"][0]["included"] = False
    assert client.post(url, json=data).status_code == 200
    assert (tmp_path / "movies" / "Other.mkv").read_bytes() == b"\x02"
    assert db.list_history()[0]["plex_title"] == "Other"


def test_queued_checking_is_not_start_confirmation(monkeypatch):
    job(initial_status="queued_space")
    db.reserve_start(1, 100)
    watcher.process_job(db.get_job_by_id(1), dict(state="checkingDL", amount_left=100), [200])
    current = db.get_job_by_id(1)
    assert current["status"] == "queued_space" and current["reserved_bytes"] == 100


def test_cleanup_preserves_changed_mux_target(tmp_path, monkeypatch):
    stage = season(tmp_path, 1)
    manager.staging.register(1, stage / 'S01E01.mkv')
    monkeypatch.setattr(config, "STAGING_CLEANUP_RETRY_SECONDS", 0)
    with monkeypatch.context() as m:
        m.setattr(manager.staging, 'remove_owned', Mock(side_effect=OSError('busy')))
        manager.create_plan(job(initial_status="importing"), stage, "skip_mux", stage)
    published = next((tmp_path / "shows").rglob("*.mkv"))
    published.write_bytes(b"X")
    manager.run_cleanup()
    assert stage.exists() and (stage / "S01E01.mkv").read_bytes() == b"\x01"


def test_cross_device_move(tmp_path, monkeypatch):
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir="/dev/shm") as second_disk:
        assert Path(second_disk).stat().st_dev != tmp_path.stat().st_dev
        monkeypatch.setattr(importer, "TV_PATH", second_disk)
        monkeypatch.setattr(config, "IMPORT_MODE", "move")
        source = season(tmp_path, 1)
        manager.create_plan(job(initial_status="importing"), source, "normal_auto_import")
        item = db.list_history()[0]["details"]["result"]["imported_items"][0]
        assert item["method"] == "copy_fallback" and Path(item["target"]).read_bytes() == b"\x01"
        assert not Path(item["source"]).exists()
