import io
import json
import tempfile
import os
import sys
from time import monotonic
from threading import Event
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from rich.console import Console

from traxx_core import app, batch
from traxx_core.events import EVENT_PREFIX, emit, event_handler, parse_event, write_event
from traxx_core.progress import ProgressDisplay
from traxx_core.persistence import atomic_write_rows


class ProgressTests(unittest.TestCase):
    def display(self, *, width=100, **options):
        stream = io.StringIO()
        console = Console(file=stream, width=width, color_system=None)
        return ProgressDisplay([('one','Deep House'),('two','Techno')], console=console, dry_run=True, **options), stream

    def test_event_protocol_handles_unicode_and_multiline_errors(self):
        event = dict(type='log', message='\u00d8DYSSEE\nERROR: failure')
        encoded = EVENT_PREFIX + json.dumps(event,ensure_ascii=True)
        self.assertEqual(parse_event(encoded), event)
        for invalid in ('ordinary logs', EVENT_PREFIX+'[]', EVENT_PREFIX+'{broken', EVENT_PREFIX+'{"type":3}'):
            self.assertIsNone(parse_event(invalid))
        events = []
        with event_handler(events.append):
            emit('phase',phase='matching')
        self.assertFalse(emit('phase',phase='matching'))
        self.assertEqual(events,[dict(type='phase',phase='matching')])

    def test_failed_attempts_advance_progress_but_remain_pending(self):
        display, _ = self.display()
        display.handle('one',dict(type='download_started',pending=4,already_downloaded=100))
        display.handle('one',dict(type='track_finished',processed=3,downloaded=2,failed=1))
        display.handle('one',dict(type='download_finished',processed=3,downloaded=2,failed=1,limited=True))
        state=display.states['one']
        self.assertEqual((state.processed,state.downloaded,state.failed),(3,2,1))
        self.assertEqual(state.phase,'limited')
        self.assertIn('Restants 2',display.summary())

    def test_zero_pending_and_sync_only_have_explicit_finished_states(self):
        display,_=self.display()
        display.handle('one',dict(type='synced',pending=0))
        display.handle('one',dict(type='finished',phase='up_to_date'))
        display.handle('two',dict(type='synced',pending=5))
        display.handle('two',dict(type='finished',phase='synced'))
        self.assertEqual(display.states['one'].phase,'up_to_date')
        self.assertEqual(display.states['two'].phase,'synced')
        self.assertIn('Playlists 2/2',display.summary())

    def test_worker_crash_does_not_claim_success(self):
        display,_=self.display()
        display.handle('one',dict(type='worker_finished',returncode=1))
        self.assertEqual(display.states['one'].phase,'failed')
        display.handle('two',dict(type='worker_finished',returncode=0))
        self.assertEqual(display.states['two'].phase,'failed')

    def test_plain_output_has_no_escape_sequences_or_repeated_frames(self):
        display,stream=self.display(no_progress=True)
        with display:
            display.handle('one',dict(type='download_started',pending=3))
            for index in range(3):
                display.handle('one',dict(type='track_started',track=f'Song {index}'))
                display.handle('one',dict(type='track_finished',processed=index+1,downloaded=index+1,failed=0))
            display.handle('one',dict(type='download_finished',processed=3,downloaded=3,failed=0))
        self.assertNotIn('\x1b',stream.getvalue())
        self.assertEqual(stream.getvalue().count('Playlists 1/2'),1)

    def test_render_fits_common_terminal_sizes_and_literal_titles(self):
        for width in (80,125):
            display,stream=self.display(width=width)
            display.states['one'].name='[red]My playlist'
            display.handle('one',dict(type='download_started',pending=4))
            display.handle('one',dict(type='phase',phase='downloading',track='Song [live]'))
            display.console.print(display.render())
            text=stream.getvalue()
            self.assertIn('[red]My',text)
            self.assertIn('0/4',text)
            self.assertTrue(all(len(line)<=width for line in text.splitlines()))

    def test_interrupt_marks_unfinished_playlists_cancelled(self):
        display,_=self.display()
        with self.assertRaises(KeyboardInterrupt):
            with display:
                raise KeyboardInterrupt
        self.assertTrue(all(state.finished and state.phase=='cancelled' for state in display.states.values()))

    def test_jobs_validation_and_display_flags(self):
        for value in ('0','-1'):
            with patch('sys.argv',['traxx','--jobs',value]),patch('sys.stderr',new_callable=io.StringIO),self.assertRaises(SystemExit):
                app.parse_args()
        with patch('sys.argv',['traxx','--jobs','2','--no-progress']):
            args=app.parse_args()
        self.assertTrue(args.all)
        self.assertTrue(args.no_progress)
        self.assertEqual(args.jobs,2)

    def test_real_workers_emit_completion_without_input_or_network(self):
        with tempfile.TemporaryDirectory() as temporary:
            root=Path(temporary)
            jobs=[]
            events=[]
            for index in range(2):
                path=root/f'Playlist {index}.csv'
                atomic_write_rows(path,[dict(track_name='Already copied',artists='Artist',downloaded='yes')])
                jobs.append(batch.PlaylistJob(path,'a'*22,f'Playlist {index}'))
            args=SimpleNamespace(download_dir=str(root/'downloads'),audio_format='mp3',limit=None,cookies='',cookies_from_browser='',reconcile=False,verbose=False,dry_run=False)
            with batch.WorkerPool(2) as pool:
                for job in jobs:
                    pool.submit(job,args,events.append)
                self.assertEqual(pool.wait(),[0,0])
            self.assertEqual(sum(event['type']=='download_finished' for event in events),2)
            self.assertEqual(sum(event['type']=='worker_finished' for event in events),2)
            self.assertTrue(all(event.get('downloaded',0)==0 for event in events))

    def test_live_display_restores_cursor_after_an_exception(self):
        stream=io.StringIO()
        console=Console(file=stream,force_terminal=True,force_interactive=True,width=100,color_system=None,legacy_windows=False,_environ={'TERM':'xterm-256color'})
        display=ProgressDisplay([('one','Deep House')],console=console)
        with self.assertRaises(RuntimeError):
            with display:
                display.handle('one',dict(type='phase',phase='syncing'))
                raise RuntimeError('interrupted sync')
        output=stream.getvalue()
        self.assertIn('\x1b[?25l',output)
        self.assertIn('\x1b[?25h',output)
        self.assertEqual(display.states['one'].phase,'failed')

    @unittest.skipUnless(os.name=='nt','Windows process-tree cancellation')
    def test_cancellation_stops_worker_and_grandchild(self):
        import ctypes
        ready=Event()
        child_pids=[]
        def receive(event):
            if event['type']=='ready':
                child_pids.append(event['child_pid'])
                ready.set()
        script=("import subprocess,sys,time,json; "
                "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)']); "
                "print('TRAXX_EVENT '+json.dumps({'type':'ready','child_pid':child.pid}),flush=True); "
                "time.sleep(60)")
        job=batch.PlaylistJob(Path('unused.csv'),'a'*22,'Cancellation test')
        started=monotonic()
        with patch.object(batch,'worker_command',return_value=[sys.executable,'-u','-c',script]):
            with self.assertRaises(KeyboardInterrupt):
                with batch.WorkerPool(1) as pool:
                    pool.submit(job,SimpleNamespace(),receive)
                    self.assertTrue(ready.wait(8),'Test worker did not start')
                    raise KeyboardInterrupt
        self.assertLess(monotonic()-started,8,'Cancellation waited for the child to finish naturally')
        kernel=ctypes.windll.kernel32
        kernel.OpenProcess.restype=ctypes.c_void_p
        kernel.GetExitCodeProcess.argtypes=[ctypes.c_void_p,ctypes.POINTER(ctypes.c_ulong)]
        kernel.CloseHandle.argtypes=[ctypes.c_void_p]
        for pid in child_pids:
            handle=kernel.OpenProcess(0x1000,False,pid)
            if handle:
                code=ctypes.c_ulong()
                try:
                    self.assertTrue(kernel.GetExitCodeProcess(handle,ctypes.byref(code)))
                    self.assertNotEqual(code.value,259,'Grandchild is still running')
                finally:
                    kernel.CloseHandle(handle)


if __name__=='__main__':
    unittest.main()
