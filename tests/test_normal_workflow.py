import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

import file_safety
import filter as rules
import password
from timeline import Archive
from volume import rename


class NormalWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_restore_collision_uses_real_paths(self):
        initial = self.folder / 'first'
        formatted = self.folder / 'demo.7z.001'
        initial.write_bytes(b'one')
        self.addCleanup(rename.clear_rename_registry)
        self.assertTrue(rename.rename_volume(str(initial), str(formatted)))
        initial.write_bytes(b'two')
        self.assertEqual(rename.restore_renamed_volumes([str(formatted)]), [str(formatted)])
        self.assertEqual(initial.read_bytes(), b'two')
        self.assertEqual(formatted.read_bytes(), b'one')
        initial.unlink()
        self.assertEqual(rename.restore_renamed_volumes([str(formatted)]), [str(initial)])
        self.assertEqual(initial.read_bytes(), b'one')

    def test_password_save_does_not_claim_existing_tmp(self):
        target = self.folder / 'password.txt'
        other = self.folder / 'password.txt.tmp'
        other.write_bytes(b'keep')
        password.write_password([], str(target))
        self.assertEqual(other.read_bytes(), b'keep')
        with patch('password.os.replace', side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                password.write_password([], str(target))
        self.assertEqual(set(self.folder.iterdir()), {target, other})

    def test_filter_keeps_new_files(self):
        folder = self.folder / '01_mp3'
        folder.mkdir()
        item = folder / 'new.wav'
        real = os.rmdir

        def late(path):
            item.write_bytes(b'unrelated')
            real(path)

        matcher = rules.Filter([], True, Mock())
        with patch('os.rmdir', side_effect=late):
            with self.assertRaises(rules.FilterDeleteError):
                matcher._remove_matching_directory(str(folder), set(), 'mp3:dir', str(self.folder))
        self.assertEqual(item.read_bytes(), b'unrelated')

    def test_listing_is_lazy_and_preserves_pruning(self):
        child = self.folder / 'disc'
        child.mkdir()
        track = child / '01.wav'
        track.write_bytes(b'data')
        with patch.object(file_safety, 'walk', wraps=file_safety.walk) as walk:
            record = Archive(str(self.folder))
            walk.assert_not_called()
            self.assertEqual(record.file_list, [str(track)])
            self.assertEqual(record.file_list, [str(track)])
            walk.assert_called_once()
        iterator = file_safety.walk(self.folder)
        next(iterator)[1].clear()
        self.assertEqual(list(iterator), [])
