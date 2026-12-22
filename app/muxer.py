import asyncio
from services import staging as stage_files
import json
import logging
import re
import config
import uuid
import subprocess
import threading
from collections import deque
from pathlib import Path
from typing import Any

from database import update_mux_selection
from media_inspector import inspect_file_with_mkvmerge, track_layout
from media_scan import (
    VIDEO_EXTENSIONS,
    build_episode_map,
    natural_sort_key,
    parse_episode_number_from_filename,
    scan_release,
    season_number,
)
from mux_builder import build_advanced_mkvmerge_cmd
from space_manager import check_media, reserve_media

logger = logging.getLogger(__name__)

PROGRESS_REGEX = re.compile(r"Progress:\s*(\d+(?:\.\d+)?)%")


def parse_mkvmerge_progress(text: str) -> float | None:
    """
    Parses 'Progress: XX%' from text. Returns the last percentage found as a float, or None.
    Example: 'Progress: 73%' -> 73.0
    """
    matches = PROGRESS_REGEX.findall(text)
    if matches:
        try:
            return float(matches[-1])
        except (ValueError, TypeError):
            return None
    return None


class MuxProgressTracker:
    """
    Maintains in-memory state of active muxing jobs for real-time progress tracking.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._jobs: dict[int, dict[str, Any]] = {}

    def start_job(self, job_id: int, total_files: int, first_file_name: str = "") -> dict[str, Any]:
        with self._lock:
            state = {
                "job_id": job_id,
                "status": "muxing",
                "current_file_index": 1 if total_files > 0 else 0,
                "total_files": total_files,
                "current_percent": 0.0,
                "overall_percent": 0.0,
                "current_file_name": first_file_name,
                "log": [],
                "error": None,
            }
            self._jobs[job_id] = state
            return dict(state)

    def update_progress(
        self,
        job_id: int,
        current_percent: float,
        current_file_index: int | None = None,
        current_file_name: str | None = None,
    ) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return

            if current_file_index is not None:
                job["current_file_index"] = current_file_index
            if current_file_name is not None:
                job["current_file_name"] = current_file_name

            clamped_current = max(0.0, min(100.0, float(current_percent)))
            job["current_percent"] = round(clamped_current, 1)

            total = max(1, job["total_files"])
            file_idx = max(1, job["current_file_index"])
            # overall: ((completed files + progress on current file) / total) * 100
            overall = ((file_idx - 1 + (clamped_current / 100.0)) / total) * 100.0
            job["overall_percent"] = round(max(0.0, min(100.0, overall)), 1)

    def add_log(self, job_id: int, message: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job["log"].append(message)
                if len(job["log"]) > 200:
                    job["log"] = job["log"][-200:]

    def complete_job(self, job_id: int) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job["status"] = "completed"
                job["current_percent"] = 100.0
                job["overall_percent"] = 100.0

    def fail_job(self, job_id: int, error: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job["status"] = "error"
                job["error"] = error

    def get_progress(self, job_id: int) -> dict[str, Any] | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            return dict(job)

    def get_all_active(self) -> dict[int, dict[str, Any]]:
        with self._lock:
            return {jid: dict(data) for jid, data in self._jobs.items() if data["status"] == "muxing"}

    def clear_job(self, job_id: int) -> None:
        with self._lock:
            self._jobs.pop(job_id, None)


# Global tracker instance
progress_tracker = MuxProgressTracker()


def get_mux_progress(job_id: int) -> dict[str, Any] | None:
    return progress_tracker.get_progress(job_id)


def get_all_active_mux() -> dict[int, dict[str, Any]]:
    return progress_tracker.get_all_active()


def find_group_by_id(groups: list[dict], group_id: str):
    for group in groups:
        if group.get("id") == group_id:
            return group
    return None


def group_files_to_paths(group: dict) -> list[Path]:
    files = []
    for item in group.get("files", []):
        path = Path(item["path"])
        if path.exists():
            files.append(path)
    return sorted(files, key=lambda p: natural_sort_key(str(p)))


def build_order_map(files: list[Path]) -> dict[int, Path]:
    return {
        index: path
        for index, path in enumerate(sorted(files, key=lambda p: natural_sort_key(str(p))))
    }


def match_external_file(
    video_file: Path,
    video_index: int,
    selected_files: list[Path],
    selected_episode_map: dict[int, Path],
    selected_order_map: dict[int, Path],
) -> Path | None:
    """
    Match by episode, unique equal stem or a single unnumbered track.
    """
    video_episode = parse_episode_number_from_filename(video_file)

    if selected_episode_map and video_episode is None:
        return None
    if selected_episode_map and video_episode is not None:
        season = season_number(video_file)
        candidates = [path for path in selected_files
                      if parse_episode_number_from_filename(path) == video_episode
                      and (season is None or season_number(path) in (season, None))]
        return candidates[0] if len(candidates) == 1 else None
    # An equal number of unnumbered files is not enough to infer their order.
    if len(selected_files) > 1:
        matches = [path for path in selected_files if path.stem.casefold() == video_file.stem.casefold()]
        return matches[0] if len(matches) == 1 else None
    return selected_order_map.get(video_index)


def make_output_name(video_file: Path) -> str:
    return f"{video_file.stem}.muxed.mkv"


def build_mkvmerge_command(
    output_file: Path,
    video_file: Path,
    audio_files: list[tuple[Path, str]],
    subtitle_files: list[tuple[Path, str]],
) -> list[str]:
    """
    Legacy command builder kept for backward compatibility.
    """
    cmd = [
        "mkvmerge",
        "-o",
        str(output_file),
        str(video_file),
    ]

    for audio_file, track_name in audio_files:
        cmd.extend(
            [
                "--language",
                "0:rus",
                "--track-name",
                f"0:{track_name}",
                str(audio_file),
            ]
        )

    for subtitle_file, track_name in subtitle_files:
        cmd.extend(
            [
                "--language",
                "0:rus",
                "--track-name",
                f"0:{track_name}",
                str(subtitle_file),
            ]
        )

    return cmd


def run_command(cmd: list[str]) -> dict[str, Any]:
    """
    Synchronous subprocess runner with real-time stdout capture.
    """
    process = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=False,
    )
    return {
        "returncode": process.returncode,
        "stdout": process.stdout,
        "stderr": process.stderr,
    }


async def run_cmd_async_with_progress(
    cmd: list[str],
    job_id: int | None = None,
    tracker: MuxProgressTracker | None = None,
) -> dict[str, Any]:
    """
    Runs an mkvmerge command asynchronously while parsing progress and updating tracker.
    """
    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    stdout_chunks = deque(maxlen=128)
    stderr_chunks = deque(maxlen=128)

    async def read_stdout():
        buffer = ""
        while True:
            chunk = await process.stdout.read(256)
            if not chunk:
                break
            text = chunk.decode("utf-8", errors="replace")
            stdout_chunks.append(text)
            buffer += text
            p = parse_mkvmerge_progress(buffer)
            if p is not None and tracker and job_id is not None:
                tracker.update_progress(job_id, current_percent=p)
            if len(buffer) > 512:
                buffer = buffer[-256:]

    async def read_stderr():
        while True:
            chunk = await process.stderr.read(256)
            if not chunk:
                break
            stderr_chunks.append(chunk.decode("utf-8", errors="replace"))

    try:
        async with asyncio.timeout(config.MUX_TIMEOUT_SECONDS):
            await asyncio.gather(read_stdout(), read_stderr(), process.wait())
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()

    return {
        "returncode": process.returncode,
        "stdout": "".join(stdout_chunks),
        "stderr": "".join(stderr_chunks),
    }


def _prepare_groups_for_matching(staging: Path, scan: dict, selected_tracks: dict):
    """
    Extracts audio and subtitle group matchers from selected_tracks.
    Supports both legacy {audio: [{group_id, track_name}], subtitles: [...]}
    and advanced custom track options.
    """
    selected_audio = selected_tracks.get("audio") or selected_tracks.get("external_audio") or []
    selected_subtitles = selected_tracks.get("subtitles") or selected_tracks.get("external_subtitles") or []

    audio_group_data = []
    for sel in selected_audio:
        group_id = sel.get("group_id")
        track_name = sel.get("track_name") or "RUS Dub"
        language = sel.get("language") or "rus"
        is_default = bool(sel.get("is_default", False))
        is_forced = bool(sel.get("is_forced", False))
        sync_ms = sel.get("sync_ms")

        group = find_group_by_id(scan.get("audio_groups", []), group_id) if group_id else None
        files = group_files_to_paths(group) if group else []

        # If direct path given instead of group
        direct_path = sel.get("path")
        if not files and direct_path and Path(direct_path).exists():
            files = [Path(direct_path)]

        audio_group_data.append(
            {
                "group": group,
                "mapping": sel.get("mapping") or {},
                "used": set(),
                "track_name": track_name,
                "language": language,
                "is_default": is_default,
                "is_forced": is_forced,
                "sync_ms": sync_ms,
                "files": files,
                "episode_map": build_episode_map(files, staging),
                "order_map": build_order_map(files),
            }
        )

    subtitle_group_data = []
    for sel in selected_subtitles:
        group_id = sel.get("group_id")
        track_name = sel.get("track_name") or "RUS Sub"
        language = sel.get("language") or "rus"
        is_default = bool(sel.get("is_default", False))
        is_forced = bool(sel.get("is_forced", False))
        sync_ms = sel.get("sync_ms")

        group = find_group_by_id(scan.get("subtitle_groups", []), group_id) if group_id else None
        files = group_files_to_paths(group) if group else []

        direct_path = sel.get("path")
        if not files and direct_path and Path(direct_path).exists():
            files = [Path(direct_path)]

        subtitle_group_data.append(
            {
                "group": group,
                "mapping": sel.get("mapping") or {},
                "used": set(),
                "track_name": track_name,
                "language": language,
                "is_default": is_default,
                "is_forced": is_forced,
                "sync_ms": sync_ms,
                "files": files,
                "episode_map": build_episode_map(files, staging),
                "order_map": build_order_map(files),
            }
        )

    return audio_group_data, subtitle_group_data


def resolve_track(group, staging, video, index):
    key = str(video.relative_to(staging))
    manual = group['mapping'].get(key)
    if manual:
        matched = staging / manual
        if matched not in group['files']:
            raise ValueError(f'Нет такой дорожки в группе: {manual}')
    else:
        matched = match_external_file(video, index, group['files'], group['episode_map'], group['order_map'])
    if not matched or matched in group['used']:
        raise ValueError(f'Укажите отдельную дорожку для каждой серии: {key}')
    group['used'].add(matched)
    return matched


def verify_tracks(original, output, selection, audio, subs):
    advanced = any(k in selection for k in ('keep_internal_audio_ids','keep_internal_subtitle_ids'))
    expected = {}
    actual = []
    for kind in ('video','audio','subtitle'):
        key = kind + '_tracks'
        keep = selection.get(f'keep_internal_{kind}_ids') or []
        for track in original[key]:
            if kind == 'video' or not advanced or track['id'] in keep:
                expected[(0,track['id'])] = (kind, track)
        actual.extend((track['id'],kind,track) for track in output[key])
    for index, track in enumerate(audio + subs, 1):
        expected[(index,0)] = ('audio' if index <= len(audio) else 'subtitle', track)
    order = selection.get('track_order') or []
    if isinstance(order,str):
        order = order.split(',')
    keys = [tuple(map(int,key.split(':'))) for key in order] or sorted(expected)
    if len(keys) != len(actual) or set(keys) != set(expected):
        raise ValueError('Не совпадает число или порядок дорожек')
    for spec, (_, actual_kind, track) in zip(keys, sorted(actual)):
        kind, src = expected[spec]
        if kind != actual_kind:
            raise ValueError(f'Неверный тип дорожки: {spec}')
        if kind == 'video' or not advanced:
            continue
        default = selection.get(f'default_{kind}_track_spec')
        flag = tuple(default) == spec if default is not None else src.get('default_track',src.get('is_default',False))
        forced = src.get('forced_track',src.get('is_forced',False))
        if kind == 'subtitle' and spec[0]==0 and 'forced_internal_subtitle_ids' in selection:
            forced = spec[1] in selection['forced_internal_subtitle_ids']
        if (src['language'] not in (track['language'],track['language_ietf']) or
                src.get('name',src.get('track_name','')) != track['name'] or
                flag != track['default_track'] or forced != track['forced_track']):
            raise ValueError(f'Не совпадает язык, имя или флаги дорожки: {spec}')


def _build_command_for_video(
    staging: Path,
    video_file: Path,
    index: int,
    output_file: Path,
    audio_group_data: list[dict],
    subtitle_group_data: list[dict],
    selected_tracks: dict,
):
    matched_audio: list[dict[str, Any]] = []
    for gdata in audio_group_data:
        matched = resolve_track(gdata, staging, video_file, index)
        if matched:
            matched_audio.append(
                {
                    "path": matched,
                    "track_name": gdata["track_name"],
                    "language": gdata["language"],
                    "is_default": gdata["is_default"],
                    "is_forced": gdata["is_forced"],
                    "sync_ms": gdata["sync_ms"],
                }
            )

    matched_subtitles: list[dict[str, Any]] = []
    for gdata in subtitle_group_data:
        matched = resolve_track(gdata, staging, video_file, index)
        if matched:
            matched_subtitles.append(
                {
                    "path": matched,
                    "track_name": gdata["track_name"],
                    "language": gdata["language"],
                    "is_default": gdata["is_default"],
                    "is_forced": gdata["is_forced"],
                    "sync_ms": gdata["sync_ms"],
                }
            )

    # Check whether internal track settings are explicitly provided
    has_internal_audio_spec = "keep_internal_audio_ids" in selected_tracks
    has_internal_sub_spec = "keep_internal_subtitle_ids" in selected_tracks

    if not has_internal_audio_spec and not has_internal_sub_spec:
        # Legacy behavior: if neither keep_internal_* is defined, use legacy command
        # which retains all original tracks without flags
        legacy_audio = [(m["path"], m["track_name"]) for m in matched_audio]
        legacy_subs = [(m["path"], m["track_name"]) for m in matched_subtitles]
        cmd = build_mkvmerge_command(
            output_file=output_file,
            video_file=video_file,
            audio_files=legacy_audio,
            subtitle_files=legacy_subs,
        )
    else:
        cmd = build_advanced_mkvmerge_cmd(
            output_file=output_file,
            video_file=video_file,
            keep_internal_audio_ids=selected_tracks.get("keep_internal_audio_ids"),
            keep_internal_subtitle_ids=selected_tracks.get("keep_internal_subtitle_ids"),
            external_audio=matched_audio,
            external_subtitles=matched_subtitles,
            default_audio_track_spec=selected_tracks.get("default_audio_track_spec"),
            default_subtitle_track_spec=selected_tracks.get("default_subtitle_track_spec"),
            track_order=selected_tracks.get("track_order"),
            forced_internal_subtitle_ids=selected_tracks.get('forced_internal_subtitle_ids'),
        )

    return cmd, matched_audio, matched_subtitles


async def mux_release_async(staging_path, selected_tracks, job_id=None, tracker=None):
    folder = Path(staging_path) / 'Result' / uuid.uuid4().hex
    created = {}
    try:
        return await _mux_attempt(folder, staging_path, selected_tracks, job_id, tracker, created)
    except BaseException:
        await asyncio.to_thread(stage_files.discard_attempt, folder, created)
        raise


async def _mux_attempt(
    result_dir,
    staging_path: str | Path,
    selected_tracks: dict,
    job_id: int | None = None,
    tracker: MuxProgressTracker | None = None,
    created=None,
) -> dict[str, Any]:
    """
    Asynchronously executes mkvmerge for all video files in staging_path with real-time progress.
    """
    staging = Path(staging_path)
    scan = await asyncio.to_thread(scan_release, staging)

    video_items = scan.get("videos", [])
    video_files = [
        Path(item["path"])
        for item in video_items
        if Path(item["path"]).exists()
    ]
    video_files = sorted(video_files, key=lambda p: natural_sort_key(str(p.relative_to(staging))))

    if not video_files:
        raise RuntimeError(f"No video files found in staging path: {staging}")

    total_files = len(video_files)
    if tracker and job_id is not None:
        tracker.start_job(job_id=job_id, total_files=total_files, first_file_name=video_files[0].name)

    audio_group_data, subtitle_group_data = _prepare_groups_for_matching(staging, scan, selected_tracks)

    for group in audio_group_data + subtitle_group_data:
        if not group['mapping'] and not group['episode_map'] and len(group['files']) != len(video_files):
            raise ValueError('Число внешних дорожек и серий различается')
    names = [path.relative_to(staging).parent / make_output_name(path) for path in video_files]
    if len(set(names)) != len(names):
        raise ValueError('Совпадают имена выходных файлов')
    originals = []
    baseline = None
    for video in video_files:
        inspected = await asyncio.to_thread(inspect_file_with_mkvmerge, video)
        originals.append(inspected)
        signature = track_layout(inspected)
        if baseline is not None and signature != baseline:
            raise ValueError(f'Разный состав дорожек: {video.name}')
        baseline = signature
        for key, kind in [('keep_internal_audio_ids', 'audio_tracks'),
                          ('keep_internal_subtitle_ids', 'subtitle_tracks')]:
            if not set(selected_tracks.get(key) or []) <= {t['id'] for t in inspected[kind]}:
                raise ValueError(f'Неизвестная дорожка: {video.name}')
    # Resolve the whole series before touching any previous result.
    commands = []
    for index, video_file in enumerate(video_files):
        commands.append(_build_command_for_video(
            staging, video_file, index, result_dir / names[index],
            audio_group_data, subtitle_group_data, selected_tracks,
        ))
    peak = sum(p.stat().st_size for p in video_files) + sum(
        t['path'].stat().st_size for _, audio, subs in commands for t in audio + subs)
    check_media(staging, int(peak * 1.05))
    result_dir.mkdir(parents=True)
    warnings = []
    items = []

    for index, video_file in enumerate(video_files):
        output_file = result_dir / names[index]
        output_file.parent.mkdir(parents=True, exist_ok=True)

        if tracker and job_id is not None:
            tracker.update_progress(
                job_id=job_id,
                current_percent=0.0,
                current_file_index=index + 1,
                current_file_name=video_file.name,
            )

        cmd, matched_audio, matched_subtitles = commands[index]

        total_bytes = video_file.stat().st_size + sum(
            track['path'].stat().st_size for track in matched_audio + matched_subtitles)
        if output_file.exists():
            raise FileExistsError(output_file)
        with reserve_media(result_dir, int(total_bytes * 1.05)):
            try:
                res = await run_cmd_async_with_progress(cmd, job_id=job_id, tracker=tracker)
            finally:
                if created is not None and output_file.is_file():
                    created[output_file] = stage_files.identity(output_file)
        if res['returncode'] == 1:
            warnings.append(res['stderr'] or res['stdout'])
        if res["returncode"] not in (0, 1) or not output_file.is_file():
            raise RuntimeError(
                f"mkvmerge failed for {video_file}\nSTDOUT:\n{res['stdout']}\nSTDERR:\n{res['stderr']}"
            )

        if tracker and job_id is not None:
            tracker.update_progress(
                job_id=job_id,
                current_percent=100.0,
                current_file_index=index + 1,
                current_file_name=video_file.name,
            )

        checked = await asyncio.to_thread(inspect_file_with_mkvmerge, output_file)
        verify_tracks(originals[index], checked, selected_tracks, matched_audio, matched_subtitles)
        if job_id is not None and tracker is progress_tracker:
            await asyncio.to_thread(stage_files.register, job_id, output_file)
        items.append(
            {
                "video": str(video_file),
                "identity": stage_files.identity(output_file),
                "output": str(output_file),
                "audio": [
                    {
                        "path": str(m["path"]),
                        "track_name": m["track_name"],
                    }
                    for m in matched_audio
                ],
                "subtitles": [
                    {
                        "path": str(m["path"]),
                        "track_name": m["track_name"],
                    }
                    for m in matched_subtitles
                ],
                "command": cmd,
                "stdout": res["stdout"],
                "stderr": res["stderr"],
            }
        )

    summary = {
        "status": "ok",
        "staging_path": str(staging),
        "result_dir": str(result_dir),
        "selected_tracks": selected_tracks,
        "items": items,
        "warnings": warnings,
    }

    summary_path = result_dir / "mux_summary.json"
    with summary_path.open('x', encoding='utf-8') as report:
        json.dump(summary, report, ensure_ascii=False, indent=2)
    if created is not None:
        created[summary_path] = stage_files.identity(summary_path)
    if job_id is not None and tracker is progress_tracker:
        await asyncio.to_thread(stage_files.register, job_id, summary_path)

    return summary


def mux_release(
    staging_path: str | Path,
    selected_tracks: dict,
    job_id: int | None = None,
) -> dict[str, Any]:
    """
    Synchronous entry point for muxing (for compatibility and synchronous contexts).
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if loop and loop.is_running():
        import concurrent.futures

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(
                asyncio.run,
                mux_release_async(staging_path, selected_tracks, job_id=job_id, tracker=progress_tracker),
            ).result()
    else:
        return asyncio.run(
            mux_release_async(staging_path, selected_tracks, job_id=job_id, tracker=progress_tracker)
        )


_slots = asyncio.Semaphore(config.MUX_MAX_PARALLEL)


async def run_mux_job_async(
    job_id: int,
    staging_path: str | Path,
    selected_tracks: dict,
    previous_result: str = "",
) -> dict[str, Any]:
    """
    Complete background task spawned when muxing is initiated.
    Executes muxing, updates database status, and updates progress tracker.
    """
    try:
        async with _slots:
            mux_result = await mux_release_async(staging_path, selected_tracks, job_id, progress_tracker)

        await asyncio.to_thread(stage_files.commit_mux, job_id, mux_result)

        progress_tracker.complete_job(job_id)
        return mux_result

    except (Exception, asyncio.CancelledError) as exc:
        logger.exception("Background mux job %s failed: %s", job_id, exc)
        from database import get_job_by_id
        previous = await asyncio.to_thread(get_job_by_id, job_id)
        if previous and previous['status'] == 'muxing':
            await asyncio.to_thread(
                update_mux_selection, job_id=job_id, status='mux_review' if previous_result else 'needs_mux',
                mux_result_path=previous_result, selected_tracks=previous['selected_tracks'] if previous_result else selected_tracks,
                error=str(exc) or 'Склейка отменена',
            )
        progress_tracker.fail_job(job_id, str(exc))
        return {"status": "error"}
    finally:
        progress_tracker.clear_job(job_id)


def has_result_files(staging_path: str | Path) -> bool:
    return bool(list_result_video_files(staging_path))


def list_result_video_files(staging_path: str | Path) -> list[Path]:
    result_dir = Path(staging_path) / "Result"
    if not result_dir.exists():
        return []
    return sorted(
        [
            path
            for path in result_dir.rglob('*')
            if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS
        ],
        key=lambda p: natural_sort_key(p.name),
    )
