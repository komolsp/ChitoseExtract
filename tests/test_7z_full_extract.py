import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

from unzip_process_pool import ProcessResourceManager
from unzipper import Unzipper
from zip import Zip


class FullExtractTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / 'out'
        self.engine = Unzipper(Mock(), ProcessResourceManager(1))
        self.path = str(self.root / 'sample.7z')
        self.source = self.root / 'folder'
        self.source.mkdir()
        for name in ('a.jpg', 'b.jpg'):
            (self.source / name).write_bytes(os.urandom(32768))

    def archive(self, solid='off', password='fixture'):
        subprocess.run([self.engine.driver.location_path, 'a', '-ms=' + solid,
                        '-pfixture', self.path, 'folder'], cwd=self.root,
                       capture_output=True, check=True)
        return Zip(self.path, [password], recognition=self.engine.recognize_path(self.path))

    def test_single_pass(self):
        item = self.archive()
        stages = []
        self.engine.on_stage = stages.append
        driver = self.engine.driver
        with patch.object(driver, 'test_archive', wraps=driver.test_archive) as test:
            self.assertTrue(self.engine.load_namelist(item))
            self.assertFalse(item.is_extract_password_verified())
            self.assertTrue(self.engine.unzip(item, str(self.out), 1, 1))
            test.assert_not_called()
        self.assertTrue(item.is_extract_password_verified())
        self.assertLess(stages.index('正在读取目录'), stages.index('解压并校验中'))
        self.assertIn('正在核对解压文件', stages)
        self.assertNotIn('正在整包校验', stages)
        for f in self.source.iterdir():
            self.assertEqual(f.read_bytes(), (self.out / 'folder' / f.name).read_bytes())

    def test_solid_still_tested(self):
        item = self.archive('on')
        driver = self.engine.driver
        with patch.object(driver, 'test_archive', wraps=driver.test_archive) as test:
            self.assertTrue(self.engine.load_namelist(item))
            test.assert_called_once()

    def test_wrong_password_never_published(self):
        item = self.archive(password='incorrect')
        self.assertTrue(self.engine.load_namelist(item))
        self.assertFalse(self.engine.unzip(item, str(self.out), 1, 1))
        self.assertFalse(item.is_extract_password_verified())
        self.assertFalse(self.out.exists())
        self.assertTrue(Path(self.path).is_file())
        self.assertFalse(list(self.root.glob('.pk_attempt_*')))

    def test_mixed_encryption_keeps_full_test(self):
        item = self.archive()
        (self.root / 'plain.txt').write_bytes(b'plain')
        subprocess.run([self.engine.driver.location_path, 'a', self.path, 'plain.txt'],
                       cwd=self.root, capture_output=True, check=True)
        item = Zip(self.path, ['fixture'], recognition=self.engine.recognize_path(self.path))
        driver = self.engine.driver
        with patch.object(driver, 'test_archive', wraps=driver.test_archive) as test:
            self.assertTrue(self.engine.load_namelist(item))
            test.assert_called_once()
        self.assertFalse(item.compression_ratio_info.get('verify_during_extract'))

    def test_corrupt_data_not_published(self):
        item = self.archive()
        with open(self.path, 'r+b') as data:
            data.seek(4096)
            byte = data.read(1)
            data.seek(4096)
            data.write(bytes([byte[0] ^ 1]))
        item = Zip(self.path, ['fixture'], recognition=self.engine.recognize_path(self.path))
        self.assertTrue(self.engine.load_namelist(item))
        self.assertFalse(self.engine.unzip(item, str(self.out), 1, 1))
        self.assertFalse(item.is_extract_password_verified())
        self.assertFalse(self.out.exists())
        self.assertFalse(list(self.root.glob('.pk_attempt_*')))

    def test_partial_or_missing_files_never_published(self):
        item = self.archive()
        self.assertTrue(self.engine.load_namelist(item))
        self.engine._output_has_usable_partial_extract = Mock(return_value=True)
        for result in ((1, 'CRC Failed in encrypted file: inner.zip'), (0, '')):
            with patch.object(self.engine.driver, 'unzip', return_value=result):
                self.assertFalse(self.engine.single_threaded_unzip(item, self.out, known_password=True))
                self.assertFalse(item.is_extract_password_verified())
                self.assertFalse(self.out.exists())
        self.engine._output_has_usable_partial_extract.assert_not_called()

    def test_existing_output_keeps_full_test(self):
        item = self.archive()
        self.assertTrue(self.engine.load_namelist(item))
        self.out.mkdir()
        sentinel = self.out / 'original'
        sentinel.write_bytes(b'keep')
        with patch.object(self.engine.driver, 'test_archive', return_value=(False, 'CRC Failed')) as test, \
                patch.object(self.engine.driver, 'unzip') as extract:
            self.assertFalse(self.engine.single_threaded_unzip(item, self.out, known_password=True))
            test.assert_called()
            extract.assert_not_called()
        self.assertEqual(list(self.out.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b'keep')
