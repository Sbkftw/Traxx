import io
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from traxx_core.cli import summarize_error, set_verbose
from traxx_core.downloading import workflow
from traxx_core.downloading.metadata import MetadataResult


class LoggingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        set_verbose(False)
        self.addCleanup(set_verbose, False)

    def options(self, **overrides):
        values = dict(csv_path=self.root/'tracks.csv', download_dir=str(self.root/'downloads'), playlist_name='Playlist', audio_format='mp3', convert_audio=False, limit=1, dry_run=True, cookies_from_browser='', cookies_file='')
        return workflow.DownloadOptions(**(values | overrides))

    def test_historical_tracks_are_silent_and_counted_across_limit(self):
        rows = [dict(track_name=f'Historical {i}', artists='Artist', downloaded='yes') for i in range(100)]
        rows.insert(0, dict(track_name='Pending', artists='Artist', downloaded='no'))
        with redirect_stdout(io.StringIO()) as output:
            workflow.download_tracks(rows, self.options())
        log = output.getvalue()
        self.assertNotIn('Historical', log)
        self.assertNotIn('Skipping already', log)
        self.assertIn('already_downloaded=100, pending=1', log)
        self.assertIn('skipped_already_downloaded=100', log)
        self.assertIn('elapsed=', log)

    def test_matching_details_are_opt_in(self):
        def download(command, *args):
            Path(command[command.index('-o')+1].replace('%(ext)s','mp3')).write_bytes(b'audio')
            return subprocess.CompletedProcess(command, 0, '', '')
        for verbose in (False, True):
            with self.subTest(verbose=verbose), patch.object(workflow, 'pick_best_candidate', return_value=({'id':'video','title':'Matched title'},'technical score')), patch.object(workflow, 'run_with_auth_fallback', side_effect=download), patch.object(workflow, 'tag_downloaded_file', return_value=MetadataResult(True)), redirect_stdout(io.StringIO()) as output:
                workflow.download_tracks([dict(track_name='Song',artists='Artist',downloaded='no')], self.options(dry_run=False, verbose=verbose))
            log=output.getvalue()
            self.assertEqual('Match score' in log, verbose)
            self.assertIn('downloaded=1', log)
            self.assertIn('Remaining=0', log)

    def test_errors_show_the_cause_without_warning_dump(self):
        raw='WARNING: verbose transport warning\nWARNING: another warning\nERROR: Requested format is not available'
        with patch.object(workflow, 'pick_best_candidate', return_value=({'id':'video'},'score')), patch.object(workflow, 'run_with_auth_fallback', return_value=subprocess.CompletedProcess([],1,'',raw)), redirect_stdout(io.StringIO()) as output:
            workflow.download_tracks([dict(track_name='Song',artists='Artist',downloaded='no')], self.options(dry_run=False))
        log=output.getvalue()
        self.assertIn('Song - Artist: Requested format is not available',log)
        self.assertNotIn('verbose transport warning',log)
        self.assertIn('download_errors=1',log)

    def test_error_summary_prefers_actual_error_over_trailing_warnings(self):
        self.assertEqual(summarize_error('ERROR: actual cause\nWARNING: later detail'), 'actual cause')


if __name__ == '__main__':
    unittest.main()
