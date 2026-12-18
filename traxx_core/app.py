"""CLI orchestration for Traxx."""

from __future__ import annotations

import argparse
import csv
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from contextlib import ExitStack, contextmanager
from .persistence import file_lock
from .downloading.direct import canonical_youtube_url, download_direct
from .downloading.workflow import reconcile_rows
from .batch import discover_playlists, WorkerPool
from .events import emit, event_handler, has_handler, write_event
from .progress import ProgressDisplay

from .cli import print_banner, print_error, print_info, print_section, print_success, print_warning
from .cli import set_verbose, print_debug
from .constants import DEFAULT_DOWNLOAD_DIR, DEFAULT_SCOPE
from .csv_store import merge_tracks_with_existing_csv, rows_to_string_rows, write_csv, find_registered_playlist_csv
from .downloader import (
    DownloadOptions,
    download_tracks,
    ensure_download_status_field,
    ensure_ytdlp_installed,
    has_ffmpeg,
    preflight_ytdlp_runtime_check,
    save_rows,
)
from .spotify import extract_playlist_id, fetch_all_tracks, get_user_access_token, run_diagnostics
from .utils import load_dotenv, sanitize_filename, parse_downloaded_value


@dataclass(frozen=True)
class SpotifyCredentials:
    client_id: str
    client_secret: str
    redirect_uri: str
    scope: str


def get_env_or_exit(name: str) -> str:
    value = os.getenv(name, "").strip()
    if value:
        return value
    print_error(f"Missing required environment variable: {name} (.env)")
    sys.exit(1)


def load_spotify_credentials() -> SpotifyCredentials:
    return SpotifyCredentials(
        client_id=get_env_or_exit("SPOTIFY_CLIENT_ID"),
        client_secret=get_env_or_exit("SPOTIFY_CLIENT_SECRET"),
        redirect_uri=get_env_or_exit("SPOTIFY_REDIRECT_URI"),
        scope=os.getenv("SPOTIFY_SCOPE", DEFAULT_SCOPE).strip() or DEFAULT_SCOPE,
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate/merge a Spotify playlist CSV, then download pending tracks from YouTube."
    )
    parser.add_argument("playlist", nargs="?", help="Spotify playlist URL or ID. Overrides SPOTIFY_PLAYLIST_URL when provided.")
    parser.add_argument("--playlist-url", dest="playlist_url", default="", help="Spotify playlist URL or ID. Overrides SPOTIFY_PLAYLIST_URL when provided.")
    parser.add_argument("--no-download", action="store_true", help="Generate/merge CSV only.")
    parser.add_argument("--all", action="store_true", help="Sync registered playlists and show all downloads in this terminal. Default with no input.")
    parser.add_argument("--jobs", type=int, default=3, help="Maximum simultaneous playlist downloads (default: 3).")
    parser.add_argument("--no-progress", action="store_true", help="Use plain logs instead of the live dashboard.")
    parser.add_argument("-v", "--verbose", action="store_true", help="Show technical diagnostics and full yt-dlp errors.")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--youtube-url", help="Download one YouTube video into downloads/youtube-direct without Spotify.")
    parser.add_argument("--reconcile", action="store_true", help="Explicitly verify downloaded files and reset missing/empty ones to downloaded=no before resuming.")
    parser.add_argument("--csv", type=Path, help="Download directly from an existing CSV without contacting Spotify. Updates this CSV; uses its filename as the download subfolder.")
    parser.add_argument("--download-dir", default=DEFAULT_DOWNLOAD_DIR, help="Download target folder (default: downloads).")
    parser.add_argument("--audio-format", default="mp3", help="Target audio format when ffmpeg is available (default: mp3).")
    parser.add_argument("--limit", type=int, default=None, help="Maximum successful downloads this run (positive integer). In dry-run mode, limits previews.")
    parser.add_argument("--dry-run", action="store_true", help="Print yt-dlp commands without downloading.")
    parser.add_argument("--cookies-from-browser", default=os.getenv("YTDLP_COOKIES_FROM_BROWSER", ""), help="Browser cookies source: edge/chrome/firefox.")
    parser.add_argument("--cookies", default=os.getenv("YTDLP_COOKIES_FILE", ""), help="Path to Netscape cookies file.")
    args = parser.parse_args()
    args.all = args.all or not (args.playlist or args.playlist_url or args.csv or args.youtube_url or args.worker)
    if args.jobs <= 0:
        parser.error("--jobs must be a positive integer.")
    if args.all and (args.csv or args.playlist or args.playlist_url or args.youtube_url or args.worker):
        parser.error("--all cannot be combined with a single playlist, --csv or --youtube-url.")
    if args.worker and args.csv is None:
        parser.error("--worker requires --csv.")
    if args.youtube_url:
        if args.csv or args.playlist or args.playlist_url or args.no_download or args.reconcile:
            parser.error("--youtube-url cannot be combined with Spotify/CSV inputs or --reconcile.")
        try:
            args.youtube_url = canonical_youtube_url(args.youtube_url)
        except ValueError as exc:
            parser.error(str(exc))
    if args.limit is not None and args.limit <= 0:
        parser.error("--limit must be a positive integer.")
    if args.csv is not None:
        if args.playlist or args.playlist_url or args.no_download:
            parser.error("--csv cannot be combined with a playlist or --no-download.")
        if not args.csv.is_file():
            parser.error(f"CSV file not found: {args.csv}")
    return args


@contextmanager
def execution_progress(name: str, args: argparse.Namespace):
    if has_handler():
        yield
    else:
        with ProgressDisplay([("single", name)], no_progress=args.no_progress, verbose=args.verbose, dry_run=args.dry_run) as display:
            with event_handler(display.callback("single")):
                yield


def run_download_stage(rows: list[dict[str, object]], csv_path: str, playlist_name: str, args: argparse.Namespace) -> None:
    convert_audio = has_ffmpeg()
    row_dicts = rows_to_string_rows(rows)
    if ensure_download_status_field(row_dicts) and not args.dry_run:
        save_rows(Path(csv_path), row_dicts)
    has_pending = any(row.get("track_name", "").strip() and not parse_downloaded_value(row.get("downloaded")) for row in row_dicts)
    if has_pending or args.reconcile:
        ensure_ytdlp_installed()
        preflight_ytdlp_runtime_check()
        if not convert_audio:
            print_warning("ffmpeg/ffprobe not found. Audio will be downloaded without conversion.")

    options = DownloadOptions(
        csv_path=Path(csv_path),
        download_dir=args.download_dir,
        playlist_name=playlist_name,
        audio_format=args.audio_format,
        convert_audio=convert_audio,
        limit=args.limit,
        dry_run=args.dry_run,
        cookies_from_browser=args.cookies_from_browser.strip(),
        cookies_file=args.cookies.strip(),
        verbose=args.verbose,
    )
    if args.reconcile:
        reconcile_rows(row_dicts, options)
    with execution_progress(playlist_name, args):
        download_tracks(rows=row_dicts, options=options)


def download_from_csv(csv_path: Path, args: argparse.Namespace) -> None:
    """Load a local snapshot and update download status in that same file."""
    with csv_path.open("r", encoding="utf-8-sig", newline="") as csv_file:
        reader = csv.DictReader(csv_file)
        required = {"track_name", "artists"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"CSV is missing required columns: {', '.join(sorted(missing))}")
        rows = list(reader)
        if any(None in row or any(value is None for value in row.values()) for row in rows):
            raise ValueError("CSV contains rows with an incorrect number of columns.")
    if not rows:
        print_info("CSV contains no tracks to download.")
        emit("download_started", pending=0, already_downloaded=0)
        emit("download_finished", processed=0, downloaded=0, failed=0)
        return
    print_section("Download Stage")
    print_debug(f"Using CSV: {csv_path} ({len(rows)} track(s)).")
    run_download_stage(rows, str(csv_path), csv_path.stem, args)


def main() -> None:
    load_dotenv()
    args = parse_args()
    if args.all:
        # A PATH launch may start outside the portable application's directory.
        home = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[1]
        if not Path("output").is_dir() and (home / "output").is_dir():
            os.chdir(home)
            load_dotenv()
            args = parse_args()
    set_verbose(args.verbose)
    if args.worker:
        with event_handler(write_event):
            try:
                execute(args)
            except Exception as exc:
                print_error(str(exc))
                raise SystemExit(1) from None
        return
    print_banner()
    try:
        execute(args)
    except KeyboardInterrupt:
        print_info("Interrupted. Completed downloads remain saved in the CSVs.")
        raise SystemExit(130) from None
    except Exception as exc:
        print_error(str(exc))
        raise SystemExit(1) from None


def execute(args: argparse.Namespace) -> None:
    if args.all:
        run_all(args)
        return
    if not (args.csv or args.youtube_url or args.playlist_url or args.playlist or os.getenv("SPOTIFY_PLAYLIST_URL", "").strip()):
        args.playlist = input("\nSpotify playlist URL or ID: ").strip()
        if not args.playlist:
            raise ValueError("No playlist URL or ID provided.")
    with ExitStack() as locks:
        if not args.dry_run:
            playlist_input = args.playlist_url or args.playlist or os.getenv("SPOTIFY_PLAYLIST_URL", "")
            registered = find_registered_playlist_csv(extract_playlist_id(playlist_input)) if not (args.csv or args.youtube_url) else None
            identity = extract_playlist_id(playlist_input)
            if args.csv:
                with args.csv.open(encoding="utf-8-sig", newline="") as stream:
                    metadata = next(csv.DictReader(stream), {})
                identity = metadata.get("playlist_id") or extract_playlist_id(metadata.get("playlist_url") or "")
            if not args.youtube_url and identity:
                parent = args.csv.resolve().parent if args.csv else Path("output").resolve()
                locks.enter_context(file_lock(parent / f".playlist-{sanitize_filename(identity)}.lock"))
            folder = args.csv.stem if args.csv else ("youtube-direct" if args.youtube_url else (registered.stem if registered else f"spotify-{extract_playlist_id(playlist_input)}"))
            locks.enter_context(file_lock(Path(args.download_dir).resolve() / sanitize_filename(folder) / ".traxx.lock"))
            resource = args.csv.resolve() if args.csv else (registered.resolve() if registered else Path("output").resolve() / f"{sanitize_filename(folder)}.csv")
            if not args.youtube_url:
                locks.enter_context(file_lock(Path(str(resource) + ".lock")))
        run(args)


def register_playlist(rows: list[dict[str, object]], playlist_id: str, name: str) -> None:
    for row in rows:
        row["playlist_id"] = playlist_id
        row["playlist_url"] = f"https://open.spotify.com/playlist/{playlist_id}"
        row["playlist_name"] = name


def sync_playlist(tracks, name: str, playlist_id: str, args: argparse.Namespace, csv_path: Path | None = None):
    # Allocate readable names under one short lock to avoid concurrent homonyms
    # selecting the same unused filename. Download workers remain independent.
    with ExitStack() as locks:
        if not args.dry_run:
            locks.enter_context(file_lock(Path("output/.catalog.lock")))
        result = merge_tracks_with_existing_csv(tracks, name, playlist_id, csv_path=csv_path)
        register_playlist(result.rows, playlist_id, name)
        if not args.dry_run:
            write_csv(result.rows, result.output_path)
        return result


def run_all(args: argparse.Namespace) -> None:
    jobs = discover_playlists(Path("output"))
    if not jobs:
        print_info("No registered playlists in output/. Sync a playlist once with --playlist-url to register it.")
        return
    with ExitStack() as batch_locks:
        if not args.dry_run:
            batch_locks.enter_context(file_lock(Path("output/.all.lock")))
        credentials = load_spotify_credentials()
        session = get_user_access_token(credentials.client_id, credentials.client_secret, credentials.redirect_uri, credentials.scope)
        with ProgressDisplay([(str(job.csv_path), job.name) for job in jobs], no_progress=args.no_progress,
                             verbose=args.verbose, dry_run=args.dry_run) as display, WorkerPool(args.jobs) as pool:
            for job in jobs:
                callback = display.callback(str(job.csv_path))
                with event_handler(callback):
                    try:
                        emit("phase", phase="syncing")
                        with ExitStack() as locks:
                            if not args.dry_run:
                                locks.enter_context(file_lock(job.csv_path.parent / f".playlist-{sanitize_filename(job.playlist_id)}.lock"))
                                locks.enter_context(file_lock(Path(str(job.csv_path) + ".lock")))
                            name = run_diagnostics(job.playlist_id, session.access_token, credentials.scope, session.granted_scope)
                            emit("phase", phase="syncing", name=name)
                            tracks = fetch_all_tracks(job.playlist_id, session.access_token)
                            result = sync_playlist(tracks, name, job.playlist_id, args, csv_path=job.csv_path)
                            pending = sum(bool(row.get("track_name")) and not parse_downloaded_value(row.get("downloaded")) for row in result.rows)
                            skipped = sum(parse_downloaded_value(row.get("downloaded")) for row in result.rows)
                            emit("synced", pending=pending, already_downloaded=skipped, new=result.added_count)
                            print_success(f"{name}: new={result.added_count}, pending={pending}, total={len(result.rows)}")
                        if args.no_download:
                            emit("finished", phase="synced")
                        elif args.dry_run:
                            run_download_stage(result.rows, result.output_path, job.csv_path.stem, args)
                        elif pending == 0 and not args.reconcile:
                            emit("finished", phase="up_to_date")
                        else:
                            pool.submit(job, args, callback)
                    except Exception as exc:
                        print_error(str(exc))
                        emit("finished", phase="failed")
            pool.wait()


def run(args: argparse.Namespace) -> None:
    if args.youtube_url:
        ensure_ytdlp_installed()
        preflight_ytdlp_runtime_check()
        convert_audio = has_ffmpeg()
        if not convert_audio:
            print_warning("ffmpeg/ffprobe not found. Downloading the original audio format.")
        with execution_progress("YouTube direct", args):
            download_direct(args.youtube_url, args, convert_audio)
        return
    if args.csv is not None:
        download_from_csv(args.csv, args)
        return
    credentials = load_spotify_credentials()

    playlist_input = (args.playlist_url or args.playlist or os.getenv("SPOTIFY_PLAYLIST_URL", "")).strip()
    if not playlist_input:
        playlist_input = input("\nSpotify playlist URL or ID: ").strip()
    if not playlist_input:
        print_error("No playlist URL or ID provided.")
        sys.exit(1)

    playlist_id = extract_playlist_id(playlist_input)
    session = get_user_access_token(
        credentials.client_id,
        credentials.client_secret,
        credentials.redirect_uri,
        credentials.scope,
    )
    playlist_name = run_diagnostics(
        playlist_id,
        session.access_token,
        credentials.scope,
        session.granted_scope,
    )
    tracks = fetch_all_tracks(playlist_id, session.access_token)

    merge_result = sync_playlist(tracks, playlist_name, playlist_id, args)
    print_section("Playlist Sync")
    print_success(
        f"Playlist '{playlist_name}' updated: {merge_result.added_count} new track(s), "
        f"{merge_result.existing_count} existing track(s)."
    )

    if args.no_download:
        print_info("Download stage skipped (--no-download).")
        return

    print_section("Download Stage")
    print_debug("Starting download workflow.")
    run_download_stage(merge_result.rows, merge_result.output_path, Path(merge_result.output_path).stem, args)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print_error(str(exc))
        sys.exit(1)
