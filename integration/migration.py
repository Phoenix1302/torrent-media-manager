"""Exercise the v1.2.1 schema on a throwaway database, without touching server data."""

import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path.cwd() / "app"))
import database

with TemporaryDirectory() as temp:
    legacy = Path(temp) / "legacy.py"
    legacy.write_bytes(
        subprocess.check_output(
            ["git", "-c", f"safe.directory={Path.cwd()}", "show", f"{sys.argv[1] if len(sys.argv)>1 else 'v1.2.1'}:app/database.py"]
        )
    )
    sys.path.insert(0, temp)
    import legacy

    legacy.DB_PATH = database.DB_PATH = temp + "/test.db"
    legacy.init_db()
    states = {
        "waiting_files": "waiting_files",
        "queued_space": "queued_space",
        "staging": "waiting",
        "needs_mux": "needs_mux",
        "muxing": "needs_mux",
        "mux_review": "mux_review",
        "importing": "error",
        "error": "error",
    }
    for name in states:
        jid = legacy.upsert_job(name, "tv", name, name, file_selection_required=name == "waiting_files")
        legacy.set_job_status_by_id(jid, name)
    legacy.record_import_history({"torrent_hash": "old", "title": "Film", "media_type": "movie"})
    for _ in range(2):
        database.init_db()
        assert {j["torrent_hash"]: j["status"] for j in database.list_jobs()} == states
        assert database.list_history()[0]["torrent_hash"] == "old"
        assert all(j['media_format'] == 'tv' and not j['auto_recognize'] for j in database.list_jobs())
        with closing(database.get_conn()) as conn:
            assert conn.execute("pragma integrity_check").fetchone()[0] == "ok"
            assert conn.execute("pragma user_version").fetchone()[0] == 4
    print("Migration: eight states, formats, history, integrity, second startup OK")
