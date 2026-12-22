"""Recoverable imports. Only a worker holding the importing state publishes files."""

import json
import logging
import time
from contextlib import closing
from pathlib import Path
from threading import Lock

import config
import database as db
import importer
from space_manager import MediaSpaceError, check_media

log = logging.getLogger(__name__)
cleanup_lock = Lock()


def metadata(job):
    return {"title": job["plex_title"] or job["title"], "year": job["year"] or ""}


def read_plan(jid):
    with closing(db.get_conn()) as conn:
        conn.execute("BEGIN")
        plan = conn.execute("SELECT * FROM import_plans WHERE job_id=?", (jid,)).fetchone()
        if not plan:
            return None
        items = [
            dict(row)
            for row in conn.execute("SELECT * FROM import_files WHERE job_id=? ORDER BY position", (jid,))
        ]
    for item in items:
        item["exists"] = Path(item["target"]).exists()
    return dict(
        plan, items=items, required_bytes=sum(i["size"] for i in items if i["included"] and not i["exists"])
    )


def create_plan(job, source, mode, stage=None):
    jid = job["id"]
    options = {k: job[k] for k in ("season", "episode", "episode_title", "season_pack", "start_episode")}
    preview = importer.preview_import_from_path(source, job["media_type"], metadata(job), **options)
    items = preview.get("items", [preview])
    review = bool(job["review_required"])
    movie = job["media_type"] in ("movie", "cartoon")
    if movie and Path(source).is_dir():
        candidates = importer.find_video_files(source)
        if len(candidates) > 1:
            review = True
            root = importer.MOVIES_PATH if job["media_type"] == "movie" else importer.CARTOONS_PATH
            items = [
                dict(source=str(path), target=importer.build_movie_target(metadata(job), path, root))
                for path in candidates
            ]
    seen = set()
    rows = []
    for pos, item in enumerate(items):
        src, dst = Path(item["source"]), Path(item["target"])
        stat = src.stat()
        pair = item.get("season"), item.get("episode")
        if pair in seen or (len(items) > 1 and item.get("parsed_episode") is None):
            review = True
        seen.add(pair)
        if dst.exists() and not importer.same_contents(src, dst):
            review = True
        included = not movie or str(src) == preview["source"]
        rows.append(
            (
                jid,
                pos,
                str(src),
                str(dst),
                stat.st_size,
                stat.st_mtime_ns,
                str(stat.st_ino),
                included,
                *pair,
                item.get("episode_title", ""),
            )
        )
    method = "move" if mode == "confirm_mux" else config.IMPORT_MODE
    remove = not stage and (method == "move" or (method == "copy" and config.DELETE_SOURCE_AFTER_IMPORT))
    with closing(db.get_conn()) as conn, conn:
        conn.execute(
            "INSERT INTO import_plans(job_id,mode,stage,method,remove_source) VALUES(?,?,?,?,?)",
            (jid, mode, str(stage or ""), method, remove),
        )
        conn.executemany(
            """INSERT INTO import_files(job_id,position,source,target,size,modified,source_inode,included,
                         season,episode,episode_title) VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            rows,
        )
        if review:
            conn.execute(
                "UPDATE import_jobs SET status='import_review',cancel_requested=0,error=? WHERE id=?",
                ("Проверьте назначения файлов перед импортом", jid),
            )
    if review:
        return {"status": "import_review"}
    return execute_plan(job)


def edit_plan(job, revision, edits, confirm):
    jid = job["id"]
    plan = read_plan(jid)
    if not plan or job["status"] != "import_review":
        raise db.JobConflict("План недоступен для изменения")
    items = plan["items"]
    if len(edits) != len(items):
        raise ValueError("Изменился список файлов")
    used = set()
    rows = []
    for item, edit in zip(items, edits):
        if item["season"] is not None:
            root = importer.TV_PATH if job["media_type"] == "tv" else importer.ANIME_PATH
            target = importer.build_show_target(
                metadata(job), Path(item["source"]), root, edit.season, edit.episode, edit.episode_title
            )
        else:
            root = importer.MOVIES_PATH if job["media_type"] == "movie" else importer.CARTOONS_PATH
            movie = metadata(job)
            movie["title"] = edit.episode_title.strip() or movie["title"]
            target = importer.build_movie_target(movie, Path(item["source"]), root)
        if edit.included:
            if item["season"] is None and used:
                raise ValueError("Выберите один основной файл фильма")
            key = edit.season, edit.episode
            if key in used:
                raise ValueError("Повтор сезона и серии")
            used.add(key)
            if confirm and target.exists() and not importer.same_contents(Path(item["source"]), target):
                raise db.JobConflict(f"Файл уже существует: {target}")
        rows.append(
            (
                str(target),
                edit.season if item["season"] is not None else None,
                edit.episode if item["season"] is not None else None,
                edit.episode_title,
                edit.included,
                jid,
                item["position"],
            )
        )
    if not used:
        raise ValueError("Выберите хотя бы один файл")
    with closing(db.get_conn()) as conn, conn:
        changed = conn.execute(
            """UPDATE import_plans SET revision=revision+1 WHERE job_id=? AND revision=?
                    AND job_id IN (SELECT id FROM import_jobs WHERE status='import_review')""",
            (jid, revision),
        )
        if changed.rowcount != 1:
            raise db.JobConflict("План изменён. Откройте его заново")
        conn.executemany(
            """UPDATE import_files SET target=?,season=?,episode=?,episode_title=?,included=?
                            WHERE job_id=? AND position=?""",
            rows,
        )
        if confirm:
            conn.execute("UPDATE import_jobs SET status='resume_import',error='' WHERE id=?", (jid,))


def execute_plan(job):
    jid = job["id"]
    plan = read_plan(jid)
    items = [i for i in plan["items"] if i["included"]]
    results = []
    cleanup = []
    try:
        if plan["method"] == "copy":
            check_media(Path(items[0]["target"]).parent, plan["required_bytes"])
        for item in items:
            if db.get_job_by_id(jid)["cancel_requested"]:
                raise ValueError("Импорт остановлен. Для продолжения нажмите «Повторить»")
            src, dst = Path(item["source"]), Path(item["target"])
            stat = src.stat()
            if (stat.st_size, stat.st_mtime_ns) != (item["size"], item["modified"]) or (
                item["source_inode"] and str(stat.st_ino) != item["source_inode"]
            ):
                raise ValueError(f"Изменился исходный файл: {src}")
            result = importer.import_file(src, dst, plan["method"])
            after = src.stat()
            if not stat_equal(stat, after):
                raise ValueError(f"Файл изменился при импорте: {src}")
            state = "imported" if item["state"] == "imported" else result["status"]
            with closing(db.get_conn()) as conn, conn:
                conn.execute(
                    "UPDATE import_files SET state=? WHERE job_id=? AND position=?",
                    (state, jid, item["position"]),
                )
            results.append(
                dict(
                    result,
                    status=state,
                    season=item["season"],
                    episode=item["episode"],
                    episode_title=item["episode_title"],
                    size=item["size"],
                )
            )
            if plan["remove_source"] and state == "imported" and src.resolve() != dst.resolve():
                cleanup.append([str(src), str(dst), stat.st_dev, stat.st_ino, stat.st_mtime_ns])
        for item in items:
            target = Path(item["target"])
            if target.is_symlink() or target.stat().st_size != item["size"]:
                raise ValueError(f"Результат изменён: {target}")
        if plan["stage"]:
            stage = Path(plan["stage"])
            if any(Path(i["target"]).resolve().is_relative_to(stage.resolve()) for i in items):
                raise ValueError("Каталог медиатеки совпадает со staging")
            stat = stage.stat()
            cleanup.append([str(stage), None, stat.st_dev, stat.st_ino, None])
        details = {"mode": plan["mode"], "result": {"imported_items": results, "imported": len(results)}}
        if items[0]["season"] is not None:
            job = dict(job, season=items[0]["season"], episode=items[0]["episode"])
        elif items[0]["episode_title"].strip():
            job = dict(job, plex_title=items[0]["episode_title"].strip())
        db.record_import_history(job, details, finish=True, cleanup=cleanup)
    except MediaSpaceError as exc:
        db.set_job_status_by_id(jid, "queued_media", str(exc))
        return {"status": "queued_media"}
    except (ValueError, FileExistsError, FileNotFoundError) as exc:
        db.set_job_status_by_id(jid, "error", str(exc))
        raise
    except OSError as exc:
        db.retry_transient(dict(job, status="resume_import"), str(exc))
        return {"status": db.get_job_by_id(jid)["status"], "message": str(exc)}
    run_cleanup()
    return {"status": "ok", **details}


def stat_equal(before, after):
    return (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) == (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    )


def run_cleanup():
    with cleanup_lock, closing(db.get_conn()) as conn:
        for row in conn.execute("SELECT * FROM cleanup_queue WHERE retry_at<=?", (time.time(),)).fetchall():
            try:
                for path, target, dev, ino, modified in json.loads(row["payload"]):
                    source = Path(path)
                    try:
                        stat = source.lstat()
                    except FileNotFoundError:
                        continue
                    if (stat.st_dev, stat.st_ino) != (dev, ino) or source.is_symlink():
                        raise OSError(f"Объект заменён: {path}")
                    if target:
                        if (
                            Path(target).is_symlink()
                            or stat.st_mtime_ns != modified
                            or not importer.same_contents(source, Path(target))
                        ):
                            raise OSError(f"Файл изменён: {path}")
                        source.unlink()
                    else:
                        if source.resolve().parent != Path(config.STAGING_PATH).resolve():
                            raise OSError(f"Неизвестный каталог staging: {path}")
                        files = conn.execute(
                            """SELECT source,target,size FROM import_files
                            WHERE job_id=? AND included=1""",
                            (row["job_id"],),
                        ).fetchall()
                        for item in files:
                            published = Path(item["target"])
                            if published.is_symlink() or published.stat().st_size != item["size"]:
                                raise OSError(f"Результат изменён: {published}")
                            staged_file = Path(item["source"])
                            if staged_file.exists() and not importer.same_contents(staged_file, published):
                                raise OSError(f"Результат изменён: {published}")
                        importer.cleanup_path(source)
            except OSError as exc:
                log.warning("Cleanup pending: %s", exc)
                with conn:
                    conn.execute(
                        "UPDATE cleanup_queue SET retry_at=?,error=? WHERE job_id=?",
                        (time.time() + config.STAGING_CLEANUP_RETRY_SECONDS, str(exc), row["job_id"]),
                    )
            else:
                with conn:
                    conn.execute("DELETE FROM cleanup_queue WHERE job_id=?", (row["job_id"],))


def resume_pending():
    run_cleanup()
    db.activate_retries()
    with closing(db.get_conn()) as conn, conn:
        conn.execute("""UPDATE import_jobs SET status='resume_import' WHERE status='queued_media'
                        AND id IN (SELECT job_id FROM import_plans)""")
    for job in db.list_jobs("resume_import"):
        try:
            db.claim_job(job["id"], "resume_import", "importing")
            execute_plan(job)
        except db.JobConflict:
            continue
        except Exception as exc:
            log.exception("Import recovery failed")
            db.set_job_status_by_id(job["id"], "error", str(exc))
