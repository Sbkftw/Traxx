# Traxx

![Traxx banner](traxx-hero.svg)

Spotify playlist sync to CSV and selective YouTube audio download from a single CLI.

## Features

- Incremental playlist sync with one CSV per Spotify playlist.
- Persistent download state through the `downloaded` column.
- Strict YouTube candidate matching to reduce wrong downloads.
- Packaged Windows build support alongside source-based development.

## Install

### Package manager

```bash
python -m pip install .
traxx --help
```

### Release binary

```powershell
.\traxx.exe --help
```

Place `.env` next to `traxx.exe` for the packaged app.

### Build from source

```powershell
.\packaging\windows\build_windows.ps1
```

See [docs/BUILD_FROM_SOURCE.md](docs/BUILD_FROM_SOURCE.md) for source setup, packaging, and local build details.

## Configure

Create `.env` from [`.env.example`](.env.example):

```env
SPOTIFY_CLIENT_ID=your_client_id
SPOTIFY_CLIENT_SECRET=your_client_secret
SPOTIFY_REDIRECT_URI=http://127.0.0.1:8888/callback
SPOTIFY_PLAYLIST_URL=https://open.spotify.com/playlist/...
```

## Run

```bash
traxx
traxx --playlist-url "https://open.spotify.com/playlist/..."
traxx --dry-run --limit 3
```

### Daily DJ workflow: all your playlists

Traxx now keeps the entire run in **one terminal**. A live dashboard shows a row
per playlist: sync/search/download status, a loader, a progress bar counting
attempted pending tracks, successful downloads, failures, remaining tracks and
the current title. Failed attempts advance the bar but stay pending; a session
limit leaves the bar partially filled instead of claiming all tracks succeeded.
Already-downloaded tracks remain silent.

Failures and warnings appear below the dashboard, with full details saved under
`.traxx/logs/`. `--verbose` (or `-v`) also records match scores and diagnostics.
Redirected output and `--no-progress` use ordinary text logs without ANSI
animation. Dry runs use plain previews and do not write logs or CSVs.

```powershell
traxx --all --verbose
traxx --csv "output/Deep House.csv" --verbose
traxx --jobs 2                 # At most two playlist downloads at once
traxx --no-progress            # Plain text logs
```

Run `traxx` without arguments (or `traxx --all`). Traxx scans the CSVs directly
inside `output/` for a `playlist_url` column containing a Spotify playlist URL.
It authenticates once and synchronizes each registered CSV. Downloads run in
isolated background processes (three at a time by default), with their events
collected in the main terminal. No extra windows or Enter prompts are opened.
One playlist's failure does not stop the rest. The final dashboard stays visible
when the command finishes. Ctrl+C stops the workers and their child processes;
completed downloads remain saved in the CSVs for the next run.

Files stay under `downloads/<CSV stem>/`. Copy them into your DJ collection,
then empty the download folders whenever you want: `downloaded=yes` remains the
history and prevents repeat downloads. Pending failures are retried as usual.

```powershell
traxx                         # All registered playlists in one dashboard
traxx --all --limit 20         # Up to 20 successful downloads per playlist
traxx --all --no-download      # Synchronize CSVs only
traxx --all --dry-run          # Preview after querying Spotify; no writes/downloads
```

Single-playlist runs using `--playlist-url` automatically save `playlist_url`
and `playlist_name` in the CSV for later batch runs. CSVs without a playlist URL
are skipped, as are subfolders such as `output/backups/`. `spotify_url` links to
individual tracks are not playlist registrations. Explicit `--csv` remains an
offline download mode and does not synchronize Spotify.

Batch downloads run independently with locks per CSV/download folder. A playlist
already being processed is reported as busy. Do not use `--reconcile` in the
daily workflow after moving audio to your DJ collection.

Paths normally use the current directory. For a no-argument/`--all` launch from
elsewhere, Traxx falls back to the application's directory if it contains
`output/`. Supplying an explicit playlist URL, `--csv`, or `--youtube-url` still
selects only that input, using the same single-terminal progression display.
With no input, options such as `--jobs`, `--limit`, and `--verbose` apply to all
registered playlists.

### Download in batches

```powershell
.\.venv\Scripts\python.exe traxx.py --limit 300
```

Stops after 300 successful downloads, or when no pending tracks remain.
The CSV is saved after each download. Run the same command later to download
the next 300 pending tracks; rows marked `downloaded=yes` are skipped.
Failed matches or downloads remain `downloaded=no` and do not count toward the
limit. They are retried on the next run. Keep the CSV to preserve progress.
`--limit` must be positive; omit it to process all pending tracks.
With `--dry-run`, it limits previews instead of successful downloads.

These changes apply to the Python source; rebuild `traxx.exe` to use them in
the packaged application.

### Direct YouTube audio

For YouTube extraction, the project installs `yt-dlp[default]`, including its
matching EJS solver scripts. Keep Node >=22 or Deno >=2.3 available. Traxx uses
yt-dlp's default client selection and keeps JavaScript solving enabled, including
on retries. If a cookie session returns no playable streams, it retries once
without cookies. It does not force the Android client.

If YouTube reports "Only images are available" or "Requested format is not
available", update the source environment and rebuild the packaged executable:

```powershell
.\.venv\Scripts\python.exe -m pip install -U "yt-dlp[default]"
.\packaging\windows\build_windows.ps1
```

Updating pip dependencies alone does not update an existing `traxx.exe`.
See the [official EJS setup guide](https://github.com/yt-dlp/yt-dlp/wiki/EJS).

```powershell
traxx --youtube-url "https://www.youtube.com/watch?v=VIDEO_ID"
traxx --youtube-url "https://youtu.be/VIDEO_ID" --dry-run
```

This mode needs no Spotify credentials or CSV. It downloads one video's audio
into `downloads/youtube-direct/` (or `<--download-dir>/youtube-direct/`). Video
IDs in filenames separate videos with the same title. Playlist-only URLs are
rejected; a video's playlist context is ignored. With FFmpeg/FFprobe installed,
`--audio-format` selects conversion; otherwise the original audio format is kept.

### Reliable progress and playlist identity

Spotify snapshots use readable names such as `output/Deep House.csv`, with audio
in `downloads/Deep House/`. Playlist identity is stored inside the CSV through
the metadata columns `playlist_url`, `playlist_id` and `playlist_name` (repeated
on each track row to keep standard CSV compatibility). Synchronization finds
the CSV by this metadata, so renaming the file or playlist preserves history.
Existing filenames are retained on later syncs. If two playlists have the same
name, the second gets an ID suffix to avoid mixing their states. Previous
`spotify-<playlist_id>.csv` files are still supported during migration.

CSV updates use atomic replacement. Concurrent writers sharing a download folder
or CSV are rejected with an actionable error. Separate playlists can run together.
Locks for output CSVs live in `.traxx/locks/`, keeping `output/` free of lock
files. OS locks are released when the process exits, including after a crash.
Archived CSVs and migration backups live outside output, in `backups/`.

Spotify-sourced audio filenames use `Title - Artists.mp3`, without Spotify IDs
or hashes. Name collisions receive a numeric suffix such as `(2)`; existing
files are not overwritten. Spotify identity remains in the CSV. Successful rows record
`download_path` (an absolute path) and `youtube_url`. The CSV `downloaded` value
is the download history: `yes` rows stay skipped even if files are moved or the
downloads folder is emptied. Local files are checked only when explicitly using
`--reconcile`, which resets missing or empty files to `downloaded=no`:

```powershell
traxx --csv "output/Old Name.csv" --reconcile --limit 3
```

This command also resumes downloads. It never deletes audio. Do not use
`--reconcile` after intentionally emptying the downloads folder if you want to
keep the download history. If reconciling a library moved to another machine,
update absolute `download_path` values accordingly.
Dry runs preserve CSVs and do not create download directories.

Matching accepts artist evidence from titles and metadata regardless of the
channel name. Label uploads with an exact title (ignoring presentation words
such as “official audio”) can also match without artist attribution when the
duration differs by at most three seconds. Live, cover, remix, instrumental,
karaoke, acoustic, sped/slowed and nightcore variants must agree with the
requested version. Unicode titles are retained during matching.

### Download from an existing CSV

```powershell
traxx --csv "output/DnB2.csv" --limit 300
traxx --csv "output/DnB2.csv" --dry-run --limit 3
```

This mode skips Spotify authentication and synchronization. Only rows in the
given CSV are processed, and successful downloads update that same file's
`downloaded` column. Existing `downloaded=yes` rows are skipped. A missing status
column is added automatically. Keep the file to resume in later sessions.
Downloads go into `downloads/<CSV filename without extension>/` (or under
`--download-dir`). CSV files must be comma-separated UTF-8, with `track_name`
and `artists` columns; Traxx exports can be used directly. `duration_ms` is
recommended for matching. Dry runs leave the input file unchanged.
`--csv` cannot be combined with a playlist argument or `--no-download`.

## Project Layout

- `traxx.py`: thin executable entrypoint.
- `traxx_core/`: application logic.
- `traxx_core/downloading/`: internal downloader modules.
- `packaging/`: Windows build scripts, spec file, and icon assets.
- `docs/`: contribution and project-reference docs.

## Contributing

- Contribution guide: [docs/CONTRIBUTING.md](docs/CONTRIBUTING.md)
- Build from source: [docs/BUILD_FROM_SOURCE.md](docs/BUILD_FROM_SOURCE.md)
- Project scope memo: [docs/PROJECT_SCOPE.md](docs/PROJECT_SCOPE.md)
