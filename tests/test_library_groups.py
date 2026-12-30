import logging
import sqlite3
from contextlib import closing
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import library_groups as groups
import file_safety
import task_runner as runner


@unittest.skipUnless(os.name == 'nt', 'Windows junctions')
class GroupTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = self.base / '音声库'
        self.root.mkdir()
        self.enterContext(patch.object(groups, 'STORE', self.base/groups.INDEX))
        self.cfg = SimpleNamespace(output_path=str(self.root), archive_group='cv',
                                   archive_multi_cv='junction', resource_path=str(self.base/'资源库'),
                                   recycle_path=str(self.base/'回收站'), renamer_config={})
        self.enterContext(patch.multiple(runner, conf=self.cfg, progress_ui=MagicMock(),
                                         logger=logging.getLogger('groups')))
        self.scraper = self.enterContext(patch.object(runner, 'get_shared_scraper')).return_value
        self.scraper.scrape_metadata.return_value = dict(cvs=['甲', '乙', '乙', '丙'], maker_name='社:团')
        self.work = self.base / 'download' / '[RJ123456]作品'
        self.work.mkdir(parents=True)
        (self.work/'track.wav').write_bytes(b'original')
        self.a, self.b, self.c = (self.root / cv / self.work.name for cv in '甲乙丙')
        runner.clear()
        self.addCleanup(runner.clear)

    def run_archive(self, work):
        runner.clear()
        runner.create_timeline([str(work)])
        runner.archive_loop()

    def test_links_rename_repair_and_reclassify(self):
        with runner.defer_library_links():
            self.run_archive(self.work)
            self.assertTrue(self.a.is_dir())
            self.assertFalse(self.b.exists())
            new = self.a.with_name('RJ123456 New')
            self.a.rename(new)
            runner._remap_work_root(str(self.a), str(new))
        self.a, self.b, self.c = (p.with_name(new.name) for p in (self.a, self.b, self.c))
        self.assertTrue(os.path.isjunction(self.b))
        self.assertTrue(self.b.samefile(self.a))
        self.assertTrue(self.c.samefile(self.a))
        self.assertEqual(runner._work_root_path(str(self.a/'track.wav')), str(self.a))
        self.assertEqual(list(groups.work_folders(self.root)), [self.a])
        self.assertEqual(sum('track.wav' in files for _, _, files in file_safety.walk(self.root)), 1)
        for path in [self.b, self.b/'track.wav', self.a.parent, self.root]:
            with self.assertRaises(OSError):
                runner.create_timeline([str(path)])
        before = os.lstat(self.b)
        os.rmdir(self.c)
        self.run_archive(self.a)
        self.assertTrue(os.path.samestat(before, os.lstat(self.b)))
        self.assertTrue(self.c.samefile(self.a))
        self.cfg.archive_group = 'maker'
        self.run_archive(self.a)
        self.assertFalse(os.path.lexists(self.b))
        self.assertFalse(os.path.lexists(self.c))
        self.assertEqual((self.root/'社：团'/new.name/'track.wav').read_bytes(), b'original')

    def test_conflict_and_replaced_junction(self):
        import _winapi
        self.b.mkdir(parents=True)
        (self.b/'keep').touch()
        self.run_archive(self.work)
        self.assertTrue((self.b/'keep').exists())
        self.assertTrue(self.c.samefile(self.a))
        os.rmdir(self.c)
        _winapi.CreateJunction(str(self.b), str(self.c))
        self.cfg.archive_multi_cv = 'first'
        self.run_archive(self.a)
        self.assertTrue(self.c.samefile(self.b))
        self.assertTrue((self.b/'keep').exists())
        self.assertTrue((self.a/'track.wav').exists())

    def test_alias_collision_stable_and_cleanup(self):
        self.b.mkdir(parents=True)
        (self.b/'keep').write_bytes(b'original')
        self.run_archive(self.work)
        alternative = self.b.with_name(self.b.name + '（联接）')
        self.assertTrue(os.path.isjunction(alternative))
        self.assertTrue(alternative.samefile(self.a))
        before = alternative.lstat()
        self.run_archive(self.a)
        self.assertTrue(os.path.samestat(before, alternative.lstat()))
        self.cfg.archive_group = 'none'
        self.run_archive(self.a)
        self.assertFalse(os.path.lexists(alternative))
        self.assertEqual((self.b/'keep').read_bytes(), b'original')

    def test_primary_change(self):
        self.run_archive(self.work)
        self.scraper.scrape_metadata.return_value = dict(cvs=['乙', '甲'])
        self.run_archive(self.a)
        self.assertFalse(os.path.isjunction(self.b))
        self.assertTrue(os.path.isjunction(self.a))
        self.assertFalse(os.path.lexists(self.c))
        self.assertEqual((self.b/'track.wav').read_bytes(), b'original')

    def test_no_rj_and_missing_metadata(self):
        self.scraper.scrape_metadata.side_effect = OSError('offline')
        unknown = self.work.with_name('123456')
        self.work.rename(unknown)
        self.run_archive(unknown)
        self.scraper.scrape_metadata.assert_not_called()
        work = Path(self.cfg.resource_path)/unknown.name
        self.assertTrue(work.exists())
        work.rename(self.work)
        self.run_archive(self.work)
        self.assertTrue((self.root/'未分类'/self.work.name).exists())

    def test_alias_parent_is_never_followed(self):
        import _winapi
        external = self.base/'external'
        external.mkdir()
        _winapi.CreateJunction(str(external), str(self.b.parent))
        self.run_archive(self.work)
        self.assertFalse(list(external.iterdir()))
        self.assertTrue(self.c.samefile(self.a))

    def test_never_delete_through_junction_or_remove_real_category(self):
        self.run_archive(self.work)
        for logical in (True, False):
            self.cfg.logical_deletion = logical
            for path in (self.b, self.b/'track.wav', self.a.parent, groups.STORE):
                self.assertFalse(runner.delete_file(str(path)))
            self.assertTrue(os.path.isjunction(self.b))
            self.assertEqual((self.a/'track.wav').read_bytes(), b'original')

    def test_replaced_with_real_directory(self):
        self.run_archive(self.work)
        os.rmdir(self.b)
        self.b.mkdir()
        self.cfg.archive_multi_cv = 'first'
        self.run_archive(self.a)
        self.assertTrue(self.b.is_dir())
        self.assertFalse(os.path.isjunction(self.b))
        self.assertFalse(os.path.lexists(self.c))
        self.assertTrue((self.a/'track.wav').is_file())

    def test_collision_does_not_consume_source(self):
        self.a.mkdir(parents=True)
        (self.a/'track.wav').write_bytes(b'keep')
        self.run_archive(self.work)
        self.assertEqual((self.a/'track.wav').read_bytes(), b'keep')
        self.assertEqual((self.work/'track.wav').read_bytes(), b'original')
        self.assertFalse(os.path.lexists(self.b))

    def test_grouping_disabled_keeps_mixed_root_boundaries(self):
        self.run_archive(self.work)
        self.cfg.archive_group = 'none'
        self.scraper.reset_mock()
        other = self.work.with_name('RJ123457')
        other.mkdir()
        (other/'track.wav').touch()
        self.run_archive(other)
        self.scraper.scrape_metadata.assert_not_called()
        self.assertEqual(set(groups.work_folders(self.root)), {self.a, self.root/other.name})
        self.assertEqual(runner._work_root_path(str(self.a/'track.wav')), str(self.a))

    def test_migration_preserves_links_and_survives_restart(self):
        self.run_archive(self.work)
        with closing(sqlite3.connect(groups.STORE)) as db, db:
            links = db.execute('SELECT * FROM links').fetchall()
            db.execute('DELETE FROM categories')
        for path in (self.a, self.b, self.c):
            (path.parent/groups.MARKER).touch()
        self.assertEqual(groups.migrate(self.root), 3)
        self.assertEqual(groups.migrate(self.root), 0)
        with closing(sqlite3.connect(groups.STORE)) as db:
            self.assertEqual(db.execute('SELECT * FROM links').fetchall(), links)
            self.assertEqual(db.execute('SELECT count(*) FROM categories').fetchone(), (3,))
        groups._category_ids.cache_clear()
        self.assertEqual(list(groups.work_folders(self.root)), [self.a])
        self.assertEqual(runner._work_root_path(str(self.a/'track.wav')), str(self.a))
        self.assertTrue(self.c.samefile(self.a))
        self.cfg.archive_group = 'maker'
        self.run_archive(self.a)
        self.assertFalse(os.path.lexists(self.c))
        self.assertFalse(any((p/groups.MARKER).exists() for p in self.root.iterdir() if p.is_dir()))

    def test_migration_skips_linked_and_nonempty_files(self):
        import _winapi
        external = self.base/'outside'
        external.mkdir()
        (external/groups.MARKER).touch()
        _winapi.CreateJunction(str(external), str(self.root/'alias'))
        for name in ('nonempty', 'stream', 'hardlink', 'nested', 'directory'):
            (self.root/name).mkdir()
        (self.root/'nonempty'/groups.MARKER).write_bytes(b'keep')
        stream = self.root/'stream'/groups.MARKER
        stream.touch()
        Path(str(stream)+':data').write_bytes(b'keep')
        os.link(external/groups.MARKER, self.root/'hardlink'/groups.MARKER)
        (self.root/'nested'/'disc').mkdir()
        (self.root/'nested'/'disc'/groups.MARKER).touch()
        (self.root/'directory'/groups.MARKER).mkdir()
        self.assertEqual(groups.migrate(self.root), 0)
        self.assertTrue((external/groups.MARKER).is_file())
        self.assertEqual(Path(str(stream)+':data').read_bytes(), b'keep')
        self.assertTrue((self.root/'nested'/'disc'/groups.MARKER).is_file())
        self.assertFalse((groups.STORE).exists())

    def test_failed_write_or_verify_keeps_marker_and_can_retry(self):
        self.a.parent.mkdir()
        marker = self.a.parent/groups.MARKER
        marker.touch()
        with patch.object(groups, '_database', side_effect=sqlite3.OperationalError('locked')):
            with self.assertRaises(sqlite3.Error):
                groups.migrate(self.root)
        self.assertTrue(marker.exists())
        with patch.object(groups, '_registered', return_value=False):
            self.assertEqual(groups.migrate(self.root), 0)
        self.assertTrue(marker.exists())
        self.assertTrue(groups.is_category(self.a.parent))
        self.assertEqual(groups.migrate(self.root), 1)
        self.assertFalse(marker.exists())

    def test_registration_tracks_identity_not_reused_folder_name(self):
        group = groups.category(self.cfg, 'CV')
        self.assertFalse((group/groups.MARKER).exists())
        moved = group.rename(self.root/'CV2')
        group.mkdir()
        self.assertTrue(groups.is_category(moved))
        self.assertFalse(groups.is_category(group))

    def test_old_database_import_scoped_to_library(self):
        self.run_archive(self.work)
        old = self.root/groups.LEGACY_INDEX
        with closing(sqlite3.connect(groups.STORE)) as db, closing(sqlite3.connect(old)) as legacy, legacy:
            legacy.execute('CREATE TABLE categories(identity TEXT PRIMARY KEY, name TEXT NOT NULL)')
            legacy.execute('CREATE TABLE links(owner TEXT, alias TEXT PRIMARY KEY, target TEXT, identity TEXT)')
            legacy.executemany('INSERT INTO categories VALUES (?,?)', db.execute('SELECT identity,name FROM categories'))
            legacy.executemany('INSERT INTO links VALUES (?,?,?,?)', db.execute('SELECT owner,alias,target,identity FROM links'))
        with patch.object(groups, 'STORE', self.base/'new.sqlite'):
            groups.migrate(self.root)
            self.assertFalse(old.exists())
            self.assertEqual(groups.selected_works(self.root, self.a.parent), [str(self.a)])
            self.assertEqual(groups.selected_works(self.root, self.b.parent), [])
            other = self.base/'other'
            other.mkdir()
            (other/'甲').mkdir()
            self.assertFalse(groups.is_category(other/'甲'))
            self.cfg.archive_group = 'maker'
            self.run_archive(self.a)
            self.assertFalse(os.path.lexists(self.b))
            self.assertTrue((self.root/'社：团'/self.a.name/'track.wav').is_file())

    def test_invalid_legacy_retained_and_missing_index_blocks(self):
        old = self.root/groups.LEGACY_INDEX
        old.write_bytes(b'not sqlite')
        with self.assertRaises(sqlite3.DatabaseError):
            groups.migrate(self.root)
        self.assertEqual(old.read_bytes(), b'not sqlite')
        old.unlink()
        with patch.object(groups, 'PROFILE', self.base):
            group = groups.category(self.cfg, 'A')
            groups.STORE.rename(self.base/'removed.db')
            with self.assertRaises(OSError):
                groups.is_category(group)

    def test_return_only_selected_work_preserving_tree_and_other_aliases(self):
        self.run_archive(self.work)
        second = self.work.with_name('RJ234567')
        second.mkdir()
        (second/'track.wav').write_bytes(b'second')
        self.run_archive(second)
        other = self.a.parent/second.name
        nested = self.a/'disc'
        nested.mkdir()
        (self.a/'track.wav').rename(nested/'track.wav')
        before = self.a.stat()
        self.cfg.archive_group = 'none'
        with runner.defer_library_links():
            self.run_archive(self.a)
        flat = self.root/self.a.name
        self.assertTrue(os.path.samestat(before, flat.stat()))
        self.assertEqual((flat/'disc'/'track.wav').read_bytes(), b'original')
        self.assertTrue(self.a.parent.is_dir())
        for link in (self.b, self.c):
            self.assertFalse(os.path.lexists(link))
            self.assertTrue((link.parent/other.name).samefile(other))
        self.assertEqual((other/'track.wav').read_bytes(), b'second')
        with closing(sqlite3.connect(groups.STORE)) as db:
            self.assertEqual(db.execute('SELECT DISTINCT owner FROM links').fetchall(), [(groups._identity(other),)])

    def test_return_conflict_or_failed_move_keeps_all_links(self):
        self.run_archive(self.work)
        self.cfg.archive_group = 'none'
        dest = self.root/self.a.name
        dest.mkdir()
        (dest/'track.wav').write_bytes(b'keep')
        self.run_archive(self.a)
        self.assertEqual((dest/'track.wav').read_bytes(), b'keep')
        self.assertTrue(self.b.samefile(self.a))
        dest.rename(self.root/'existing')
        with patch('library_groups.os.rename', side_effect=PermissionError('locked')):
            self.run_archive(self.a)
        self.assertFalse(dest.exists())
        self.assertTrue(self.b.samefile(self.a))
        self.assertTrue(self.c.samefile(self.a))
        self.assertEqual((self.a/'track.wav').read_bytes(), b'original')

    def test_return_leaves_replaced_entries_and_unmanaged_junction(self):
        import _winapi
        self.run_archive(self.work)
        self.cfg.archive_group = 'none'
        os.rmdir(self.b)
        self.b.mkdir()
        (self.b/'keep').write_bytes(b'unrelated')
        os.rmdir(self.c)
        _winapi.CreateJunction(str(self.b), str(self.c))
        user_link = self.b.parent/'manual'
        _winapi.CreateJunction(str(self.a), str(user_link))
        self.run_archive(self.a)
        self.assertTrue(os.path.isjunction(user_link))
        self.assertTrue(self.c.samefile(self.b))
        self.assertEqual((self.b/'keep').read_bytes(), b'unrelated')
        self.assertEqual((self.root/self.a.name/'track.wav').read_bytes(), b'original')

    def test_return_is_archive_only_and_cleanup_can_retry(self):
        self.run_archive(self.work)
        self.cfg.archive_group = 'none'
        runner.clear()
        runner.create_timeline([str(self.a)])
        runner.insert_rj(runner.timelines[0])
        self.assertTrue(self.b.samefile(self.a))
        with patch.object(groups, '_remove', side_effect=PermissionError('locked')):
            self.run_archive(self.a)
        self.assertTrue(os.path.lexists(self.b))
        flat = self.root/self.a.name
        self.run_archive(flat)
        self.assertFalse(os.path.lexists(self.b))
        self.assertFalse(os.path.lexists(self.c))
        self.assertEqual((flat/'track.wav').read_bytes(), b'original')

    def test_return_rejects_an_unidentified_subfolder(self):
        self.run_archive(self.work)
        extra = self.a.parent/'123456'
        extra.mkdir()
        (extra/'a.wav').touch()
        self.cfg.archive_group = 'none'
        self.run_archive(extra)
        self.assertTrue((extra/'a.wav').exists())
        self.assertFalse((self.root/extra.name).exists())
        self.assertTrue(self.c.samefile(self.a))

    def test_policies(self):
        meta = dict(cvs=['A', 'a', 'NUL', '..', 'B'])
        self.assertEqual(groups.groups(meta, 'cv', 'combined'), ['A、B'])
        self.assertEqual(groups.groups(meta, 'cv', 'multiple'), ['多人作品'])
        self.assertEqual(groups.groups(meta, 'cv', 'first'), ['A'])
        self.assertEqual(groups.groups({}, 'maker', 'first'), ['未分类'])
