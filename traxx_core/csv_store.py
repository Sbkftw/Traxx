"""CSV read/merge/write utilities for playlist snapshots."""

from __future__ import annotations

import csv
import os
import re
from dataclasses import dataclass
from typing import Dict, List, Optional

from pathlib import Path
from .persistence import atomic_write_rows

from .cli import print_info, print_debug
from .constants import DOWNLOAD_STATUS_FIELD, OUTPUT_DIR
from .utils import normalize_downloaded_value, sanitize_filename


@dataclass(frozen=True)
class MergeResult:
    """Result summary for playlist merge operations."""

    rows: List[Dict[str, object]]
    added_count: int
    existing_count: int
    output_path: str


def build_output_path(playlist_name: str) -> str:
    safe_name = sanitize_filename(playlist_name)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    return os.path.join(OUTPUT_DIR, f"{safe_name}.csv")


def find_existing_playlist_csv(playlist_name: str) -> Optional[str]:
    if not os.path.isdir(OUTPUT_DIR):
        return None

    safe_name = sanitize_filename(playlist_name)
    current_path = os.path.join(OUTPUT_DIR, f"{safe_name}.csv")
    if os.path.exists(current_path):
        return current_path

    # Backward compatibility with older naming format: "<playlist>-dd-mm.csv".
    pattern = re.compile(rf"^{re.escape(safe_name)}-\d{{2}}-\d{{2}}\.csv$", re.IGNORECASE)
    candidates = [os.path.join(OUTPUT_DIR, name) for name in os.listdir(OUTPUT_DIR) if pattern.match(name)]
    return max(candidates, key=os.path.getmtime) if candidates else None


def load_existing_rows(csv_path: str) -> List[Dict[str, object]]:
    rows: List[Dict[str, object]] = []
    if not os.path.exists(csv_path):
        return rows

    with open(csv_path, "r", encoding="utf-8-sig", newline="") as csv_file:
        reader = csv.DictReader(csv_file)
        for row in reader:
            cleaned: Dict[str, object] = {}
            for key, value in row.items():
                cleaned[str(key or "").replace("\ufeff", "").strip()] = value if value is not None else ""
            cleaned[DOWNLOAD_STATUS_FIELD] = normalize_downloaded_value(cleaned.get(DOWNLOAD_STATUS_FIELD, ""))
            rows.append(cleaned)
    return rows


def make_pending_download_row(track: Dict[str, object]) -> Dict[str, object]:
    normalized = dict(track)
    normalized[DOWNLOAD_STATUS_FIELD] = "no"
    return normalized


def find_registered_playlist_csv(playlist_id: str) -> Optional[Path]:
    """Identity lives in CSV metadata, independently of its readable filename."""
    matches = []
    for path in Path(OUTPUT_DIR).glob("*.csv"):
        rows = load_existing_rows(str(path))
        ids = {str(row.get("playlist_id") or "").strip() for row in rows} - {""}
        urls = {str(row.get("playlist_url") or "").strip().split("?")[0].rstrip("/") for row in rows} - {""}
        if playlist_id in ids or f"https://open.spotify.com/playlist/{playlist_id}" in urls:
            if ids - {playlist_id} or urls - {f"https://open.spotify.com/playlist/{playlist_id}"}:
                raise ValueError(f"Conflicting playlist metadata: {path}")
            matches.append(path)
    if len(matches) > 1:
        raise ValueError(f"Multiple CSVs registered for playlist {playlist_id}: {matches}")
    return matches[0] if matches else None


def playlist_output_path(playlist_name: str, playlist_id: str) -> Path:
    registered = find_registered_playlist_csv(playlist_id)
    if registered is not None:
        return registered
    # Continue reading the previous ID-based format during migration.
    previous = Path(OUTPUT_DIR) / f"spotify-{sanitize_filename(playlist_id)}.csv"
    if previous.exists():
        return previous
    candidate = Path(OUTPUT_DIR) / f"{sanitize_filename(playlist_name)[:120]}.csv"
    if candidate.exists():
        candidate = candidate.with_name(f"{candidate.stem} [{sanitize_filename(playlist_id)}].csv")
    if candidate.exists():
        raise ValueError(f"CSV name is already in use: {candidate}")
    return candidate


def merge_tracks_with_existing_csv(new_tracks: List[Dict[str, object]], playlist_name: str, playlist_id: str = "", csv_path: Optional[Path] = None) -> MergeResult:
    if playlist_id:
        new_tracks = [dict(track, playlist_id=playlist_id, playlist_url=f"https://open.spotify.com/playlist/{playlist_id}", playlist_name=playlist_name) for track in new_tracks]
    # Stable identity survives renames and separates homonymous playlists.
    if csv_path is not None:
        output_path = str(csv_path)
        existing_csv = output_path if csv_path.exists() else None
    elif playlist_id:
        output_path = str(playlist_output_path(playlist_name, playlist_id))
        existing_csv = output_path if os.path.exists(output_path) else None
        if existing_csv is None and find_existing_playlist_csv(playlist_name):
            print_info("Legacy name-based CSV detected. Use --csv to finish it; the Spotify sync uses a separate ID-based snapshot to avoid mixing playlists.")
    else:
        existing_csv = find_existing_playlist_csv(playlist_name)
        output_path = existing_csv or build_output_path(playlist_name)
    if not existing_csv:
        fresh_rows = [make_pending_download_row(row) for row in new_tracks]
        return MergeResult(rows=fresh_rows, added_count=len(fresh_rows), existing_count=0, output_path=output_path)

    existing_rows = load_existing_rows(existing_csv)
    if playlist_id:
        for row in existing_rows:
            row.update(playlist_id=playlist_id, playlist_url=f"https://open.spotify.com/playlist/{playlist_id}", playlist_name=playlist_name)
    existing_track_ids = {
        str(row.get("track_id", "")).strip()
        for row in existing_rows
        if str(row.get("track_id", "")).strip()
    }
    existing_count = len(existing_rows)
    added_count = 0
    for track in new_tracks:
        track_id = str(track.get("track_id", "")).strip()
        if not track_id or track_id in existing_track_ids:
            continue
        existing_rows.append(make_pending_download_row(track))
        existing_track_ids.add(track_id)
        added_count += 1

    return MergeResult(rows=existing_rows, added_count=added_count, existing_count=existing_count, output_path=output_path)


def write_csv(rows: List[Dict[str, object]], output_path: str) -> None:
    if not rows:
        print_info("No tracks found in this playlist.")
        return

    atomic_write_rows(Path(output_path), rows)
    print_debug(f"CSV written: {output_path} ({len(rows)} track(s))")


def rows_to_string_rows(rows: List[Dict[str, object]]) -> List[Dict[str, str]]:
    normalized: List[Dict[str, str]] = []
    for row in rows:
        normalized.append({str(k): "" if v is None else str(v) for k, v in row.items()})
    return normalized
