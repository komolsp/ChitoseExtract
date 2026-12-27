import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import unittest
from unittest.mock import Mock, patch

import audio_convert
from filter import Filter
from lyric_formats import convert_path
from timeline import Archive, extend
from workflow_pause import WorkflowPause, process_files
from zip import Zip


class SafetyTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_shared_flac_destination_is_rejected_before_encoding(self):
        files = [self.root / ('01' + ext) for ext in ('.wav', '.aiff')]
        for file in files:
            file.write_bytes(file.suffix.encode())
        with patch.object(audio_convert, 'resolve_flac', return_value='flac'), \
                patch.object(audio_convert, 'convert_to_flac') as encode:
            self.assertEqual(audio_convert.convert_work_folder(str(self.root), {}), (0, 2))
        encode.assert_not_called()
        for file in files:
            self.assertEqual(file.read_bytes(), file.suffix.encode())

    def test_changed_source_failed_verification_and_target_race(self):
        for case in ('source', 'verify', 'target'):
            with self.subTest(case=case):
                source = self.root / (case + '.wav')
                target = source.with_suffix('.flac')
                source.write_bytes(b'original')

                def encode(_, temp, **kwargs):
                    Path(temp).write_bytes(b'bad' if case == 'verify' else b'fLaCencoded')
                    if case == 'source':
                        source.write_bytes(b'changed by user')
                    if case == 'target':
                        target.write_bytes(b'external')
                    return True

                with patch.object(audio_convert, '_convert_with_flac', side_effect=encode), \
                        patch.object(audio_convert.subprocess, 'run', return_value=Mock(returncode=int(case == 'verify'))):
                    self.assertIsNone(audio_convert.convert_to_flac(str(source), flac='flac'))
                self.assertTrue(source.exists())
                if case == 'target':
                    self.assertEqual(target.read_bytes(), b'external')
                else:
                    self.assertFalse(target.exists())

    def test_sidecar_and_directory_are_not_lossless_tracks(self):
        matcher = Filter([r'\.mp3$'], True, logging.getLogger())
        names = ['track.mp3', 'track.flac.lrc', 'other.wav.bak', 'folder.aif/cover.jpg']
        self.assertIsNone(matcher.pre_filter(names))
        for name in names:
            file = self.root / name
            file.parent.mkdir(exist_ok=True)
            file.touch()
        with patch('task_runner.delete_file') as delete:
            matcher.post_filter(str(self.root))
            delete.assert_not_called()
        self.assertNotIn('track.mp3', matcher.pre_filter(names + ['track.FLAC']))

    def test_incomplete_subtitles_do_not_recycle(self):
        for ext, body in [
            ('srt', '1\n00:00:01,000 --> 00:00:02,000\nok\n\n2\nbad timing\nbad\n'),
            ('vtt', 'WEBVTT\n\n00:01.000 --> 00:02.000\nok\n\n00:04.000 --> 00:03.000\nbad'),
            ('lrc', '[ar:test]\n[00:01.00]ok\n[00:xx]bad'),
        ]:
            with self.subTest(ext=ext):
                path = self.root / (ext + '.' + ext)
                path.write_text(body, encoding='utf8')
                recycle = Mock()
                result = list(convert_path(path, 'srt' if ext == 'lrc' else 'lrc', set(), recycle_source=recycle))
                self.assertIn('已保留', result[0][2])
                self.assertFalse(result[0][1].exists())
                recycle.assert_not_called()

    def test_clear_note_restores_file_rj_and_drops_verified_candidate(self):
        archive = Zip('RJ123456.zip', ['library'])
        archive.set_note('RJ987654')
        archive.set_note('temporary')
        archive.mark_extract_password_verified('temporary')
        archive.prioritize_passwords(('library',))
        archive.set_note('')
        self.assertEqual(archive.RJ_code, 'RJ123456')
        self.assertFalse(archive.is_extract_password_verified())
        self.assertNotIn('temporary', archive.preferred_passwords)
        self.assertNotIn('temporary', archive.pw_list)
        self.assertNotIn('RJ987654', archive.pw_list)
        self.assertIn('library', archive.pw_list)
        outer = Archive('plain.zip', 'RJ123456')
        inner = Archive('inner.zip')
        extend(inner, outer)
        inner.set_note('')
        self.assertIsNone(inner.RJ_code)

    def test_pause_drains_active_writes_before_acknowledging(self):
        for workers in (1, 2):
            paused, started, release = Event(), Event(), Event()
            control = WorkflowPause(lambda state: paused.set() if state == 'paused' else None)
            seen = []

            def work(path):
                seen.append(path)
                if len(seen) == workers:
                    started.set()
                release.wait(5)
                return True

            def dispatch():
                with control.bind():
                    list(process_files(range(6), workers, work, None, 'test'))

            thread = Thread(target=dispatch)
            thread.start()
            try:
                self.assertTrue(started.wait(3))
                control.set_paused(True)
                self.assertFalse(paused.is_set())
                release.set()
                self.assertTrue(paused.wait(3))
                self.assertEqual(len(seen), workers)
            finally:
                release.set()
                control.set_paused(False)
                thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertCountEqual(seen, range(6))
