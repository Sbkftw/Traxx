import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from traxx_core.downloading import matching, runtime, workflow


class YoutubeRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.command = [sys.executable, '-m', 'yt_dlp', 'https://www.youtube.com/watch?v=3i6fkSFb370', '--js-runtimes', 'node', '--cookies-from-browser', 'firefox']

    def test_sabr_cookie_fallback_keeps_javascript_and_default_clients(self):
        failure = subprocess.CompletedProcess([], 1, '', 'SABR-only streaming experiment\nOnly images are available for download\nRequested format is not available')
        success = subprocess.CompletedProcess([], 0, 'audio downloaded', '')
        with patch.object(runtime, 'run_ytdlp_command', side_effect=[failure, success]) as run, redirect_stdout(io.StringIO()):
            result = runtime.run_with_auth_fallback(self.command, False, 'firefox', '', [])
        self.assertEqual(result.returncode, 0)
        retry = run.call_args.args[0]
        self.assertIn('--js-runtimes', retry)
        self.assertIn('node', retry)
        self.assertNotIn('--cookies-from-browser', retry)
        self.assertFalse(any('player_client=' in arg for arg in retry))
        self.assertIn('--cookies-from-browser', self.command)

    def test_cookie_file_failure_also_retries_anonymously(self):
        cmd = self.command[:-2] + ['--cookies', 'session.txt']
        failure = subprocess.CompletedProcess([], 1, '', 'Requested format is not available')
        with patch.object(runtime, 'run_ytdlp_command', side_effect=[failure, subprocess.CompletedProcess([], 0, '', '')]) as run, redirect_stdout(io.StringIO()):
            runtime.run_with_auth_fallback(cmd, False, '', 'session.txt', [])
        self.assertNotIn('--cookies', run.call_args.args[0])
        self.assertIn('node', run.call_args.args[0])

    def test_no_android_retry_or_unbounded_retry_without_cookies(self):
        failure = subprocess.CompletedProcess([], 1, '', 'Only images are available for download')
        with patch.object(runtime, 'run_ytdlp_command', return_value=failure) as run:
            result = runtime.run_with_auth_fallback(self.command[:-2], False, '', '', [])
        run.assert_called_once()
        self.assertEqual(result.returncode, 1)
        self.assertIn('yt-dlp[default]', runtime.stream_failure_hint(result.stderr))

    def test_successful_sabr_warning_is_not_retried(self):
        success = subprocess.CompletedProcess([], 0, '', 'Some formats skipped: SABR-only streaming experiment')
        with patch.object(runtime, 'run_ytdlp_command', return_value=success) as run:
            runtime.run_with_auth_fallback(self.command, False, 'firefox', '', [])
        run.assert_called_once()

    def test_non_stream_errors_are_not_retried_anonymously(self):
        failure = subprocess.CompletedProcess([], 1, '', 'Video is private')
        with patch.object(runtime, 'run_ytdlp_command', return_value=failure) as run:
            runtime.run_with_auth_fallback(self.command, False, 'firefox', '', [])
        run.assert_called_once()

    def test_metadata_uses_default_clients_with_js(self):
        success = subprocess.CompletedProcess([], 0, json.dumps({'id': 'video', 'duration': 385}), '')
        with patch.object(matching, 'build_js_runtimes', return_value=['node']), patch.object(matching, 'run_with_auth_fallback', return_value=success) as run:
            metadata, error = matching.fetch_video_metadata('video', False, '', '', [])
        self.assertEqual(metadata['duration'], 385)
        self.assertEqual(error, '')
        cmd = run.call_args.args[0]
        self.assertIn('node', cmd)
        self.assertFalse(any('player_client=' in arg for arg in cmd))

    def test_multiple_runtimes_use_separate_options(self):
        with patch.object(workflow, 'build_js_runtimes', return_value=['node', 'deno']):
            cmd = workflow.build_download_command(video_url='url', output_template='audio.%(ext)s', audio_format='mp3', convert_audio=True, cookies_from_browser='', cookies_file='')
        self.assertEqual(cmd.count('--js-runtimes'), 2)
        self.assertNotIn('node,deno', cmd)


if __name__ == '__main__':
    unittest.main()
