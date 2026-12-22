"""Kill the importer after publishing episode 17 and before its journal update."""

import os
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path.cwd()))


def worker():
    import database as db
    import importer
    from services import import_manager

    db.init_db()
    root = Path(os.environ["WATCH_PATH"])
    jid = db.upsert_job("test", "tv", "Test", "Test", initial_status="importing")
    publish = importer.import_file

    def interrupted(source, target, method):
        result = publish(source, target, method)
        if source.name == "S01E17.mkv":
            os.kill(os.getpid(), signal.SIGKILL)
        return result

    importer.import_file = interrupted
    import_manager.create_plan(db.get_job_by_id(jid), root, "normal_auto_import")


def test_crash(root):
    source = root / "input"
    source.mkdir()
    for i in range(1, 25):
        (source / f"S01E{i:02}.mkv").write_bytes(bytes([i]) * 1024)
    os.environ.update(
        WATCH_PATH=str(source),
        TV_PATH=str(root / "tv"),
        IMPORT_MODE="copy",
        MIN_FREE_MEDIA_SPACE_GB="0",
        DB_PATH=str(root / "jobs.db"),
    )
    child = subprocess.run([sys.executable, __file__, "worker"])
    assert child.returncode == -signal.SIGKILL
    import database as db
    import watcher

    assert db.list_jobs()[0]["progress"]["done_files"] == 16
    published = {p: p.stat().st_ino for p in (root / "tv").rglob("*.mkv")}
    assert len(published) == 17 and not db.list_history()
    for _ in range(2):
        db.init_db()
        watcher.run_auto_import_once()
    assert all(p.stat().st_ino == inode for p, inode in published.items())
    assert len(db.list_history()) == 1 and not db.list_jobs()
    results = db.list_history()[0]["details"]["result"]["imported_items"]
    assert len(results) == 24
    for item in results:
        assert Path(item["source"]).read_bytes() == Path(item["target"]).read_bytes()
    print("SIGKILL after publication 17/24: 17 inodes retained, 24 verified, one history record")


if __name__ == "__main__":
    if sys.argv[1:] == ["worker"]:
        worker()
    else:
        with TemporaryDirectory() as root:
            test_crash(Path(root))
