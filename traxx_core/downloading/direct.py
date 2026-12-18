"""Download a single YouTube video without Spotify or a playlist CSV."""

import re
from argparse import Namespace
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .runtime import detect_cookie_browser_candidates, run_with_auth_fallback, stream_failure_hint
from .workflow import build_download_command
from ..cli import print_debug, summarize_error, print_success
from ..events import emit


def canonical_youtube_url(value: str) -> str:
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or parsed.username or parsed.password:
        raise ValueError("Provide a YouTube video URL (https://www.youtube.com/watch?v=...).")
    host = (parsed.hostname or "").lower()
    parts = parsed.path.strip("/").split("/")
    if host == "youtu.be":
        video_id = parts[0] if len(parts) == 1 else ""
    elif host in {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}:
        if parsed.path == "/watch":
            video_id = parse_qs(parsed.query).get("v", [""])[0]
        elif len(parts) == 2 and parts[0] in {"shorts", "live", "embed"}:
            video_id = parts[1]
        else:
            video_id = ""
    else:
        video_id = ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("The URL must identify a single YouTube video.")
    return f"https://www.youtube.com/watch?v={video_id}"


def download_direct(url: str, args: Namespace, convert_audio: bool) -> None:
    emit("download_started", total=1, pending=1, already_downloaded=0)
    emit("phase", phase="downloading", track="YouTube audio / conversion")
    target = Path(args.download_dir) / "youtube-direct"
    if not args.dry_run:
        target.mkdir(parents=True, exist_ok=True)
    command = build_download_command(
        video_url=canonical_youtube_url(url),
        output_template=str(target).replace("%", "%%") + "/%(title).120B [%(id)s].%(ext)s",
        audio_format=args.audio_format, convert_audio=convert_audio,
        cookies_from_browser=args.cookies_from_browser.strip(), cookies_file=args.cookies.strip(),
    )
    # yt-dlp emits the final post-processed path so success can be verified.
    command.extend(["--print", "after_move:filepath", "--no-simulate"])
    run = run_with_auth_fallback(command, args.dry_run, args.cookies_from_browser.strip(),
                                 args.cookies.strip(), detect_cookie_browser_candidates())
    if run.returncode:
        output = run.stderr.strip() or run.stdout.strip() or "YouTube download failed."
        print_debug(output)
        hint = stream_failure_hint(output)
        summary = summarize_error(output)
        emit("track_finished", processed=1, downloaded=0, failed=1)
        emit("download_finished", processed=1, downloaded=0, failed=1)
        raise RuntimeError(f"{summary}\n{hint}" if hint else summary)
    if not args.dry_run:
        from .workflow import verified_audio_file
        paths = [Path(line.strip()) for line in run.stdout.splitlines() if line.strip()]
        if not any(path.resolve().parent == target.resolve() and verified_audio_file(path) for path in paths):
            raise RuntimeError("No non-empty audio file was produced in the direct-download folder.")
        print_success(f"Download completed: {target}")
    emit("track_finished", processed=1, downloaded=0 if args.dry_run else 1, failed=0, previews=1 if args.dry_run else 0)
    emit("download_finished", processed=1, downloaded=0 if args.dry_run else 1, failed=0,
         dry_run=args.dry_run, previews=1 if args.dry_run else 0)
