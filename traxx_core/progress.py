"""One terminal dashboard, with an ordinary text fallback for redirected output."""

from __future__ import annotations

import re
import sys
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import RLock
from time import monotonic

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.progress_bar import ProgressBar
from rich.spinner import Spinner
from rich.table import Table
from rich.text import Text


def safe_text(value: object) -> str:
    return re.sub(r"[\x00-\x1f\x7f-\x9f]", " ", str(value))


@dataclass
class PlaylistProgress:
    name: str
    phase: str = "waiting"
    pending: int | None = None
    processed: int = 0
    downloaded: int = 0
    failed: int = 0
    skipped: int = 0
    current: str = ""
    finished: bool = False
    new: int = 0
    previews: int = 0


PHASES = {
    "waiting": "En attente", "syncing": "Synchronisation", "queued": "En file",
    "matching": "Recherche", "downloading": "Audio / conversion", "tagging": "Metadonnees",
    "done": "Termine", "up_to_date": "A jour", "limited": "Limite atteinte",
    "failed": "Erreur", "done_with_errors": "Termine avec erreurs", "synced": "Synchronise",
    "preview": "Simulation", "cancelled": "Interrompu",
}


class ProgressDisplay:
    def __init__(self, playlists, *, no_progress=False, verbose=False, dry_run=False, console=None):
        # Pin the stream: frozen yt-dlp temporarily redirects global sys.stdout.
        self.console = console or Console(file=sys.stdout, highlight=False)
        self.animated = self.console.is_terminal and not self.console.is_dumb_terminal and not no_progress and not dry_run
        self.verbose = verbose
        self.dry_run = dry_run
        self.states = {str(key): PlaylistProgress(name) for key, name in playlists}
        self.spinners = {key: Spinner("dots", style="cyan") for key in self.states}
        self.recent: deque[str] = deque(maxlen=3)
        self.lock = RLock()
        self.started = monotonic()
        self.live = None
        self.log_path: Path | None = None
        self.log_stream = None

    def __enter__(self):
        if self.animated:
            self.live = Live(console=self.console, get_renderable=self.render, refresh_per_second=8,
                             redirect_stdout=False, redirect_stderr=False)
            self.live.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        with self.lock:
            if exc_type is not None:
                for state in self.states.values():
                    if not state.finished:
                        state.phase = "cancelled" if issubclass(exc_type, KeyboardInterrupt) else "failed"
                        state.finished = True
            if self.log_stream:
                self.log_stream.close()
        if self.live:
            self.live.stop()
        elif len(self.states) > 1:
            self.console.print(Text(self.summary()))
        if self.log_path:
            self.console.print(Text(f"Details: {self.log_path}"))

    def callback(self, key):
        return lambda event: self.handle(str(key), event)

    def _log(self, key, event):
        level = event.get("level", "info")
        message = str(event.get("message", ""))
        state = self.states[key]
        if level in {"error", "warning"}:
            self.recent.append(f"{state.name}: {safe_text(message)}")
        if not self.animated:
            label = "OK" if level == "success" else level.upper()
            prefix = f"[{state.name}] " if len(self.states) > 1 else ""
            self.console.print(Text(f"{prefix}[{label}] {message}"))
        if not self.dry_run and (level in {"error", "warning"} or self.verbose):
            if self.log_stream is None:
                folder = Path(".traxx/logs")
                folder.mkdir(parents=True, exist_ok=True)
                self.log_path = folder / f"run-{datetime.now():%Y%m%d-%H%M%S-%f}.log"
                self.log_stream = self.log_path.open("w", encoding="utf-8")
            self.log_stream.write(f"[{state.name}] [{level.upper()}] {message}\n")
            self.log_stream.flush()

    def handle(self, key: str, event: dict):
        with self.lock:
            state = self.states[key]
            kind = event.get("type")
            if kind == "log":
                self._log(key, event)
                return
            if kind == "phase":
                state.phase = event.get("phase", state.phase)
                state.current = event.get("track", state.current)
                state.name = event.get("name", state.name)
            elif kind in {"synced", "download_started"}:
                state.pending = int(event.get("pending", 0))
                state.skipped = int(event.get("already_downloaded", 0))
                state.new = int(event.get("new", state.new))
                state.phase = "queued" if kind == "synced" else "matching"
            elif kind == "track_started":
                state.current = event.get("track", "")
                state.phase = "matching"
            elif kind == "track_finished":
                state.processed = int(event.get("processed", state.processed))
                state.downloaded = int(event.get("downloaded", state.downloaded))
                state.failed = int(event.get("failed", state.failed))
                state.previews = int(event.get("previews", state.previews))
            elif kind == "download_finished":
                for field in ("processed", "downloaded", "failed", "previews"):
                    setattr(state, field, int(event.get(field, getattr(state, field))))
                state.current = ""
                state.finished = True
                state.phase = ("preview" if event.get("dry_run") else "limited" if event.get("limited")
                               else "done_with_errors" if state.failed else "up_to_date" if state.pending == 0 else "done")
            elif kind == "finished":
                state.phase = event.get("phase", "synced")
                state.finished = True
                state.current = ""
            elif kind == "worker_finished":
                if event.get("cancelled"):
                    state.phase, state.finished = "cancelled", True
                elif event.get("returncode", 1):
                    state.phase, state.finished = "failed", True
                elif not state.finished:
                    # A zero exit without a completion event is not success.
                    state.phase, state.finished = "failed", True
                    self._log(key, dict(level="error", message="Worker exited without a completion event."))

    def summary(self):
        states = list(self.states.values())
        finished = sum(state.finished for state in states)
        remaining = sum(max(0, (state.pending or 0) - state.downloaded) for state in states)
        unknown = " + ?" if any(state.pending is None for state in states) else ""
        playlist_errors = sum(state.phase in {"failed", "done_with_errors"} for state in states)
        return (f"Playlists {finished}/{len(states)} | Nouveaux {sum(s.new for s in states)} | "
                f"Telecharges {sum(s.downloaded for s in states)} | Echecs {sum(s.failed for s in states)} | "
                f"Restants {remaining}{unknown} | Playlists en erreur {playlist_errors} | Duree {monotonic() - self.started:.0f}s")

    def render(self):
        with self.lock:
            table = Table(box=box.SIMPLE_HEAD, expand=True, padding=(0, 1))
            narrow = self.console.width < 100
            table.add_column("Playlist", max_width=16 if narrow else 24, overflow="ellipsis", no_wrap=True)
            table.add_column("Etat", max_width=16 if narrow else 22, no_wrap=True)
            table.add_column("Progression", min_width=10, max_width=20 if narrow else 26)
            table.add_column("OK", justify="right")
            table.add_column("Echecs", justify="right")
            table.add_column("Restants", justify="right")
            wide = self.console.width >= 110
            if wide:
                table.add_column("Titre en cours", ratio=2, overflow="ellipsis", no_wrap=True)
            for key, state in self.states.items():
                active = not state.finished and state.phase not in {"waiting", "queued"}
                phase_name = PHASES.get(state.phase, state.phase)
                if narrow:
                    phase_name = {"syncing": "Sync Spotify", "downloading": "Audio / conv.", "tagging": "Tags"}.get(state.phase, phase_name)
                if active:
                    status = Table.grid(padding=(0, 1))
                    status.add_row(self.spinners[key], Text(phase_name, no_wrap=True, overflow="ellipsis"))
                else:
                    status = Text(phase_name, no_wrap=True, overflow="ellipsis", style="red" if state.failed or state.phase == "failed" else "green" if state.finished else "dim")
                # The bar measures attempted tracks, not successful downloads.
                bar = ProgressBar(total=state.pending, completed=state.processed, width=12 if narrow else 18,
                                  pulse=state.pending is None and active)
                progress = Table.grid(padding=(0, 1))
                progress.add_row(bar, Text(f"{state.processed}/{state.pending if state.pending is not None else '?'}"))
                remaining = "?" if state.pending is None else str(max(0, state.pending - state.downloaded))
                cells = [Text(safe_text(state.name)), status, progress, str(state.downloaded), str(state.failed), remaining]
                if wide:
                    cells.append(Text(safe_text(state.current)))
                table.add_row(*cells)
            recent = [Text(message, style="yellow", overflow="ellipsis", no_wrap=True) for message in self.recent]
            current = [] if wide else [Text(f"{safe_text(state.name)}: {safe_text(state.current)}", style="dim", overflow="ellipsis", no_wrap=True)
                                      for state in self.states.values() if state.current and not state.finished][:3]
            return Group(Text("Traxx | progression des playlists", style="bold cyan"), table,
                         Text(self.summary(), style="bold"), *current, *recent)
