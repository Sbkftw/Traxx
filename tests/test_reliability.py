import csv
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from traxx_core import app, csv_store
from traxx_core.persistence import atomic_write_rows, file_lock
from traxx_core.downloading.direct import canonical_youtube_url, download_direct
from traxx_core.downloading.matching import score_candidate
from traxx_core.downloading.workflow import DownloadOptions, download_tracks, track_identity, reconcile_rows


class ReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_interrupted_replace_preserves_original_and_cleans_temp(self):
        target = self.root / 'tracks.csv'
        target.write_bytes(b'original')
        with patch('traxx_core.persistence.os.replace', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                atomic_write_rows(target, [{'track_name': 'New'}])
        self.assertEqual(target.read_bytes(), b'original')
        self.assertEqual(list(self.root.iterdir()), [target])

    def test_writer_keeps_columns_from_all_rows(self):
        target = self.root / 'tracks.csv'
        atomic_write_rows(target, [{'track_name': 'First'}, {'track_name': 'Second', 'download_path': 'audio.mp3'}])
        with target.open(newline='', encoding='utf-8') as stream:
            rows = list(csv.DictReader(stream))
        self.assertEqual(rows[1]['download_path'], 'audio.mp3')

    def test_lock_excludes_another_process_and_releases(self):
        target = self.root / 'tracks.lock'
        script = "from pathlib import Path; from traxx_core.persistence import file_lock; import sys;\ntry:\n with file_lock(Path(sys.argv[1])): pass\nexcept RuntimeError: sys.exit(7)"
        with file_lock(target):
            result = subprocess.run([sys.executable, '-c', script, str(target)], capture_output=True, timeout=15)
            self.assertEqual(result.returncode, 7, result.stderr)
        with file_lock(target):
            pass

    def test_playlist_identity_survives_rename_and_separates_same_names(self):
        with patch.object(csv_store, 'OUTPUT_DIR', str(self.root)), redirect_stdout(io.StringIO()):
            first = csv_store.merge_tracks_with_existing_csv([{'track_id': 'a'}], 'Name', 'id1')
            csv_store.write_csv(first.rows, first.output_path)
            renamed = csv_store.merge_tracks_with_existing_csv([{'track_id': 'a'}, {'track_id': 'b'}], 'Renamed', 'id1')
            other = csv_store.merge_tracks_with_existing_csv([{'track_id': 'c'}], 'Name', 'id2')
        self.assertEqual(first.output_path, renamed.output_path)
        self.assertNotEqual(first.output_path, other.output_path)
        self.assertEqual((renamed.added_count, renamed.existing_count), (1, 1))

    def test_legacy_csv_is_not_silently_assigned_to_a_playlist(self):
        legacy = self.root / 'Name.csv'
        legacy.write_text('track_id,downloaded\na,yes\n')
        with patch.object(csv_store, 'OUTPUT_DIR', str(self.root)), redirect_stdout(io.StringIO()):
            result = csv_store.merge_tracks_with_existing_csv([{'track_id': 'b'}], 'Name', 'id')
        self.assertNotEqual(result.output_path, str(legacy))
        self.assertEqual(legacy.read_text(), 'track_id,downloaded\na,yes\n')

    def test_same_title_different_recordings_have_different_identity(self):
        self.assertNotEqual(track_identity({'track_id': 'one'}), track_identity({'track_id': 'two'}))
        self.assertNotEqual(track_identity({'track_name': 'Song', 'album': 'one'}), track_identity({'track_name': 'Song', 'album': 'two'}))

    def test_audio_names_are_readable_and_collisions_are_numbered(self):
        from traxx_core.downloading.workflow import audio_output_templates
        rows = [{'track_name': 'Last Dance', 'artists': 'MRD', 'track_id': identity} for identity in ('first-id', 'second-id')]
        templates = audio_output_templates(rows, self.root)
        self.assertEqual([Path(path).name for path in templates], ['Last Dance - MRD.%(ext)s', 'Last Dance - MRD (2).%(ext)s'])
        (self.root / 'Last Dance - MRD.mp3').write_bytes(b'existing')
        templates = audio_output_templates(rows, self.root)
        self.assertEqual([Path(path).name for path in templates], ['Last Dance - MRD (2).%(ext)s', 'Last Dance - MRD (3).%(ext)s'])

    def test_historical_rows_reserve_names_after_download_folder_is_emptied(self):
        from traxx_core.downloading.workflow import audio_output_templates
        rows = [{'track_name': 'Song', 'artists': 'Artist', 'downloaded': status} for status in ('yes', 'no')]
        templates = audio_output_templates(rows, self.root)
        self.assertEqual(Path(templates[1]).name, 'Song - Artist (2).%(ext)s')

    def test_readable_names_and_metadata_survive_manual_csv_rename(self):
        with patch.object(csv_store, 'OUTPUT_DIR', str(self.root)), redirect_stdout(io.StringIO()):
            initial = csv_store.merge_tracks_with_existing_csv([{'track_id': 'a', 'track_name': 'Song'}], 'Deep House', 'id1')
            self.assertEqual(Path(initial.output_path).name, 'Deep House.csv')
            initial.rows[0]['downloaded'] = 'yes'
            csv_store.write_csv(initial.rows, initial.output_path)
            custom = self.root / 'My readable name.csv'
            Path(initial.output_path).rename(custom)
            updated = csv_store.merge_tracks_with_existing_csv([{'track_id': 'b', 'track_name': 'New'}], 'Renamed on Spotify', 'id1')
        self.assertEqual(Path(updated.output_path), custom)
        self.assertEqual([r['downloaded'] for r in updated.rows], ['yes', 'no'])
        self.assertTrue(all(r['playlist_id'] == 'id1' and r['playlist_url'] == 'https://open.spotify.com/playlist/id1' for r in updated.rows))

    def test_output_locks_do_not_clutter_output(self):
        output = self.root / 'output'
        output.mkdir()
        with file_lock(output / 'Deep House.csv.lock'):
            self.assertEqual(list(output.iterdir()), [])
            self.assertEqual(len(list((self.root / '.traxx/locks').glob('*.lock'))), 1)

    def test_conflicting_metadata_does_not_merge_playlists(self):
        atomic_write_rows(self.root / 'Conflict.csv', [{'playlist_id': 'id1', 'playlist_url': 'https://open.spotify.com/playlist/id2'}])
        with patch.object(csv_store, 'OUTPUT_DIR', str(self.root)), self.assertRaises(ValueError):
            csv_store.find_registered_playlist_csv('id1')

    def test_success_without_audio_does_not_mark_downloaded(self):
        row = {'track_name': 'Song', 'artists': 'Artist', 'downloaded': 'no'}
        options = DownloadOptions(self.root / 'tracks.csv', str(self.root), 'Playlist', 'mp3', False, None, False, '', '')
        with patch('traxx_core.downloading.workflow.pick_best_candidate', return_value=({'id': 'video'}, 'match')), patch('traxx_core.downloading.workflow.run_with_auth_fallback', return_value=subprocess.CompletedProcess([], 0, '', '')), redirect_stdout(io.StringIO()):
            download_tracks([row], options)
        self.assertEqual(row['downloaded'], 'no')

    def test_download_history_is_preserved_without_local_files(self):
        rows = [
            {'track_name': 'Legacy', 'artists': 'Artist', 'downloaded': 'yes'},
            {'track_name': 'Moved', 'artists': 'Artist', 'downloaded': 'yes', 'download_path': str(self.root / 'missing.mp3')},
        ]
        options = DownloadOptions(self.root / 'tracks.csv', str(self.root), 'Playlist', 'mp3', False, None, False, '', '')
        with patch('traxx_core.downloading.workflow.pick_best_candidate') as matcher, patch('traxx_core.downloading.workflow.run_with_auth_fallback') as downloader, redirect_stdout(io.StringIO()):
            download_tracks(rows, options)
        matcher.assert_not_called()
        downloader.assert_not_called()
        with options.csv_path.open(encoding='utf-8', newline='') as stream:
            self.assertEqual([r['downloaded'] for r in csv.DictReader(stream)], ['yes', 'yes'])

    def test_only_explicit_reconciliation_resets_missing_files(self):
        existing = self.root / 'present.mp3'
        existing.write_bytes(b'audio')
        rows = [
            {'track_name': 'Missing', 'artists': 'Artist', 'downloaded': 'yes'},
            {'track_name': 'Moved', 'artists': 'Artist', 'downloaded': 'yes', 'download_path': str(self.root / 'missing.mp3')},
            {'track_name': 'Present', 'artists': 'Artist', 'downloaded': 'yes', 'download_path': str(existing)},
        ]
        options = DownloadOptions(self.root / 'tracks.csv', str(self.root), 'Playlist', 'mp3', False, None, False, '', '')
        reconcile_rows(rows, options)
        self.assertEqual([r['downloaded'] for r in rows], ['no', 'no', 'yes'])


class MatchingTests(unittest.TestCase):
    def match(self, name, title, **metadata):
        row = {'track_name': name, 'artists': 'Artist', 'duration_ms': '200000'}
        entry = {'title': title, 'uploader': 'Independent Label', 'duration': 200, **metadata}
        return score_candidate(row, entry)[1]

    def test_label_channel_with_artist_in_title(self):
        self.assertTrue(self.match('Song', 'Artist - Song (Official Audio)'))

    def test_label_channel_with_exact_title_and_close_duration(self):
        self.assertTrue(self.match('Song', 'Song'))
        self.assertFalse(self.match('Song', 'Song', duration=215))

    def test_label_structured_track_metadata(self):
        self.assertTrue(self.match('Song', 'New release on Label', track='Song'))

    def test_wrong_versions_are_rejected(self):
        for version in ('live', 'cover', 'remix', 'instrumental', 'karaoke', 'slowed'):
            with self.subTest(version=version):
                self.assertFalse(self.match('Song', f'Artist Song {version}'))
        self.assertFalse(self.match('Song Remix', 'Artist Song'))
        self.assertTrue(self.match('Song Remix', 'Artist Song Remix'))
        self.assertFalse(self.match('Song Alice Remix', 'Artist Song Bob Remix'))
        self.assertFalse(self.match('Song Extended Mix', 'Artist Song Radio Edit'))

    def test_unicode_and_empty_titles(self):
        self.assertTrue(self.match('\u6771\u4eac', 'Artist \u6771\u4eac'))
        self.assertFalse(self.match('\u6771\u4eac', 'Artist Unrelated'))
        self.assertFalse(self.match('!!!', 'Artist Unrelated'))

    def test_wrong_artist_and_duration_are_rejected(self):
        self.assertFalse(self.match('Song', 'Other ArtistName Song', uploader='Label'))
        self.assertFalse(self.match('Song', 'Artist Song', duration=500))


class DirectTests(unittest.TestCase):
    def test_dry_run_creates_no_folder(self):
        with tempfile.TemporaryDirectory() as root:
            args = SimpleNamespace(download_dir=root, dry_run=True, audio_format='mp3', cookies='', cookies_from_browser='')
            with redirect_stdout(io.StringIO()):
                download_direct('https://youtu.be/abcdefghijk', args, False)
            self.assertEqual(list(Path(root).iterdir()), [])

    def test_supported_urls(self):
        for url in ('https://youtu.be/abcdefghijk?t=30', 'https://www.youtube.com/watch?v=abcdefghijk&list=whatever', 'https://music.youtube.com/watch?v=abcdefghijk', 'https://youtube.com/shorts/abcdefghijk'):
            self.assertEqual(canonical_youtube_url(url), 'https://www.youtube.com/watch?v=abcdefghijk')

    def test_invalid_urls(self):
        for url in ('https://evil.com/watch?v=abcdefghijk', 'https://youtube.com/playlist?list=x', 'file:///video', 'https://youtube.com/watch?v=bad'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                canonical_youtube_url(url)

    def test_cli_direct_skips_spotify(self):
        with patch.object(sys, 'argv', ['traxx', '--youtube-url', 'https://youtu.be/abcdefghijk', '--dry-run']), patch.object(app, 'load_dotenv'), patch.object(app, 'ensure_ytdlp_installed'), patch.object(app, 'preflight_ytdlp_runtime_check'), patch.object(app, 'has_ffmpeg', return_value=True), patch.object(app, 'download_direct') as direct, patch.object(app, 'load_spotify_credentials') as spotify, redirect_stdout(io.StringIO()):
            app.main()
        direct.assert_called_once()
        spotify.assert_not_called()

    def test_direct_conflicts(self):
        for extra in (['--csv', 'anything.csv'], ['playlist'], ['--no-download'], ['--reconcile']):
            with patch.object(sys, 'argv', ['traxx', '--youtube-url', 'https://youtu.be/abcdefghijk', *extra]), patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
                app.parse_args()

    def test_direct_verifies_file_and_dedicated_folder(self):
        with tempfile.TemporaryDirectory() as root:
            args = SimpleNamespace(download_dir=root, dry_run=False, audio_format='mp3', cookies='', cookies_from_browser='')
            target = Path(root) / 'youtube-direct' / 'Title [abcdefghijk].mp3'
            def execute(command, *unused):
                target.write_bytes(b'audio')
                self.assertIn('--no-playlist', command)
                return subprocess.CompletedProcess(command, 0, str(target), '')
            with patch('traxx_core.downloading.direct.run_with_auth_fallback', side_effect=execute), redirect_stdout(io.StringIO()):
                download_direct('https://youtu.be/abcdefghijk', args, False)
            target.unlink()
            with patch('traxx_core.downloading.direct.run_with_auth_fallback', return_value=subprocess.CompletedProcess([], 0, str(target), '')), self.assertRaises(RuntimeError):
                download_direct('https://youtu.be/abcdefghijk', args, False)


if __name__ == '__main__':
    unittest.main()
