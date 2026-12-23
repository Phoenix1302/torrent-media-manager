import ctypes
import errno
import os
import re
import shutil
import tempfile
from pathlib import Path
import config
from services.years import plex_title

from config import (
    ANIME_PATH,
    CARTOONS_PATH,
    DIR_MODE,
    FILE_MODE,
    IMPORT_MODE,
    MOVIES_PATH,
    TARGET_GID,
    TARGET_UID,
    TV_PATH,
    WATCH_PATH,
)
from media_scan import (
    is_extra,
    VIDEO_EXTENSIONS,
    natural_sort_key,
    parse_episode_number_from_filename,
    season_number,
)
from space_manager import media_root, reserve_media


def safe_name(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]', "", name)
    name = re.sub(r"\s+", " ", name)
    return name.strip().strip(".") or "Untitled"


def chmod_path(path: Path, mode: int):
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def chown_path(path: Path, uid: int | None = None, gid: int | None = None):
    try:
        u = uid if uid is not None else TARGET_UID
        g = gid if gid is not None else TARGET_GID
        os.chown(path, u, g)
    except OSError:
        pass


def ensure_parent_dir(path: Path):
    missing = []
    for directory in path.parents:
        if directory.exists():
            break
        missing.append(directory)
    for directory in reversed(missing):
        try:
            directory.mkdir()
        except FileExistsError:
            continue
        chmod_path(directory, DIR_MODE)
        chown_path(directory)


def publish_copy(tmp, target):
    try:
        os.link(tmp, target)
    except FileExistsError:
        raise
    except OSError as original:
        # Linux renameat2(AT_FDCWD, ..., RENAME_NOREPLACE). Fail closed on unsupported FS.
        rename = getattr(ctypes.CDLL(None, use_errno=True), 'renameat2', None)
        if rename is None:
            raise original
        if rename(-100, os.fsencode(tmp), -100, os.fsencode(target), 1):
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), str(target)) from original


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    except OSError as exc:
        if exc.errno != errno.EINVAL:
            raise
    finally:
        os.close(fd)


class DownloadPending(Exception):
    """qBittorrent has finished downloading but has not confirmed the final location."""


def in_incomplete_folder(path: Path) -> bool:
    if not config.QBIT_INCOMPLETE_PATH:
        return False
    temporary = Path(config.QBIT_INCOMPLETE_PATH).resolve()
    if not path.resolve().is_relative_to(temporary):
        return False
    # A single shared directory, or a final subdirectory inside the download root.
    if config.QBIT_COMPLETE_PATH:
        final = Path(config.QBIT_COMPLETE_PATH).resolve()
        if final.is_relative_to(temporary) and path.resolve().is_relative_to(final):
            return False
    return True


def check_download_location(torrent: dict, path: Path):
    # save_path is per torrent (including category overrides). download_path may
    # remain set even when the move has already finished.
    save = torrent.get("save_path")
    download = torrent.get("download_path")
    if in_incomplete_folder(path):
        raise DownloadPending(f"Ожидание переноса из временной папки qBittorrent: {path}")
    if save and not path.resolve().is_relative_to(Path(save).resolve()):
        raise DownloadPending(f"Ожидание переноса qBittorrent в {save}. Текущий путь: {path}")
    if download:
        temporary = Path(download).resolve()
        final = Path(save or config.QBIT_COMPLETE_PATH).resolve()
        if path.resolve().is_relative_to(temporary) and not final.is_relative_to(temporary):
            raise DownloadPending(f"Ожидание переноса из временной папки qBittorrent: {path}")


def resolve_download_path(torrent: dict):
    content_path = torrent.get("content_path")

    if content_path:
        path = Path(content_path)
        check_download_location(torrent, path)
        if not path.exists():
            # A missing mount must not redirect a move to a namesake in WATCH_PATH.
            raise FileNotFoundError(f'Путь qBittorrent недоступен: {path}')
        return path

    name = torrent.get("name")

    if not name:
        raise RuntimeError("Torrent name is empty")

    fallback = Path(torrent.get('save_path') or WATCH_PATH) / name

    if torrent.get("download_path") and Path(torrent["download_path"]).resolve() != fallback.parent.resolve():
        raise DownloadPending("Ожидание подтверждения конечного пути от qBittorrent")
    check_download_location(torrent, fallback)

    if fallback.exists():
        return fallback

    raise RuntimeError(f"Download path not found: {fallback}")


def find_video_files(folder: str | Path):
    folder_path = Path(folder)

    if folder_path.is_file():
        if folder_path.suffix.lower() in VIDEO_EXTENSIONS:
            return [folder_path]
        return []

    candidates = []

    for path in folder_path.rglob("*"):
        if not path.is_file():
            continue

        if path.suffix.lower() not in VIDEO_EXTENSIONS:
            continue

        if is_extra(path.relative_to(folder_path)):
            continue

        if path.relative_to(folder_path).parts[0] == 'Result':
            continue
        if path.stat().st_size == 0:
            continue

        candidates.append(path)

    return sorted(candidates, key=lambda p: natural_sort_key(str(p.relative_to(folder_path))))


def find_largest_video_file(folder: str | Path):
    candidates = find_video_files(folder)

    if not candidates:
        return None

    return max(candidates, key=lambda p: p.stat().st_size)


def build_movie_target(metadata: dict, source_file: Path, root_path: str):
    title = safe_name(metadata["title"])
    year = safe_name(str(metadata["year"])) if metadata.get("year") else ""

    if year:
        file_name = f"{plex_title(title, year)} ({year}){source_file.suffix}"
    else:
        file_name = f"{title}{source_file.suffix}"

    return Path(root_path) / file_name


def build_show_target(
    metadata: dict,
    source_file: Path,
    root_path: str,
    season: int,
    episode: int,
    episode_title: str = "",
):
    title = safe_name(metadata["title"])
    year = safe_name(str(metadata["year"])) if metadata.get("year") else ""

    show_folder = f"{plex_title(title, year)} ({year})" if year else title
    season_folder = f"Season {season:02d}"

    if episode_title:
        clean_episode_title = safe_name(episode_title)
        file_name = (
            f"{show_folder} - S{season:02d}E{episode:02d} - "
            f"{clean_episode_title}{source_file.suffix}"
        )
    else:
        file_name = f"{show_folder} - S{season:02d}E{episode:02d}{source_file.suffix}"

    return Path(root_path) / show_folder / season_folder / file_name


def same_contents(source, target):
    if source.samefile(target):
        return True
    if source.stat().st_size != target.stat().st_size:
        return False
    with source.open('rb') as src, target.open('rb') as dst:
        for chunk in iter(lambda: src.read(1024 * 1024), b''):
            if chunk != dst.read(len(chunk)):
                return False
        return not dst.read(1)


def import_file(source: Path, target: Path, import_mode_override: str | None = None):
    media_root(target.parent)
    ensure_parent_dir(target)
    result = {'source': str(source), 'target': str(target)}
    if not source.stat().st_size:
        raise ValueError(f'Empty source: {source}')
    if target.is_symlink():
        raise FileExistsError(target)
    if target.exists():
        if same_contents(source, target):
            return dict(result, status='exists')
        raise FileExistsError(f'Конфликт с файлом медиатеки: {target}')

    mode = import_mode_override or IMPORT_MODE
    if mode in ('hardlink', 'move'):
        try:
            os.link(source, target)
        except FileExistsError:
            raise
        except OSError:
            pass  # Different devices: publish a verified private copy instead.
        else:
            sync_directory(target.parent)
            return dict(result, status='imported', method=mode)

    with reserve_media(target.parent, source.stat().st_size), tempfile.TemporaryDirectory(
        dir=target.parent, prefix='.import-'
    ) as folder:
        tmp = Path(folder) / 'partial'
        shutil.copy2(source, tmp)
        if not same_contents(source, tmp):
            raise IOError(f'Copy verification failed: {source}')
        chmod_path(tmp, FILE_MODE)
        chown_path(tmp)
        with tmp.open('rb') as f:
            os.fsync(f.fileno())
        publish_copy(tmp, target)
        sync_directory(target.parent)
    return dict(result, status='imported', method='copy' if mode == 'copy' else 'copy_fallback')


def library_root(media_type):
    return {'movie': MOVIES_PATH, 'tv': TV_PATH, 'anime': ANIME_PATH, 'cartoon': CARTOONS_PATH}[media_type]


def preview_movie_or_cartoon_from_path(source_path: str | Path, media_type: str, metadata: dict):
    source_root = Path(source_path)
    source = find_largest_video_file(source_root)

    if source is None:
        raise RuntimeError(f"Video file not found in {source_root}")

    target = build_movie_target(metadata, source, library_root(media_type))

    return {
        "status": "ok",
        "media_type": media_type,
        "source": str(source),
        "target": str(target),
        "import_mode": IMPORT_MODE,
        "mode": "single_video",
    }


def preview_series_or_anime_from_path(
    source_path: str | Path,
    media_type: str,
    metadata: dict,
    season: int = 1,
    start_episode: int = 1,
    episode: int = 1,
    episode_title: str = '',
    season_pack: bool = False,
):
    source_root = Path(source_path)
    files = find_video_files(source_root)

    if not files:
        raise RuntimeError(f"Video files not found in {source_root}")

    root_path = library_root(media_type)

    items = []
    used_episodes = set()
    locks = metadata.get('number_locks', 0)
    def assigned_season(path):
        if locks & 1:
            return season
        relative = path.relative_to(source_root) if source_root.is_dir() else path.name
        detected = season_number(relative)
        return season if detected is None or (len(files) == 1 and not season_pack and season != 1) else detected

    reserved = {(assigned_season(path), parse_episode_number_from_filename(path))
                for path in files}
    fallback_episode = start_episode

    for source in files:
        parsed_episode = parse_episode_number_from_filename(source)

        current_season = assigned_season(source)
        if locks & 4 and (season_pack or len(files) > 1):
            episode = fallback_episode
            fallback_episode += 1
        elif len(files) == 1 and not season_pack:
            if not locks & 2 and episode == 1 and parsed_episode is not None:
                episode = parsed_episode
        elif parsed_episode is not None:
            episode = parsed_episode
        else:
            while (current_season, fallback_episode) in used_episodes | reserved:
                fallback_episode += 1

            episode = fallback_episode
            fallback_episode += 1

        if not 0 <= episode <= 9999:
            raise ValueError('Недопустимый номер серии')
        used_episodes.add((current_season, episode))

        target = build_show_target(
            metadata=metadata,
            source_file=source,
            root_path=root_path,
            season=current_season,
            episode=episode,
            episode_title=episode_title if len(files) == 1 else "",
        )

        items.append(
            {
                "source": str(source),
                "target": str(target),
                "season": current_season,
                "episode": episode,
                "parsed_episode": parsed_episode,
                "episode_title": episode_title if len(files) == 1 else "",
            }
        )

    return {
        "status": "ok",
        "media_type": media_type,
        "source_root": str(source_root),
        "items": items,
        "count": len(items),
        "import_mode": IMPORT_MODE,
        "mode": "folder_episodes",
    }


def preview_import_from_path(
    source_path: str | Path,
    media_type: str,
    metadata: dict,
    season: int = 1,
    episode: int = 1,
    episode_title: str = "",
    season_pack: bool = False,
    start_episode: int = 1,
):
    from services.categories import media_format
    layout = media_format(media_type, metadata.get('media_format'))
    if layout == 'movie' and media_type in {'anime','movie','cartoon'}:
        return preview_movie_or_cartoon_from_path(
            source_path=source_path,
            media_type=media_type,
            metadata=metadata,
        )

    if layout == 'tv' and media_type in {'tv','anime','cartoon'}:
        return preview_series_or_anime_from_path(
            source_path=source_path,
            media_type=media_type,
            metadata=metadata,
            season=season,
            start_episode=start_episode if start_episode is not None else episode,
            episode=episode, episode_title=episode_title, season_pack=season_pack,
        )

    raise RuntimeError(f"Unknown media_type: {media_type}")


def import_from_path(
    source_path: str | Path,
    media_type: str,
    metadata: dict,
    season: int = 1,
    episode: int = 1,
    episode_title: str = "",
    season_pack: bool = False,
    start_episode: int = 1,
    import_mode_override: str | None = None,
):
    preview = preview_import_from_path(
        source_path=source_path,
        media_type=media_type,
        metadata=metadata,
        season=season,
        episode=episode,
        episode_title=episode_title,
        season_pack=season_pack,
        start_episode=start_episode,
    )

    if preview.get("mode") == "folder_episodes":
        results = []
        total_items = len(preview["items"])
        print(f"[importer] Starting batch import of {total_items} items...", flush=True)

        for idx, item in enumerate(preview["items"], 1):
            print(f"[importer] [{idx}/{total_items}] Importing: {Path(item['source']).name}", flush=True)
            result = import_file(
                Path(item["source"]),
                Path(item["target"]),
                import_mode_override=import_mode_override,
            )
            results.append(result)

        print(f"[importer] Batch import completed ({total_items} items)", flush=True)
        return {
            "status": "ok",
            "preview": preview,
            "imported_items": results,
        }

    print(f"[importer] Importing single media file: {Path(preview['source']).name}", flush=True)
    result = import_file(
        Path(preview["source"]),
        Path(preview["target"]),
        import_mode_override=import_mode_override,
    )

    return {
        "status": "ok",
        "preview": preview,
        "import": result,
    }


def preview_import(
    torrent: dict,
    media_type: str,
    metadata: dict,
    season: int = 1,
    episode: int = 1,
    episode_title: str = "",
    season_pack: bool = False,
    start_episode: int = 1,
):
    download_path = resolve_download_path(torrent)

    return preview_import_from_path(
        source_path=download_path,
        media_type=media_type,
        metadata=metadata,
        season=season,
        episode=episode,
        episode_title=episode_title,
        season_pack=season_pack,
        start_episode=start_episode,
    )


def import_from_torrent(
    torrent: dict,
    media_type: str,
    metadata: dict,
    season: int = 1,
    episode: int = 1,
    episode_title: str = "",
    season_pack: bool = False,
    start_episode: int = 1,
):
    download_path = resolve_download_path(torrent)

    return import_from_path(
        source_path=download_path,
        media_type=media_type,
        metadata=metadata,
        season=season,
        episode=episode,
        episode_title=episode_title,
        season_pack=season_pack,
        start_episode=start_episode,
    )


def import_from_staging_result(
    staging_path: str | Path,
    media_type: str,
    metadata: dict,
    season: int = 1,
    episode: int = 1,
    episode_title: str = "",
    season_pack: bool = False,
    start_episode: int = 1,
):
    result_path = Path(staging_path) / "Result"

    if not result_path.exists():
        raise RuntimeError(f"Result directory not found: {result_path}")

    # Result — временные файлы после mkvmerge. Их не нужно сидировать,
    # поэтому перемещаем в библиотеку, а не копируем.
    return import_from_path(
        source_path=result_path,
        media_type=media_type,
        metadata=metadata,
        season=season,
        episode=episode,
        episode_title=episode_title,
        season_pack=season_pack,
        start_episode=start_episode,
        import_mode_override="move",
    )


def cleanup_path(path: str | Path):
    target = Path(path)

    if not target.exists():
        return {
            "status": "not_found",
            "path": str(target),
        }

    if target.is_file():
        target.unlink()
    else:
        shutil.rmtree(target)

    return {
        "status": "deleted",
        "path": str(target),
    }
