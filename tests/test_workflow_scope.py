"""Regression tests for task ownership, filtering and paired moves."""
import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import file_ops
import task_runner
from filter import Filter, FilterDeleteError
from volume.rename import resolve_volume_paths_on_disk
from zip import Zip


class WorkflowScopeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.matcher = Filter([r'\.MP3$', 'FULL'], True, logging.getLogger())

    def put(self, name, data=b'fixture'):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def test_new_archive_cannot_resume_from_an_unowned_tree(self):
        archive = Zip(str(self.put('RJ123456.zip')))
        archive.queued_root = True
        self.put('RJ123456/old.zip')
        self.put('RJ123456_pk/old.zip')
        self.assertFalse(task_runner._should_resume_nested_only(archive))
        self.assertIsNone(task_runner._resolve_extracted_work_root(archive))
        real = self.put('RJ123456_pk_1/actual.wav').parent
        archive.published_root = str(real)
        self.assertEqual(task_runner._resolve_extracted_work_root(archive), str(real))

    def test_known_child_is_not_reclassified_by_a_sibling(self):
        child = Zip(str(self.put('work/disc/inner.zip')))
        child.queued_root = False
        self.put('work/disc/inner/other.zip')
        self.assertTrue(task_runner._is_nested_archive(child))

    def test_missing_group_cannot_claim_another_group(self):
        lost = [str(self.root / ('missing.7z.00' + part)) for part in '12']
        foreign = [self.put('other.7z.00' + part) for part in '12']
        with patch('volume.resolve_volume_archives') as resolver:
            self.assertEqual(resolve_volume_paths_on_disk(lost), lost)
            resolver.assert_not_called()
        self.assertTrue(all(f.exists() for f in foreign))

    def test_ambiguous_tracks_survive_repeated_filter_and_prefilter(self):
        names = ['01_WAV/01.wav', '02_MP3/01.mp3', '03_MP3/01.mp3']
        paths = [self.put(name) for name in names]
        self.assertIsNone(self.matcher.pre_filter(names))
        with patch('task_runner.delete_file') as delete:
            for _ in range(2):
                self.matcher.post_filter(str(self.root))
            delete.assert_not_called()
        self.assertTrue(all(f.exists() for f in paths))

    def test_empty_file_cannot_justify_removing_last_real_track(self):
        self.put('FULL.wav')
        self.put('empty.mp3', b'')
        sizes = {'FULL.wav': 7, 'empty.mp3': 0}
        self.assertEqual(self.matcher.pre_filter(list(sizes), sizes=sizes), [])
        with self.assertRaises(FilterDeleteError):
            self.matcher.post_filter(str(self.root))

    def test_paired_moves_reserve_subtitle_names_too(self):
        self.put('01.wav', b'original')
        self.put('01_1.lrc', b'original')
        for suffix in ('.wav', '.lrc', '.wav.vtt'):
            self.put('mp3/01' + suffix)
        self.matcher.post_filter(str(self.root))
        for suffix in ('.wav', '.lrc', '.wav.vtt'):
            self.assertEqual((self.root / ('01_2' + suffix)).read_bytes(), b'fixture')
        self.assertEqual((self.root / '01.wav').read_bytes(), b'original')
        self.assertEqual((self.root / '01_1.lrc').read_bytes(), b'original')

    def test_merge_keeps_paired_names(self):
        self.put('01.wav')
        self.put('child/01.wav')
        self.put('child/01.srt')
        task_runner._merge_directory_contents(str(self.root / 'child'), str(self.root))
        self.assertTrue((self.root / '01 (1).srt').exists())
        self.put('other/01.wav')
        self.put('other/01.lrc')
        task_runner._merge_directory_contents(str(self.root / 'other'), str(self.root))
        self.assertTrue((self.root / '01 (2).wav').exists())
        self.assertTrue((self.root / '01 (2).lrc').exists())

    def test_locked_subtitle_rolls_back_audio(self):
        a = self.put('disc/01.wav')
        b = self.put('disc/01.lrc')
        real = file_ops.safe_rename_path

        def rename(src, dest):
            return False if Path(src) == b else real(src, dest)

        with patch.object(file_ops, 'safe_rename_path', side_effect=rename):
            with self.assertRaises(OSError):
                file_ops.move_track_group([(str(f), str(self.root/f.name)) for f in [a, b]])
        self.assertTrue(a.exists() and b.exists())

    def test_labelled_format_folders_preserve_title_and_edition(self):
        files = ['early/【mp3】Album/01.mp3', 'early/【wav】Album/01.wav',
                 'standard/【mp3】Album/01.mp3', 'standard/【wav】Other/01.wav']
        self.assertEqual(self.matcher.pre_filter(files), files[1:])
        for name in files:
            self.put(name)
        with patch('task_runner.delete_file', side_effect=lambda path: Path(path).unlink()):
            self.matcher.post_filter(str(self.root))
            self.matcher.post_filter(str(self.root))
        self.assertTrue((self.root / files[2]).exists())
        self.assertFalse((self.root / files[0]).exists())

    def test_lifted_mp3_needs_one_unambiguous_counterpart(self):
        files = ['early/01.mp3', 'early/【wav】Album/01.flac', 'standard/01.mp3']
        self.assertEqual(self.matcher.pre_filter(files), files[1:])
        self.assertIsNone(self.matcher.pre_filter(files + ['early/【wav】Other/01.flac']))
