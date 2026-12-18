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

from traxx_core import app, batch, csv_store
from traxx_core.persistence import atomic_write_rows


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.ids = ['a' * 22, 'b' * 22]
        self.paths = []
        for index, playlist_id in enumerate(self.ids):
            path = self.root / f'Custom {index}.csv'
            atomic_write_rows(path, [{'track_id': f'old-{index}', 'track_name': 'Old', 'artists': 'Artist', 'downloaded': 'yes', 'playlist_url': f'https://open.spotify.com/playlist/{playlist_id}', 'playlist_name': f'Playlist {index}'}])
            self.paths.append(path)
        with patch.object(sys, 'argv', ['traxx', '--all']), redirect_stdout(io.StringIO()):
            self.args = app.parse_args()

    def test_no_arguments_selects_all_and_explicit_playlist_does_not(self):
        with patch.object(sys, 'argv', ['traxx']):
            self.assertTrue(app.parse_args().all)
        with patch.object(sys, 'argv', ['traxx', '--playlist-url', self.ids[0]]):
            self.assertFalse(app.parse_args().all)

    def test_all_rejects_conflicting_inputs(self):
        for extra in (['--csv', str(self.paths[0])], ['playlist'], ['--youtube-url', 'https://youtu.be/abcdefghijk']):
            with patch.object(sys, 'argv', ['traxx', '--all', *extra]), patch('sys.stderr', new_callable=io.StringIO), self.assertRaises(SystemExit):
                app.parse_args()

    def test_discovery_uses_playlist_url_not_track_url_and_ignores_backups(self):
        atomic_write_rows(self.root / 'Track links.csv', [{'spotify_url': 'https://open.spotify.com/track/abc'}])
        atomic_write_rows(self.root / 'Invalid.csv', [{'playlist_url': 'https://evil.com/playlist/' + self.ids[0]}])
        atomic_write_rows(self.root / 'backups/Copy.csv', [{'playlist_url': 'https://open.spotify.com/playlist/' + 'c' * 22}])
        with redirect_stdout(io.StringIO()):
            jobs = batch.discover_playlists(self.root)
        self.assertEqual([job.playlist_id for job in jobs], self.ids)

    def test_windows_worker_is_hidden_and_streams_events_without_shell(self):
        from traxx_core.events import EVENT_PREFIX
        job = batch.PlaylistJob(self.paths[0], self.ids[0], 'Playlist & name')
        events = []
        with patch.object(batch, 'os', SimpleNamespace(name='nt', environ={})), patch.object(batch, 'WindowsJob'), patch.object(batch.subprocess, 'CREATE_NO_WINDOW', 16, create=True), patch.object(batch.subprocess, 'Popen') as launch:
            process = launch.return_value
            process.stdout = io.StringIO(EVENT_PREFIX + '{"type":"download_finished","downloaded":1}\n')
            process.wait.return_value = process.poll.return_value = 0
            with batch.WorkerPool(1) as pool:
                pool.submit(job, self.args, events.append)
                self.assertEqual(pool.wait(), [0])
        command = launch.call_args.args[0]
        self.assertIn(str(job.csv_path), command)
        self.assertIn('--worker', command)
        self.assertNotIn('--playlist-url', command)
        self.assertEqual(launch.call_args.kwargs['creationflags'], 16)
        self.assertNotIn('shell', launch.call_args.kwargs)
        self.assertEqual([event['type'] for event in events], ['download_finished', 'worker_finished'])

    def run_batch(self, fail_first=False):
        jobs = batch.discover_playlists(self.root)
        creds = app.SpotifyCredentials('id', 'secret', 'redirect', 'scope')
        session = SimpleNamespace(access_token='token', granted_scope='scope')
        def fetch(playlist_id, token):
            if fail_first and playlist_id == self.ids[0]:
                raise RuntimeError('Temporary Spotify failure')
            index = self.ids.index(playlist_id)
            return [{'track_id': f'old-{index}', 'track_name': 'Old', 'artists': 'Artist'}, {'track_id': f'new-{index}', 'track_name': 'New', 'artists': 'Artist'}]
        with patch.object(app, 'discover_playlists', return_value=jobs), patch.object(app, 'load_spotify_credentials', return_value=creds), patch.object(app, 'get_user_access_token', return_value=session) as auth, patch.object(app, 'run_diagnostics', return_value='Renamed playlist'), patch.object(app, 'fetch_all_tracks', side_effect=fetch), patch.object(app, 'WorkerPool') as pool_type, patch.object(app, 'file_lock', wraps=app.file_lock), redirect_stdout(io.StringIO()):
            launch = pool_type.return_value.__enter__.return_value.submit
            # Keep the batch lock inside the test directory.
            with patch.object(app, 'Path', wraps=Path) as paths:
                paths.side_effect = lambda value: self.root / '.all.lock' if value == 'output/.all.lock' else Path(value)
                app.run_all(self.args)
        return auth, launch

    def test_batch_authenticates_once_syncs_each_csv_and_preserves_history(self):
        auth, launch = self.run_batch()
        auth.assert_called_once()
        self.assertEqual(launch.call_count, 2)
        for path in self.paths:
            with path.open(encoding='utf-8', newline='') as stream:
                rows = list(csv.DictReader(stream))
            self.assertEqual([row['downloaded'] for row in rows], ['yes', 'no'])
            self.assertEqual(rows[1]['playlist_name'], 'Renamed playlist')
            self.assertEqual(rows[0]['playlist_url'], rows[1]['playlist_url'])

    def test_one_playlist_failure_does_not_stop_others(self):
        auth, launch = self.run_batch(fail_first=True)
        auth.assert_called_once()
        launch.assert_called_once()
        self.assertEqual(launch.call_args.args[0].playlist_id, self.ids[1])

    def test_no_download_syncs_without_launching(self):
        self.args.no_download = True
        _, launch = self.run_batch()
        launch.assert_not_called()

    def test_dry_run_changes_no_csv_and_launches_no_real_process(self):
        self.args.dry_run = True
        originals = [path.read_bytes() for path in self.paths]
        _, launch = self.run_batch()
        launch.assert_not_called()
        self.assertEqual([path.read_bytes() for path in self.paths], originals)

    def test_custom_csv_merge_keeps_its_identity(self):
        result = csv_store.merge_tracks_with_existing_csv([{'track_id': 'new'}], 'Renamed', self.ids[0], csv_path=self.paths[0])
        self.assertEqual(result.output_path, str(self.paths[0]))
        self.assertEqual(result.rows[0]['downloaded'], 'yes')


    def test_independent_playlist_locks_allow_concurrent_workers(self):
        from traxx_core.persistence import file_lock
        def arguments(path):
            with patch.object(sys, 'argv', ['traxx', '--csv', str(path), '--download-dir', str(self.root / 'downloads')]):
                return app.parse_args()
        first, second = [arguments(path) for path in self.paths]
        with file_lock(self.root / 'downloads' / self.paths[0].stem / '.traxx.lock'), patch.object(app, 'run') as run:
            app.execute(second)
            run.assert_called_once_with(second)
            with self.assertRaises(RuntimeError):
                app.execute(first)

    def test_no_arguments_main_dispatches_batch(self):
        with patch.object(sys, 'argv', ['traxx']), patch.object(app, 'load_dotenv'), patch.object(app, 'run_all') as run_all, redirect_stdout(io.StringIO()):
            app.main()
        run_all.assert_called_once()

    def test_worker_reports_failure_without_prompting(self):
        with patch.object(sys, 'argv', ['traxx', '--csv', str(self.paths[0]), '--worker']), patch.object(app, 'load_dotenv'), patch.object(app, 'execute', side_effect=RuntimeError('failed')), patch('builtins.input') as pause, redirect_stdout(io.StringIO()) as output:
            with self.assertRaises(SystemExit) as result:
                app.main()
        self.assertEqual(result.exception.code, 1)
        pause.assert_not_called()
        self.assertIn('failed', output.getvalue())
        self.assertIn('TRAXX_EVENT ', output.getvalue())


if __name__ == '__main__':
    unittest.main()
