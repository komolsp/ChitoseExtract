"""Exercise real filesystem guards with disposable files."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import wave

import filter as rules
import task_runner


class IntegrityTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_empty_wave_is_not_a_lossless_replacement(self):
        wav = self.root / '01.wav'
        with wave.open(str(wav), 'wb') as stream:
            stream.setparams((1, 2, 8000, 0, 'NONE', ''))
            stream.writeframes(bytes(16000))
        self.assertTrue(rules._valid_lossless(wav))
        wav.write_bytes(b'')
        self.assertFalse(rules._valid_lossless(wav))

    def test_merge_keeps_both_extensions(self):
        stage = self.root / 'stage'
        stage.mkdir()
        (stage / 'track.wav').write_bytes(b'new')
        (self.root / 'track.wav').write_bytes(b'original')
        task_runner._merge_directory_contents(str(stage), str(self.root))
        self.assertEqual((self.root / 'track.wav').read_bytes(), b'original')
        self.assertEqual((self.root / 'track (1).wav').read_bytes(), b'new')

    @unittest.skipUnless(os.name == 'nt', 'Windows file copy')
    def test_cross_volume_recycle_does_not_sweep_new_files(self):
        src = self.root / 'src'
        dest = self.root / 'dest'
        src.mkdir()
        (src / 'a').write_bytes(b'original')
        copy = task_runner.shutil.copytree

        def during(*args, **kwargs):
            copy(*args, **kwargs)
            (src / 'late').write_bytes(b'late')

        with mock.patch.object(task_runner.file_ops, 'is_cross_drive_path', return_value=True), \
                mock.patch.object(task_runner.shutil, 'copytree', side_effect=during):
            with self.assertRaises(OSError):
                task_runner._move_to_recycle(str(src), str(dest))
        self.assertEqual((dest / 'a').read_bytes(), b'original')
        self.assertEqual((src / 'late').read_bytes(), b'late')

    def test_recycle_collision(self):
        src = self.root / 'a'
        dest = self.root / 'b'
        src.write_bytes(b'new')
        dest.write_bytes(b'old')
        with self.assertRaises(FileExistsError):
            task_runner._move_to_recycle(str(src), str(dest))
        self.assertEqual(src.read_bytes(), b'new')
        self.assertEqual(dest.read_bytes(), b'old')
