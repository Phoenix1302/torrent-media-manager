"""File ownership is recorded at creation, never inferred from a later directory listing."""

import json
from contextlib import closing
from pathlib import Path

import database as db
from media_scan import VIDEO_EXTENSIONS


def identity(path):
    stat = path.lstat()
    if path.is_symlink() or not path.is_file():
        raise ValueError(f'Ожидался обычный файл: {path}')
    return [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns]


def discard_attempt(folder, created):
    """A failed attempt owns its outputs, not the entire directory tree."""
    for path, expected in created.items():
        try:
            if identity(path) == expected:
                path.unlink()
        except (OSError, ValueError):
            continue
    directories = {folder} | {p for f in created for p in f.parents if p.is_relative_to(folder)}
    for directory in sorted(directories, key=lambda p: len(p.parts), reverse=True):
        try:
            directory.rmdir()
        except OSError:
            continue


def register(jid, path):
    with closing(db.get_conn()) as conn, conn:
        conn.execute('INSERT INTO stage_files VALUES (?,?,?)', (jid, str(path), json.dumps(identity(path))))


def remove_owned(conn, jid, stage):
    owned = {Path(row['path']): json.loads(row['identity']) for row in conn.execute(
        'SELECT path,identity FROM stage_files WHERE job_id=?', (jid,))}
    folders = {parent for path in owned for parent in path.parents if parent.is_relative_to(stage)}
    existing = list(stage.rglob('*'))
    for path in existing:
        if path.is_symlink() or (path not in folders and path not in owned):
            raise OSError(f'Неизвестный файл или каталог, очистка отложена: {path}')
        if path in owned and identity(path) != owned[path]:
            raise OSError(f'Файл изменён, очистка отложена: {path}')
    for path in existing:
        if path in owned:
            if identity(path) != owned[path]:
                raise OSError(f'Файл изменён: {path}')
            path.unlink()
    for path in sorted(folders, key=lambda p: len(p.parts), reverse=True):
        if path.exists():
            path.rmdir()
    if stage.exists():
        stage.rmdir()


def commit_mux(jid, summary):
    directory = summary['result_dir']
    outputs = {item['output']: [item['video'], item['identity']] for item in summary['items']}
    if not outputs or len(outputs) != len(summary['items']):
        raise ValueError('Неполный результат склейки')
    with closing(db.get_conn()) as conn, conn:
        changed = conn.execute('''UPDATE import_jobs SET status='mux_review', mux_result_path=?,
            selected_tracks_json=?,error=?,updated_at=datetime('now') WHERE id=? AND status='muxing' ''',
            (directory, json.dumps(summary['selected_tracks']), '; '.join(summary['warnings'])[:2000], jid))
        if not changed.rowcount:
            raise db.JobConflict('Состояние склейки изменилось')
        conn.execute('INSERT OR REPLACE INTO mux_outputs VALUES (?,?,?)', (jid, directory, json.dumps(outputs)))


def verify_mux(jid, directory):
    root = Path(directory)
    with closing(db.get_conn()) as conn:
        row = conn.execute('SELECT manifest FROM mux_outputs WHERE job_id=? AND directory=?',
                           (jid, str(root))).fetchone()
    if not row:
        raise ValueError('Нет проверенного списка файлов. Повторите склейку.')
    outputs = json.loads(row[0])
    actual = {str(p) for p in root.rglob('*') if p.suffix.lower() in VIDEO_EXTENSIONS}
    if not outputs or actual != set(outputs) or root.is_symlink():
        raise ValueError('Изменился состав результата склейки. Проверьте все серии.')
    for path, (_, expected) in outputs.items():
        if identity(Path(path)) != expected:
            raise ValueError(f'Результат склейки изменён: {path}')
    return set(outputs)
