import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import file_ops
import task_runner
from volume.rename import safe_rename


class SafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_rename_race(self):
        original = os.rename
        for index, move in enumerate((safe_rename, file_ops.move_path)):
            source = self.root / f'{index}.part'
            dest = source.with_suffix('.zip')
            source.write_bytes(b'original')

            def race(a, b):
                dest.write_bytes(b'new')
                original(a, b)

            with patch('os.rename', side_effect=race):
                try:
                    self.assertFalse(move(str(source), str(dest)))
                except FileExistsError:
                    pass
            self.assertEqual(source.read_bytes(), b'original')
            self.assertEqual(dest.read_bytes(), b'new')

    def test_keep_real_macosx_files(self):
        folder = self.root / '__MACOSX'
        folder.mkdir()
        track = folder / '._unique.wav'
        track.write_bytes(b'music')
        file_ops.flatten_wrapper_dirs(str(self.root))
        self.assertEqual(track.read_bytes(), b'music')

    def test_locked_volume(self):
        paths = [self.root / str(i) for i in range(2)]
        for path in paths:
            path.write_bytes(b'part')
        self.assertTrue(task_runner._volumes_ready(paths))
        if os.name == 'nt':
            with paths[1].open('rb'):
                self.assertFalse(task_runner._volumes_ready(paths))

    def test_unreadable_nested_wrapper(self):
        folder = self.root / 'disc'
        child = folder / 'disc'
        child.mkdir(parents=True)
        track = child / 'unique.wav'
        track.write_bytes(b'music')
        read = file_ops._list_dir_names_strict
        with patch.object(file_ops, '_list_dir_names_strict',
                          side_effect=lambda path: None if Path(path) == child else read(path)):
            with self.assertRaises(OSError):
                file_ops._hoist_wrapper_dir(str(folder), str(self.root))
        self.assertEqual(track.read_bytes(), b'music')
