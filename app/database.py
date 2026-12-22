import json
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

import config
from config import DB_PATH


def get_conn():
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=FULL;")
    return conn


def column_exists(conn, table_name: str, column_name: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return any(row["name"] == column_name for row in rows)


def add_column_if_missing(conn, table_name: str, column_name: str, column_sql: str):
    if not column_exists(conn, table_name, column_name):
        conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_sql}")


def init_db():
    conn = get_conn()
    if conn.execute('PRAGMA user_version').fetchone()[0] > 4:
        conn.close()
        raise RuntimeError('Unsupported database version')
    conn.execute('BEGIN IMMEDIATE')

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS import_jobs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            torrent_hash TEXT UNIQUE NOT NULL,
            media_type TEXT NOT NULL,
            title TEXT NOT NULL,
            plex_title TEXT NOT NULL,
            year TEXT DEFAULT '',
            season INTEGER DEFAULT 1,
            episode INTEGER DEFAULT 1,
            episode_title TEXT DEFAULT '',
            season_pack INTEGER DEFAULT 0,
            start_episode INTEGER DEFAULT 1,
            status TEXT DEFAULT 'waiting',
            error TEXT DEFAULT '',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            imported_at TEXT DEFAULT '',
            staging_path TEXT DEFAULT '',
            mux_result_path TEXT DEFAULT '',
            external_tracks_json TEXT DEFAULT '',
            selected_tracks_json TEXT DEFAULT '',
            file_selection_required INTEGER DEFAULT 0,
            file_selection_done INTEGER DEFAULT 0,
            selected_file_ids_json TEXT DEFAULT ''
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS import_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            torrent_hash TEXT NOT NULL,
            media_type TEXT NOT NULL,
            title TEXT NOT NULL,
            plex_title TEXT NOT NULL,
            year TEXT DEFAULT '',
            season INTEGER DEFAULT 1,
            episode INTEGER DEFAULT 1,
            imported_at TEXT NOT NULL,
            details_json TEXT DEFAULT ''
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_import_history_imported_at ON import_history(imported_at DESC);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_import_history_hash ON import_history(torrent_hash);")

    # Миграции для уже существующей базы app.db.
    add_column_if_missing(conn, "import_jobs", "staging_path", "staging_path TEXT DEFAULT ''")
    add_column_if_missing(conn, "import_jobs", "mux_result_path", "mux_result_path TEXT DEFAULT ''")
    add_column_if_missing(conn, "import_jobs", "external_tracks_json", "external_tracks_json TEXT DEFAULT ''")
    add_column_if_missing(conn, "import_jobs", "selected_tracks_json", "selected_tracks_json TEXT DEFAULT ''")
    add_column_if_missing(conn, "import_jobs", "file_selection_required", "file_selection_required INTEGER DEFAULT 0")
    add_column_if_missing(conn, "import_jobs", "file_selection_done", "file_selection_done INTEGER DEFAULT 0")
    add_column_if_missing(conn, "import_jobs", "selected_file_ids_json", "selected_file_ids_json TEXT DEFAULT ''")

    add_column_if_missing(conn, 'import_history', 'operation_id', 'operation_id INTEGER')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS import_operation ON import_history(operation_id)')
    add_column_if_missing(conn, 'import_jobs', 'resume_status', "resume_status TEXT DEFAULT ''")
    add_column_if_missing(conn, 'import_jobs', 'attempts', 'attempts INTEGER DEFAULT 0')
    for name, spec in [('retry_at', 'INTEGER DEFAULT 0'), ('reserved_bytes', 'INTEGER DEFAULT 0'),
                       ('review_required', 'INTEGER DEFAULT 0'), ('cancel_requested', 'INTEGER DEFAULT 0')]:
        add_column_if_missing(conn, 'import_jobs', name, f'{name} {spec}')
    conn.execute("""CREATE TABLE IF NOT EXISTS import_plans (
        job_id INTEGER PRIMARY KEY, mode TEXT NOT NULL, stage TEXT, method TEXT, remove_source INTEGER,
        revision INTEGER NOT NULL DEFAULT 0)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS import_files (
        job_id INTEGER, position INTEGER, source TEXT, target TEXT, size INTEGER, modified INTEGER,
        season INTEGER, episode INTEGER, episode_title TEXT, included INTEGER DEFAULT 1,
        state TEXT DEFAULT 'planned', PRIMARY KEY(job_id,position))""")
    add_column_if_missing(conn, 'import_files', 'source_inode', 'source_inode TEXT')
    conn.execute("""CREATE TABLE IF NOT EXISTS cleanup_queue (
        job_id INTEGER PRIMARY KEY, payload TEXT NOT NULL, retry_at INTEGER DEFAULT 0, error TEXT DEFAULT '')""")
    add_column_if_missing(conn, 'import_jobs', 'media_format', "media_format TEXT DEFAULT ''")
    add_column_if_missing(conn, 'import_jobs', 'auto_recognize', 'auto_recognize INTEGER DEFAULT 0')
    conn.execute("""UPDATE import_jobs SET media_format = CASE WHEN media_type IN ('tv','anime')
                    THEN 'tv' ELSE 'movie' END WHERE media_format=''""")
    for field in ('year_source','season_year','edition_year','tmdb_type'):
        add_column_if_missing(conn, 'import_jobs', field, f"{field} TEXT DEFAULT ''")
    add_column_if_missing(conn, 'import_jobs', 'tmdb_id', 'tmdb_id INTEGER DEFAULT 0')
    conn.execute("UPDATE import_jobs SET year_source='legacy' WHERE year!='' AND year_source=''")
    for field in ('number_locks', 'start_attempts', 'start_after'):
        add_column_if_missing(conn, 'import_jobs', field, f'{field} INTEGER DEFAULT 0')
    conn.execute('''CREATE TABLE IF NOT EXISTS pending_add (
        job_id INTEGER PRIMARY KEY, category TEXT, magnet TEXT, filename TEXT, payload BLOB)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS stage_files (
        job_id INTEGER, path TEXT, identity TEXT, PRIMARY KEY(job_id,path))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS mux_outputs (
        job_id INTEGER PRIMARY KEY, directory TEXT, manifest TEXT)''')
    add_column_if_missing(conn, 'import_files', 'published', 'published TEXT')
    for table in ('import_plans','import_files','stage_files','mux_outputs'):
        conn.execute(f'''DELETE FROM {table} WHERE job_id NOT IN (SELECT id FROM import_jobs)
                         AND job_id NOT IN (SELECT job_id FROM cleanup_queue)''')
    conn.execute('PRAGMA user_version=4')
    conn.commit()
    conn.close()

    recover_interrupted_jobs()


class JobConflict(RuntimeError):
    pass


def recover_interrupted_jobs():
    # One service instance owns the database. Never restart an unknown import as a download.
    with closing(get_conn()) as conn, conn:
        conn.execute("""UPDATE import_jobs SET status = CASE
            WHEN status='adding' AND id IN (SELECT job_id FROM pending_add) THEN 'error'
            WHEN status='copying_stage' THEN 'error'
            WHEN status='importing' AND id IN (SELECT job_id FROM import_plans) THEN 'resume_import'
            WHEN status='starting' THEN 'queued_space'
            WHEN status='adding' AND resume_status IN ('metadata','waiting_files','queued_space') THEN resume_status
            WHEN status='selecting' THEN 'waiting_files'
            WHEN status='muxing' AND mux_result_path!='' THEN 'mux_review'
            WHEN status='muxing' THEN 'needs_mux'
            WHEN status='checking' AND resume_status!='' THEN resume_status
            WHEN status='staging' AND staging_path != '' THEN 'queued_media'
            WHEN status='staging' THEN 'waiting'
            WHEN status='importing' AND resume_status IN ('needs_mux','mux_review') THEN resume_status
            ELSE 'error' END,
            error='Interrupted operation: check source and destination before retry'
            WHERE status IN ('checking','selecting','muxing','staging','copying_stage','importing','starting','adding')""")
        conn.execute("""UPDATE import_jobs SET error='Копирование прервано. Проверьте рабочий каталог: ' || staging_path
                     WHERE status='error' AND resume_status='copying_stage'""")
        conn.execute("""UPDATE import_jobs SET status='waiting_files'
            WHERE file_selection_required=1 AND file_selection_done=0
            AND status IN ('waiting','queued_space')""")


CLAIMS = {
    'checking': {'metadata','waiting','waiting_files','queued_media','queued_space'},
    'selecting': {'waiting_files'},
    'importing': {'waiting','needs_mux','mux_review','resume_import'},
    'muxing': {'needs_mux','mux_review'},
    'needs_mux': {'muxing'},
    'mux_review': {'muxing'},
}


def confirmed_year(tmdb_id, layout):
    if not tmdb_id or not Path(DB_PATH).is_file():
        return ''
    with closing(get_conn()) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='import_history'").fetchone():
            return ''
        row = conn.execute("""SELECT year FROM import_history WHERE year != '' AND json_valid(details_json)
            AND json_extract(details_json,'$.tmdb_id')=? AND json_extract(details_json,'$.tmdb_type')=?
            AND json_extract(details_json,'$.year_source') IN ('manual','tmdb') ORDER BY id DESC LIMIT 1""",
            (tmdb_id, layout)).fetchone()
        from services.years import valid_year
        return row[0] if row and valid_year(row[0]) else ''


def finish_metadata(job, state, recognition):
    """Commit the inferred layout with the transition, never over a manual job."""
    info = recognition['season_info']
    mismatch = bool(job['tmdb_id'] and job['tmdb_type'] != recognition['media_format'])
    if mismatch:
        recognition['conflict'] = True
    if job['number_locks']:
        info = dict(info, season_pack=job['season_pack'])
        for bit, field in ((1, 'season'), (2, 'episode'), (4, 'start_episode')):
            if job['number_locks'] & bit:
                info[field] = job[field]
    locked = job['year_source'] in ('manual', 'tmdb', 'history', 'legacy', 'query')
    year = job['year'] if locked else recognition['year'] or job['year']
    source = job['year_source'] if locked else recognition['year_source'] or job['year_source']
    if not locked and recognition['season_year'] and not recognition['year']:
        year, source = '', ''
    if mismatch and job['year_source'] in ('tmdb', 'history'):
        year, source = recognition['year'], recognition['year_source']
    with closing(get_conn()) as conn, conn:
        changed = conn.execute("""UPDATE import_jobs SET status=?, media_type=?, media_format=?,
            season=coalesce(?,season),episode=coalesce(?,episode),start_episode=coalesce(?,start_episode),
            season_pack=?, review_required=max(review_required,?), auto_recognize=0, error='',
            year=?, year_source=?, season_year=?, edition_year=?, tmdb_id=?, tmdb_type=?
            WHERE id=? AND auto_recognize=1 AND status='checking'""",
            (state, recognition['media_type'], recognition['media_format'], info['season'],
             info['episode'], info['start_episode'], info['season_pack'], recognition['conflict'], year, source,
             recognition['season_year'] if mismatch else recognition['season_year'] or job['season_year'],
             recognition['edition_year'] or job['edition_year'], 0 if mismatch else job['tmdb_id'],
             '' if mismatch else job['tmdb_type'], job['id']))
        if not changed.rowcount:
            raise JobConflict('Состояние задачи изменилось')


def reserve_start(jid, size):
    with closing(get_conn()) as conn, conn:
        conn.execute('UPDATE import_jobs SET reserved_bytes=? WHERE id=?', (size, jid))


def claim_job(job_id, expected, target):
    if expected not in CLAIMS.get(target, set()):
        raise JobConflict(f'Недопустимый переход {expected} → {target}')
    with closing(get_conn()) as conn, conn:
        changed = conn.execute("""UPDATE import_jobs SET status=?, resume_status=status,
            updated_at=?, error='' WHERE id=? AND status=?""",
            (target, datetime.now(timezone.utc).isoformat(), job_id, expected))
        if changed.rowcount != 1:
            raise JobConflict('Состояние задачи изменилось. Обновите список.')


def retry_transient(job, message):
    delay = config.JOB_RETRY_DELAY_SECONDS * 2 ** min(job['attempts'], 8)
    with closing(get_conn()) as conn, conn:
        conn.execute("""UPDATE import_jobs SET attempts=attempts+1, error=?, retry_at=?,resume_status=?,
            status=CASE WHEN attempts>=? THEN 'error' ELSE 'retry_pending' END WHERE id=?""",
            (message, int(time.time()) + delay, job['status'], config.JOB_RETRY_LIMIT, job['id']))


def activate_retries():
    with closing(get_conn()) as conn, conn:
        conn.execute("""UPDATE import_jobs SET status=resume_status WHERE status='retry_pending'
                     AND retry_at<=?""", (int(time.time()),))


def upsert_job(
    torrent_hash: str,
    media_type: str,
    title: str,
    plex_title: str,
    year: str = "",
    season: int = 1,
    episode: int = 1,
    episode_title: str = "",
    season_pack: bool = False,
    start_episode: int = 1,
    file_selection_required: bool = False,
    initial_status: str | None = None,
    review_required: bool = False,
    resume_status: str = '',
    media_format: str = '',
    auto_recognize: bool = False,
    year_source: str = '',
    season_year: str = '',
    edition_year: str = '',
    tmdb_id: int = 0,
    tmdb_type: str = '',
    number_locks: int = 0,
    pending_add=None,
):
    from services.categories import media_format as resolve_format

    now = datetime.now(timezone.utc).isoformat()
    initial_status = initial_status or ("waiting_files" if file_selection_required else "waiting")

    conn = get_conn()
    cur = conn.execute(
        """
        INSERT INTO import_jobs (
            torrent_hash,
            media_type,
            title,
            plex_title,
            year,
            season,
            episode,
            episode_title,
            season_pack,
            start_episode,
            status,
            error,
            created_at,
            updated_at,
            staging_path,
            mux_result_path,
            external_tracks_json,
            selected_tracks_json,
            file_selection_required,
            file_selection_done,
            selected_file_ids_json, review_required, resume_status, media_format, auto_recognize,
            year_source, season_year, edition_year, tmdb_id, tmdb_type, number_locks
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, '', '', '', '', ?, 0, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(torrent_hash) DO NOTHING
        """,
        (
            torrent_hash,
            media_type,
            title,
            plex_title,
            year,
            season,
            episode,
            episode_title,
            1 if season_pack else 0,
            start_episode,
            initial_status,
            now,
            now,
            1 if file_selection_required else 0, review_required, resume_status,
            resolve_format(media_type, media_format), auto_recognize,
            year_source or ('manual' if year else ''), season_year, edition_year, tmdb_id, tmdb_type, number_locks,
        ),
    )
    try:
        if cur.rowcount and pending_add:
            conn.execute('INSERT INTO pending_add VALUES (?,?,?,?,?)', (cur.lastrowid, *pending_add))
        conn.commit()
    finally:
        conn.close()
    if not cur.rowcount:
        raise JobConflict('Для этой раздачи уже есть задача')
    return cur.lastrowid


def list_jobs(status: str | None = None):
    conn = get_conn()

    if status:
        rows = conn.execute(
            "SELECT * FROM import_jobs WHERE status = ? ORDER BY created_at DESC",
            (status,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM import_jobs ORDER BY created_at DESC"
        ).fetchall()

    jobs = [row_to_dict(row) for row in rows]
    progress = {row['job_id']:dict(row) for row in conn.execute("""
        SELECT job_id,COUNT(*) total_files,SUM(size) total_bytes,
        SUM(state!='planned') done_files,SUM(IIF(state!='planned',size,0)) done_bytes
        FROM import_files JOIN import_jobs ON import_jobs.id=job_id WHERE included=1 GROUP BY job_id""")}
    conn.close()
    for job in jobs:
        if job['id'] in progress:
            job['progress'] = progress[job['id']]
    return jobs


def get_job_by_id(job_id: int):
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM import_jobs WHERE id = ?",
        (job_id,),
    ).fetchone()
    conn.close()

    if not row:
        return None

    return row_to_dict(row)


def get_job_by_hash(torrent_hash: str):
    conn = get_conn()
    row = conn.execute(
        "SELECT * FROM import_jobs WHERE torrent_hash = ?",
        (torrent_hash,),
    ).fetchone()
    conn.close()

    if not row:
        return None

    return row_to_dict(row)


def get_waiting_jobs():
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT * FROM import_jobs
        WHERE status IN ('waiting', 'metadata', 'waiting_files', 'queued_media')
          AND id NOT IN (SELECT job_id FROM import_plans)
        ORDER BY created_at ASC
        """
    ).fetchall()
    conn.close()
    return [row_to_dict(row) for row in rows]


def get_queued_space_jobs():
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT * FROM import_jobs
        WHERE status = 'queued_space'
        ORDER BY updated_at ASC, created_at ASC
        """
    ).fetchall()
    conn.close()
    return [row_to_dict(row) for row in rows]


def set_job_status(torrent_hash: str, status: str, error: str = ""):
    now = datetime.now(timezone.utc).isoformat()
    imported_at = now if status == "imported" else ""

    conn = get_conn()
    conn.execute(
        """
        UPDATE import_jobs
        SET status = ?,
            error = ?,
            updated_at = ?,
            imported_at = COALESCE(NULLIF(?, ''), imported_at)
        WHERE torrent_hash = ?
        """,
        (status, error, now, imported_at, torrent_hash),
    )
    conn.commit()
    conn.close()


def set_job_status_by_id(job_id: int, status: str, error: str = ""):
    now = datetime.now(timezone.utc).isoformat()
    imported_at = now if status == "imported" else ""

    conn = get_conn()
    conn.execute(
        """
        UPDATE import_jobs
        SET status = ?,
            error = ?,
            updated_at = ?,
            imported_at = COALESCE(NULLIF(?, ''), imported_at)
        WHERE id = ?
        """,
        (status, error, now, imported_at, job_id),
    )
    conn.commit()
    conn.close()


def set_mux_info(
    torrent_hash: str,
    status: str,
    staging_path: str,
    mux_result_path: str = "",
    external_tracks: dict | None = None,
    selected_tracks: dict | None = None,
    error: str = "",
):
    now = datetime.now(timezone.utc).isoformat()

    conn = get_conn()
    conn.execute(
        """
        UPDATE import_jobs
        SET status = ?,
            staging_path = ?,
            mux_result_path = ?,
            external_tracks_json = ?,
            selected_tracks_json = ?,
            error = ?,
            updated_at = ?
        WHERE torrent_hash = ?
        """,
        (
            status,
            staging_path,
            mux_result_path,
            json.dumps(external_tracks or {}, ensure_ascii=False),
            json.dumps(selected_tracks or {}, ensure_ascii=False),
            error,
            now,
            torrent_hash,
        ),
    )
    conn.commit()
    conn.close()


def update_mux_selection(
    job_id: int,
    status: str,
    mux_result_path: str = "",
    selected_tracks: dict | None = None,
    error: str = "",
):
    now = datetime.now(timezone.utc).isoformat()

    conn = get_conn()
    conn.execute(
        """
        UPDATE import_jobs
        SET status = ?,
            mux_result_path = COALESCE(NULLIF(?, ''), mux_result_path),
            selected_tracks_json = ?,
            error = ?,
            updated_at = ?
        WHERE id = ? AND status = 'muxing'
        """,
        (
            status,
            mux_result_path,
            json.dumps(selected_tracks or {}, ensure_ascii=False),
            error,
            now,
            job_id,
        ),
    )
    conn.commit()
    conn.close()


def set_file_selection_result(
    job_id: int,
    selected_file_ids: list[int],
    status: str = "waiting",
    error: str = '',
):
    now = datetime.now(timezone.utc).isoformat()

    conn = get_conn()
    conn.execute(
        """
        UPDATE import_jobs
        SET status = ?,
            file_selection_done = ?,
            selected_file_ids_json = ?,
            error = ?,
            updated_at = ?
        WHERE id = ?
        """,
        (
            status,
            bool(selected_file_ids),
            json.dumps([int(item) for item in selected_file_ids], ensure_ascii=False),
            error,
            now,
            job_id,
        ),
    )
    conn.commit()
    conn.close()


def forget_journals(conn, job_id):
    for table in ('import_files', 'import_plans', 'stage_files', 'mux_outputs', 'pending_add'):
        conn.execute(f'DELETE FROM {table} WHERE job_id=?', (job_id,))


def delete_job(job_id: int):
    with closing(get_conn()) as conn, conn:
        changed = conn.execute("""DELETE FROM import_jobs WHERE id=? AND status IN
            ('waiting','metadata','waiting_files','needs_mux','mux_review','error','queued_space','queued_media','imported','import_review','retry_pending','resume_import')""", (job_id,))
        if not changed.rowcount:
            if not conn.execute('SELECT id FROM import_jobs WHERE id=?', (job_id,)).fetchone():
                raise LookupError('Job not found')
            raise JobConflict('Задача выполняется')
        forget_journals(conn, job_id)


def record_import_history(job: dict, details: dict | None = None, *, finish=False, cleanup=None) -> dict:
    """Records an imported job into the persistent import_history table."""
    now = datetime.now(timezone.utc).isoformat()
    torrent_hash = job.get("torrent_hash") or ""
    media_type = job.get("media_type") or ""
    title = job.get("title") or ""
    plex_title = job.get("plex_title") or title
    year = str(job.get("year") or "")
    season = int(job['season']) if job.get('season') is not None else 1
    episode = int(job['episode']) if job.get('episode') is not None else 1
    imported_at = job.get("imported_at") or now
    details_json = json.dumps(details or {}, ensure_ascii=False)

    with closing(get_conn()) as conn, conn:
        if finish:
            changed = conn.execute("DELETE FROM import_jobs WHERE id=? AND status='importing' AND cancel_requested=0", (job['id'],))
            if not changed.rowcount:
                if conn.execute('SELECT id FROM import_jobs WHERE id=? AND cancel_requested=1', (job['id'],)).fetchone():
                    raise ValueError('Импорт остановлен. Для продолжения нажмите «Повторить»')
                raise JobConflict('Import no longer active')
            if cleanup:
                conn.execute('INSERT INTO cleanup_queue(job_id,payload) VALUES(?,?)',
                             (job['id'],json.dumps(cleanup)))
            else:
                forget_journals(conn, job['id'])
        cursor = conn.cursor()
        cursor.execute(
            """
            INSERT INTO import_history (
                torrent_hash,
                media_type,
                title,
                plex_title,
                year,
                season,
                episode,
                imported_at,
                details_json, operation_id
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                torrent_hash,
                media_type,
                title,
                plex_title,
                year,
                season,
                episode,
                imported_at,
                details_json,
                job["id"] if finish else None,
            ),
        )
        history_id = cursor.lastrowid
    return {
        "id": history_id,
        "torrent_hash": torrent_hash,
        "media_type": media_type,
        "title": title,
        "plex_title": plex_title,
        "year": year,
        "season": season,
        "episode": episode,
        "imported_at": imported_at,
        "details": details or {},
    }


def list_history(limit: int = 50) -> list[dict]:
    """Retrieves the most recent imported items from import_history."""
    conn = get_conn()
    rows = conn.execute(
        """
        SELECT * FROM import_history
        ORDER BY imported_at DESC, id DESC
        LIMIT ?
        """,
        (limit,),
    ).fetchall()
    conn.close()

    result = []
    for row in rows:
        item = dict(row)
        item["details"] = parse_json_field(item.get("details_json"))
        result.append(item)
    return result


def row_to_dict(row):
    data = dict(row)

    data["season_pack"] = bool(data.get("season_pack"))
    data["file_selection_required"] = bool(data.get("file_selection_required"))
    data["file_selection_done"] = bool(data.get("file_selection_done"))

    data["external_tracks"] = parse_json_field(data.get("external_tracks_json"))
    data["selected_tracks"] = parse_json_field(data.get("selected_tracks_json"))
    data["selected_file_ids"] = parse_json_list_field(data.get("selected_file_ids_json"))

    return data


def parse_json_field(value):
    if not value:
        return {}

    try:
        return json.loads(value)
    except Exception:
        return {}


def parse_json_list_field(value):
    if not value:
        return []

    try:
        parsed = json.loads(value)

        if isinstance(parsed, list):
            return parsed

        return []
    except Exception:
        return []
