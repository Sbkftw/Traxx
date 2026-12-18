"""Download workflow and CSV state updates."""

from __future__ import annotations

import hashlib
import json
import sys
from time import perf_counter
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional

from ..cli import print_error, print_info, print_success, print_warning, print_debug, summarize_error
from ..constants import DOWNLOAD_STATUS_FIELD
from ..utils import normalize_downloaded_value, parse_downloaded_value, sanitize_filename
from .matching import build_query, build_query_candidates, pick_best_candidate
from .metadata import tag_downloaded_file, find_downloaded_audio_file
from ..persistence import atomic_write_rows
from ..events import emit
from .runtime import (
    build_js_runtimes,
    detect_cookie_browser_candidates,
    stream_failure_hint,
    run_with_auth_fallback,
    run_ytdlp_command,
)


@dataclass(frozen=True)
class DownloadOptions:
    """Runtime options for one download session."""

    csv_path: Path
    download_dir: str
    playlist_name: str
    audio_format: str
    convert_audio: bool
    limit: Optional[int]
    dry_run: bool
    cookies_from_browser: str
    cookies_file: str
    verbose: bool = False


def set_downloaded_value(row: Dict[str, str], downloaded: bool) -> None:
    row[DOWNLOAD_STATUS_FIELD] = "yes" if downloaded else "no"


def ensure_download_status_field(rows: List[Dict[str, str]]) -> bool:
    added = False
    for row in rows:
        if DOWNLOAD_STATUS_FIELD not in row:
            row[DOWNLOAD_STATUS_FIELD] = "no"
            added = True
        else:
            row[DOWNLOAD_STATUS_FIELD] = normalize_downloaded_value(row.get(DOWNLOAD_STATUS_FIELD, ""))
    return added


def save_rows(csv_path: Path, rows: List[Dict[str, str]]) -> None:
    atomic_write_rows(csv_path, rows)


def track_identity(row: Dict[str, str]) -> str:
    raw = row.get("track_id", "").strip()
    if raw:
        return hashlib.sha256(raw.encode()).hexdigest()[:20]
    payload = {key: row.get(key, "") for key in ("track_name", "artists", "album", "duration_ms", "spotify_url")}
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def verified_audio_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in {".mp3", ".m4a", ".webm", ".opus", ".ogg", ".flac", ".wav", ".aac", ".mp4"} and path.stat().st_size > 0


def audio_output_templates(rows: List[Dict[str, str]], directory: Path) -> List[str]:
    """Readable names; reserve historical rows and never reuse an unknown file."""
    existing = {path.stem.casefold() for path in directory.iterdir() if path.is_file()} if directory.is_dir() else set()
    reserved: set[str] = set()
    templates = []
    for row in rows:
        title = (row.get("track_name") or "").strip() or "track"
        artists = (row.get("artists") or "").strip() or "Unknown Artist"
        base = sanitize_filename(f"{title} - {artists}")[:120]
        name = base
        number = 2
        downloaded = parse_downloaded_value(row.get(DOWNLOAD_STATUS_FIELD, ""))
        while name.casefold() in reserved or (not downloaded and name.casefold() in existing):
            name = f"{base} ({number})"
            number += 1
        reserved.add(name.casefold())
        templates.append(str(directory / name).replace("%", "%%") + ".%(ext)s")
    return templates


def reconcile_rows(rows: List[Dict[str, str]], options: DownloadOptions) -> None:
    """Check legacy files explicitly without deleting audio."""
    root = Path(options.download_dir) / sanitize_filename(options.playlist_name)
    for row in rows:
        if not parse_downloaded_value(row.get("downloaded", "")):
            continue
        recorded = row.get("download_path", "")
        path = Path(recorded) if recorded else None
        if path is None and root.exists():
            display = f"{(row.get('track_name') or '').strip()} - {(row.get('artists') or '').strip() or 'Unknown Artist'}"
            path = find_downloaded_audio_file(str(root / f"{sanitize_filename(display)}.%(ext)s"), options.audio_format)
        valid = path is not None and verified_audio_file(path)
        set_downloaded_value(row, valid)
        if valid:
            row["download_path"] = str(path.resolve())
    if not options.dry_run:
        save_rows(options.csv_path, rows)


def build_download_command(
    *,
    video_url: str,
    output_template: str,
    audio_format: str,
    convert_audio: bool,
    cookies_from_browser: str,
    cookies_file: str,
) -> List[str]:
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        video_url,
        "--no-playlist",
        "--no-overwrites",
        "--no-update",
        "-o",
        output_template,
    ]
    js_runtimes = build_js_runtimes()
    for runtime in js_runtimes:
        cmd.extend(["--js-runtimes", runtime])
    cmd.extend(["-x", "--audio-format", audio_format, "--audio-quality", "0"] if convert_audio else ["-f", "bestaudio/best"])
    if cookies_from_browser:
        cmd.extend(["--cookies-from-browser", cookies_from_browser])
    elif cookies_file:
        cmd.extend(["--cookies", cookies_file])
    return cmd


def build_dry_run_preview_command(
    *,
    query: str,
    output_template: str,
    audio_format: str,
    convert_audio: bool,
    cookies_from_browser: str,
    cookies_file: str,
) -> List[str]:
    preview_cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        f"ytsearch8:{query}",
        "--no-playlist",
        "--no-overwrites",
        "--no-update",
        "-o",
        output_template,
    ]
    js_runtimes = build_js_runtimes()
    for runtime in js_runtimes:
        preview_cmd.extend(["--js-runtimes", runtime])
    preview_cmd.extend(["-x", "--audio-format", audio_format, "--audio-quality", "0"] if convert_audio else ["-f", "bestaudio/best"])
    if cookies_from_browser:
        preview_cmd.extend(["--cookies-from-browser", cookies_from_browser])
    elif cookies_file:
        preview_cmd.extend(["--cookies", cookies_file])
    return preview_cmd


def download_tracks(rows: List[Dict[str, str]], options: DownloadOptions) -> None:
    started = perf_counter()
    if options.dry_run:
        rows = [dict(row) for row in rows]
    target_download_dir = str(Path(options.download_dir) / sanitize_filename(options.playlist_name))
    if not options.dry_run:
        Path(target_download_dir).mkdir(parents=True, exist_ok=True)
    errors = 0
    processed = 0
    downloaded = 0
    skipped_already_downloaded = sum(parse_downloaded_value(row.get(DOWNLOAD_STATUS_FIELD, "")) for row in rows)
    pending = sum(bool(build_query(row)) and not parse_downloaded_value(row.get(DOWNLOAD_STATUS_FIELD, "")) for row in rows)
    invalid = len(rows) - skipped_already_downloaded - pending
    match_failures = download_failures = 0
    limited = False
    reported_hints: set[str] = set()
    emit("download_started", total=len(rows), pending=pending, already_downloaded=skipped_already_downloaded)
    print_info(f"Playlist: {options.playlist_name} | total={len(rows)}, already_downloaded={skipped_already_downloaded}, pending={pending}")
    if invalid:
        print_warning(f"{invalid} row(s) ignored: missing track title.")
    if options.dry_run:
        print_info("Preview only: no files changed; YouTube candidate verification is skipped.")
    cookie_browser_candidates = detect_cookie_browser_candidates()

    for row, output_template in zip(rows, audio_output_templates(rows, Path(target_download_dir))):
        # Dry runs limit previews because no downloads are performed.
        completed = processed if options.dry_run else downloaded
        if options.limit is not None and completed >= options.limit:
            limited = processed < pending
            print_info(f"Session limit reached: {options.limit}.")
            break
        if not build_query(row):
            continue
        # The CSV is the durable download history, even after audio is moved or
        # removed. Only explicit --reconcile may reset a successful status.
        if parse_downloaded_value(row.get(DOWNLOAD_STATUS_FIELD, "")):
            continue

        track_name = (row.get("track_name") or "").strip() or "track"
        artists = (row.get("artists") or "").strip() or "Unknown Artist"
        display_name = f"{track_name} - {artists}"
        processed += 1
        track_started = perf_counter()
        emit("track_started", track=display_name)
        print_info(f"[{processed}/{pending}] {display_name}")
        last_error = ""

        if options.dry_run:
            candidates = build_query_candidates(row)
            preview_query = candidates[0] if candidates else f"{track_name} audio"
            preview_cmd = build_dry_run_preview_command(
                query=preview_query,
                output_template=output_template,
                audio_format=options.audio_format,
                convert_audio=options.convert_audio,
                cookies_from_browser=options.cookies_from_browser,
                cookies_file=options.cookies_file,
            )
            run_ytdlp_command(preview_cmd, dry_run=True)
            emit("track_finished", processed=processed, downloaded=0, failed=0, previews=processed)
            continue

        selected_entry = None
        selected_reason = ""
        selected_query = ""
        for candidate in build_query_candidates(row):
            entry, reason = pick_best_candidate(
                row,
                candidate,
                options.dry_run,
                options.cookies_from_browser,
                options.cookies_file,
                cookie_browser_candidates,
            )
            if entry is None:
                last_error = reason
                continue
            selected_entry, selected_reason, selected_query = entry, reason, candidate
            break

        if selected_entry is None:
            errors += 1
            match_failures += 1
            set_downloaded_value(row, downloaded=False)
            save_rows(options.csv_path, rows)
            print_error(f"{display_name}: no matching YouTube result ({summarize_error(last_error)}).")
            if last_error:
                print_debug(f"Selection detail: {last_error}", enabled=options.verbose)
            emit("track_finished", processed=processed, downloaded=downloaded, failed=errors)
            continue

        video_id = str(selected_entry.get("id") or "").strip()
        video_url = f"https://www.youtube.com/watch?v={video_id}"
        video_title = str(selected_entry.get("title") or "<untitled>")
        print_debug(f"Selected match: {video_title} (query: {selected_query})", enabled=options.verbose)
        print_debug(f"Match score: {selected_reason}", enabled=options.verbose)

        cmd = build_download_command(
            video_url=video_url,
            output_template=output_template,
            audio_format=options.audio_format,
            convert_audio=options.convert_audio,
            cookies_from_browser=options.cookies_from_browser,
            cookies_file=options.cookies_file,
        )

        emit("phase", phase="downloading", track=display_name)
        run = run_with_auth_fallback(
            cmd,
            options.dry_run,
            options.cookies_from_browser,
            options.cookies_file,
            cookie_browser_candidates,
        )
        actual_path = find_downloaded_audio_file(output_template, options.audio_format) if run.returncode == 0 else None
        if run.returncode == 0 and actual_path is not None and verified_audio_file(actual_path):
            row["download_path"] = str(actual_path.resolve())
            row["youtube_url"] = video_url
            emit("phase", phase="tagging", track=display_name)
            metadata_result = tag_downloaded_file(output_template, options.audio_format, row)
            if metadata_result.message:
                print_warning(metadata_result.message)
            set_downloaded_value(row, downloaded=True)
            save_rows(options.csv_path, rows)
            print_success(f"Downloaded in {perf_counter() - track_started:.1f}s | success={downloaded + 1}, failed={errors}")
            downloaded += 1
            emit("track_finished", processed=processed, downloaded=downloaded, failed=errors)
            continue

        output = (run.stderr.strip() or run.stdout.strip())
        errors += 1
        download_failures += 1
        set_downloaded_value(row, downloaded=False)
        save_rows(options.csv_path, rows)
        if run.returncode == 0:
            output = "Download command succeeded but no non-empty audio file was found."
        if output:
            if "Please sign in" in output:
                hint = "Tip: use --cookies-from-browser edge|chrome|firefox or --cookies <file.txt>."
                if hint not in reported_hints:
                    print_info(hint)
                    reported_hints.add(hint)
            hint = stream_failure_hint(output)
            if hint and hint not in reported_hints:
                print_info(hint)
                reported_hints.add(hint)
            print_error(f"{display_name}: {summarize_error(output)}")
            print_debug(output, enabled=options.verbose)
        emit("track_finished", processed=processed, downloaded=downloaded, failed=errors)

    if not options.dry_run:
        save_rows(options.csv_path, rows)
    elapsed = perf_counter() - started
    emit("download_finished", processed=processed, downloaded=downloaded, failed=errors,
         pending=pending, remaining=pending - downloaded, already_downloaded=skipped_already_downloaded,
         limited=limited, dry_run=options.dry_run, previews=processed if options.dry_run else 0, elapsed=elapsed)
    print_info(f"Summary: processed={processed}, downloaded={downloaded}, failed={errors}, skipped_already_downloaded={skipped_already_downloaded}")
    print_info(f"Remaining={pending - downloaded} | no_match={match_failures}, download_errors={download_failures} | elapsed={elapsed:.1f}s" + (f" | previews={processed}" if options.dry_run else ""))
    if downloaded:
        print_info(f"Files: {target_download_dir}")
