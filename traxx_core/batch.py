"""Discover registered playlists and launch independent Windows consoles."""

from __future__ import annotations

import csv
import os
import re
import subprocess
import sys
from argparse import Namespace
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from .cli import print_info, print_warning, print_debug


@dataclass(frozen=True)
class PlaylistJob:
    csv_path: Path
    playlist_id: str
    name: str

    @property
    def url(self) -> str:
        return f"https://open.spotify.com/playlist/{self.playlist_id}"


def discover_playlists(output: Path) -> list[PlaylistJob]:
    jobs = []
    seen = set()
    for path in sorted(output.glob("*.csv")):
        try:
            with path.open(encoding="utf-8-sig", newline="") as stream:
                reader = csv.DictReader(stream)
                if "playlist_url" not in (reader.fieldnames or []):
                    print_debug(f"Skipping unregistered CSV: {path.name} (no playlist_url).")
                    continue
                rows = list(reader)
            urls = {(row.get("playlist_url") or "").strip() for row in rows} - {""}
            identifiers = set()
            for url in urls:
                parsed = urlparse(url)
                match = re.fullmatch(r"/playlist/([A-Za-z0-9]{22})/?", parsed.path)
                if parsed.scheme != "https" or parsed.netloc != "open.spotify.com" or not match:
                    raise ValueError("invalid Spotify playlist_url")
                identifiers.add(match[1])
            if len(identifiers) != 1:
                raise ValueError("expected one playlist URL per CSV")
            playlist_id = identifiers.pop()
            if playlist_id in seen:
                raise ValueError("duplicate playlist registration")
            seen.add(playlist_id)
            name = next(((row.get("playlist_name") or "").strip() for row in rows if row.get("playlist_name")), path.stem)
            jobs.append(PlaylistJob(path.resolve(), playlist_id, name))
        except (OSError, UnicodeError, csv.Error, ValueError) as exc:
            print_warning(f"Skipping {path.name}: {exc}")
    return jobs


def worker_command(job: PlaylistJob, args: Namespace) -> list[str]:
    entry = [sys.executable] if getattr(sys, "frozen", False) else [sys.executable, "-m", "traxx_core.app"]
    command = entry + ["--csv", str(job.csv_path), "--worker", "--download-dir", str(Path(args.download_dir).resolve()), "--audio-format", args.audio_format]
    if args.limit is not None:
        command.extend(["--limit", str(args.limit)])
    for flag, value in (("--cookies-from-browser", args.cookies_from_browser), ("--cookies", args.cookies)):
        if value:
            command.extend([flag, value])
    if args.reconcile:
        command.append("--reconcile")
    if args.verbose:
        command.append("--verbose")
    return command


def launch_worker(job: PlaylistJob, args: Namespace) -> None:
    command = worker_command(job, args)
    if args.dry_run:
        print_info(f"Would open console for {job.name}: {subprocess.list2cmdline(command)}")
        return
    if os.name != "nt":
        raise RuntimeError("Separate playlist consoles currently require Windows. Use --no-download or a single playlist on this platform.")
    subprocess.Popen(command, cwd=Path.cwd(), creationflags=subprocess.CREATE_NEW_CONSOLE)


def set_worker_title(csv_path: Path) -> None:
    if os.name == "nt":
        import ctypes
        name = csv_path.stem
        try:
            with csv_path.open(encoding="utf-8-sig", newline="") as stream:
                row = next(csv.DictReader(stream), {})
                name = row.get("playlist_name") or name
        except (OSError, UnicodeError, csv.Error):
            pass
        ctypes.windll.kernel32.SetConsoleTitleW(f"Traxx - {name}")
