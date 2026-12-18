"""Discover playlists and supervise isolated workers without extra consoles."""

from __future__ import annotations

import csv
import os
import re
import subprocess
import sys
import signal
from concurrent.futures import ThreadPoolExecutor, wait
from threading import RLock, Event
from collections import deque
from argparse import Namespace
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from .cli import print_warning, print_debug, summarize_error
from .events import parse_event
from .process_tree import WindowsJob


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
    if args.dry_run:
        command.append("--dry-run")
    return command


class WorkerPool:
    """Threads only read pipes; yt-dlp and stdout redirection stay in processes."""

    def __init__(self, jobs: int):
        self.executor = ThreadPoolExecutor(max_workers=jobs, thread_name_prefix="traxx-worker")
        self.processes = set()
        self.trees = {}
        self.futures = []
        self.lock = RLock()
        self.cancelled = Event()

    def __enter__(self):
        return self

    def submit(self, job: PlaylistJob, args: Namespace, on_event):
        future = self.executor.submit(self._run, job, args, on_event)
        self.futures.append(future)
        return future

    def _run(self, job, args, on_event):
        process = None
        tree = None
        returncode = 1
        tail = deque(maxlen=8)
        try:
            env = os.environ.copy()
            env.update(PYTHONIOENCODING="utf-8", PYTHONUNBUFFERED="1")
            options = dict(cwd=Path.cwd(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           stdin=subprocess.DEVNULL, text=True, encoding="utf-8", errors="replace", env=env)
            if os.name == "nt":
                options["creationflags"] = subprocess.CREATE_NO_WINDOW
            else:
                options["start_new_session"] = True
            with self.lock:
                if self.cancelled.is_set():
                    return 130
                if os.name == "nt":
                    tree = WindowsJob()
                process = subprocess.Popen(worker_command(job, args), **options)
                if tree is not None:
                    tree.assign(process)
                    self.trees[process] = tree
                self.processes.add(process)
            assert process.stdout is not None
            for line in process.stdout:
                event = parse_event(line)
                if event is not None:
                    on_event(event)
                elif line.strip():
                    tail.append(line.rstrip())
                    on_event(dict(type="log", level="debug", message=line.rstrip()))
            returncode = process.wait()
            if returncode and not self.cancelled.is_set():
                detail = f": {summarize_error(chr(10).join(tail))}" if tail else ""
                on_event(dict(type="log", level="error", message=f"Download worker stopped (exit {returncode}){detail}."))
            return returncode
        except Exception as exc:
            on_event(dict(type="log", level="error", message=f"Download worker failed: {exc}"))
            return returncode
        finally:
            if process is not None:
                if process.poll() is None:
                    self._terminate(process)
                if process.stdout:
                    process.stdout.close()
                with self.lock:
                    self.processes.discard(process)
                    self.trees.pop(process, None)
            if tree is not None:
                tree.close()
            on_event(dict(type="worker_finished", returncode=returncode, cancelled=self.cancelled.is_set()))

    def wait(self):
        pending = set(self.futures)
        while pending:
            _, pending = wait(pending, timeout=0.1)
            # A crashed worker may leave a child holding its stdout pipe open.
            with self.lock:
                for process, tree in list(self.trees.items()):
                    if process.poll() is not None:
                        tree.close()
        return [future.result() for future in self.futures]

    def _terminate(self, process):
        if os.name == "nt":
            with self.lock:
                tree = self.trees.get(process)
            if tree is not None:
                tree.close()
            elif process.poll() is None:
                process.kill()
        else:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is not None:
                self.cancelled.set()
                with self.lock:
                    processes = list(self.processes)
                for process in processes:
                    self._terminate(process)
        finally:
            self.executor.shutdown(wait=True, cancel_futures=exc_type is not None)
