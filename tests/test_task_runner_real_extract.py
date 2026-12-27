"""task_runner 真实解压端到端回归测试。"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import struct
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import app_paths
import password
import task_runner
from workflow_status import row_status
from filter import Filter
from tests import archive_fixture_builder as fixtures
from unzip_process_pool import ProcessResourceManager
from timeline import Timeline
from unzipper import Unzipper
from zip import Zip
from workflow_pause import pause_checkpoint


def _has_seven_zip() -> bool:
    return os.path.isfile(app_paths.seven_zip_exe())


class _Progress:
    def add2lis(self, _timelines):
        return None


@unittest.skipUnless(_has_seven_zip(), '需要内置或系统 7-Zip')
class TaskRunnerRealExtractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._fixtures_tmp = tempfile.TemporaryDirectory(prefix='runner_fixtures_')
        cls.fixtures = fixtures.build_fixture_tree(cls._fixtures_tmp.name)

    @classmethod
    def tearDownClass(cls):
        cls._fixtures_tmp.cleanup()

    def setUp(self):
        self._services = {
            'logger_service': task_runner.logger,
            'configuration': task_runner.conf,
            'password_list': task_runner.passwords,
            'unzip_service': task_runner.unzipper,
            'filter_service': task_runner.filter,
            'rename_service': task_runner.renamer,
            'progress_service': task_runner.progress_ui,
        }
        task_runner.clear()
        self._tmp = tempfile.TemporaryDirectory(prefix='runner_extract_')
        self.resource = ProcessResourceManager(2)
        self.logger = mock.MagicMock()
        self.passwords = []
        self.unzipper = Unzipper(self.logger, self.resource)
        self.conf = SimpleNamespace(
            del_after_unzip=False,
            del_after_reunzip=False,
            blacklist=[],
            thread_threshold_mb=10 ** 9,
            thread_compression_ratio=10 ** 9,
            output_path=os.path.join(self._tmp.name, 'output'),
            resource_path=os.path.join(self._tmp.name, 'resource'),
            recycle_path=os.path.join(self._tmp.name, 'recycle'),
            logical_deletion=False,
        )
        for path in (
            self.conf.output_path,
            self.conf.resource_path,
            self.conf.recycle_path,
        ):
            os.makedirs(path)
        task_runner.bind_runtime_services(
            logger_service=self.logger,
            configuration=self.conf,
            password_list=self.passwords,
            unzip_service=self.unzipper,
            filter_service=Filter([], False, self.logger),
            rename_service=None,
            progress_service=_Progress(),
        )

    def tearDown(self):
        task_runner.clear()
        task_runner.bind_runtime_services(**self._services)
        self._tmp.cleanup()

    def _copy_case(self, name: str, sources: list[str]) -> list[str]:
        case_dir = os.path.join(self._tmp.name, name)
        os.makedirs(case_dir)
        copied = []
        for source in sources:
            target = os.path.join(case_dir, os.path.basename(source))
            shutil.copy2(source, target)
            copied.append(target)
        return copied

    def _run_case(self, name: str, sources: list[str], *, passwords=(), note=''):
        task_runner.clear()
        self.logger.reset_mock()
        self.passwords[:] = [password.Password(value) for value in passwords]
        copied = self._copy_case(name, sources)
        task_runner.create_timeline([copied[0]])
        if note:
            task_runner.timelines[0].get_current_record().output_file.set_note(note)
        with mock.patch.object(password, 'write_password'):
            task_runner.unzip_loop()

        ops = [timeline.get_current_record().ops for timeline in task_runner.timelines]
        self.assertTrue(ops, name)
        self.assertFalse(
            any(op == 'scan_failed' or op.endswith('_failed') for op in ops),
            f'{name}: {ops}; errors={self.logger.error.call_args_list}; '
            f'debug={self.logger.debug.call_args_list[-3:]}',
        )
        self.assertTrue(
            all(any(record.ops == 'unzip' for record in timeline.records)
                for timeline in task_runner.timelines),
            f'{name}: 缺少成功 unzip 记录',
        )
        self.assertFalse(row_status(task_runner, task_runner.timelines)[2], name)
        task_runner.prune_after_step('unzip')
        self.assertEqual(task_runner.timelines, [], name)

    def _run_failure_case(self, name: str, sources: list[str]):
        task_runner.clear()
        self.logger.reset_mock()
        self.passwords.clear()
        copied = self._copy_case(name, sources)
        task_runner.create_timeline([copied[0]])
        with mock.patch.object(password, 'write_password'):
            task_runner.unzip_loop()

        ops = [timeline.get_current_record().ops for timeline in task_runner.timelines]
        self.assertTrue(ops, name)
        self.assertTrue(
            any(op == 'scan_failed' or op.endswith('_failed') for op in ops),
            f'{name}: {ops}',
        )
        self.assertTrue(row_status(task_runner, task_runner.timelines)[2], name)

    def test_encrypted_headers_need_one_listing_per_layer(self):
        root = Path(self._tmp.name)
        (root / 'proof.txt').write_bytes(b'unique')
        driver = self.unzipper.driver
        for name, source in [('inner.7z', 'proof.txt'), ('outer.7z', 'inner.7z')]:
            subprocess.run([driver.location_path, 'a', '-mhe=on', '-pfixture', name, source],
                           cwd=root, capture_output=True, check=True)
        with mock.patch.object(driver, 'probe_content_encrypted_single_block',
                               wraps=driver.probe_content_encrypted_single_block) as probe, \
                mock.patch.object(driver, 'get_namelist', wraps=driver.get_namelist) as listing:
            self._run_case('direct-header', [str(root / 'outer.7z')], note='fixture')
        probe.assert_not_called()
        self.assertEqual(listing.call_count, 2)
        self.assertEqual([f.read_bytes() for f in (root / 'direct-header').rglob('proof.txt')], [b'unique'])

    def test_prefilter_multiple_retained_files(self):
        root = Path(self._tmp.name)
        task_runner.filter = Filter(['FULL'], False, self.logger)
        for fmt, options in [('zip', []), ('7z', ['-ptestpw']), ('zip', ['-ptestpw', '-mem=AES256'])]:
            case = f'filter-{fmt}-{len(options)}'
            folder = root / (case + '-source')
            folder.mkdir()
            source = folder / f'RJ123456.{fmt}'
            names = ['keep1.wav', 'keep2.wav', 'skip_FULL.wav']
            for name in names:
                (folder / name).write_bytes(name.encode() * 32)
            subprocess.run([app_paths.seven_zip_exe(), 'a', *options, source, *names],
                           cwd=folder, capture_output=True, check=True)
            with mock.patch.object(self.unzipper.driver, 'unzip', wraps=self.unzipper.driver.unzip) as extract:
                self._run_case(case, [str(source)], passwords=('bad', 'testpw'))
            self.assertEqual({p.name: p.read_bytes() for p in (root / case).rglob('*.wav')},
                             {n: (folder / n).read_bytes() for n in names[:2]})
            if not options:
                self.assertTrue(any(set(c.kwargs.get('members') or ()) == set(names[:2])
                                    for c in extract.call_args_list))

    def test_all_filtered_preserves_source(self):
        root = Path(self._tmp.name)
        task_runner.filter = Filter(['FULL'], False, self.logger)
        self.conf.del_after_unzip = True
        source = root / 'RJ123456.zip'
        with zipfile.ZipFile(source, 'w') as z:
            z.writestr('skip_FULL.wav', b'only file')
        self._run_failure_case('all-filtered', [str(source)])
        self.assertEqual((root / 'all-filtered' / source.name).read_bytes(), source.read_bytes())

    def test_nested_bin_requires_content_evidence(self):
        root = Path(self._tmp.name)
        # Plausible gzip magic and an unterminated optional name are not an archive.
        noise = b'\xde\xad\xbe\xef' * 512 + b'\x1f\x8b\x08\x08' + b'\xff' * 4096
        def zip_member(name):
            inner = io.BytesIO()
            with zipfile.ZipFile(inner, 'w') as archive:
                archive.writestr(name, b'payload from genuine zip')
            return inner.getvalue()

        renamed = zip_member('inside-renamed.txt')
        embedded = b'\xde\xad\xbe\xef' * 512 + zip_member('inside-embedded.txt')
        padding = b'XYZ123' * 40000
        deep = padding + zip_member('inside-deep.txt') + padding
        for name, children in (
            ('ordinary-bin', {}),
            ('deep-bin', {'hidden.bin': deep}),
            ('mixed-bin', {'renamed.bin': renamed, 'embedded.bin': embedded}),
        ):
            with self.subTest(name=name):
                source = root / f'{name}.zip'
                with zipfile.ZipFile(source, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
                    archive.writestr('noise.bin', noise)
                    for filename, content in children.items():
                        archive.writestr(filename, content)
                self._run_case(name, [str(source)])
                outputs = list((root / name).rglob('noise.bin'))
                self.assertEqual(len(outputs), 1)
                self.assertEqual(outputs[0].read_bytes(), noise)
                inside = list((root / name).rglob('inside*.txt'))
                self.assertEqual(len(inside), len(children))
                self.assertTrue(all(file.read_bytes() == b'payload from genuine zip' for file in inside))

    def test_encrypted_numeric_names_and_diagnostic_paths(self):
        root = Path(self._tmp.name)
        for fmt in ('zip', '7z'):
            for name in ('001', '2.zst'):
                with self.subTest(fmt=fmt, name=name):
                    member = root / name
                    member.write_bytes(b'valid data' * 512)
                    target = root / f'ERROR Wrong password {name}.{fmt}'
                    subprocess.run([app_paths.seven_zip_exe(), 'a', '-ptestpw', target, name],
                                   cwd=root, capture_output=True, check=True)
                    driver = self.unzipper.driver
                    self.assertTrue(driver.test_archive(str(target), 'testpw')[0])
                    case = f'case-{fmt}-{name}'
                    with mock.patch.object(driver, 'test_archive', wraps=driver.test_archive) as probe:
                        self._run_case(case, [str(target)], passwords=('wrong', 'testpw'))
                        probe.assert_not_called()
                    files = [f for f in (root / case).rglob(name) if f.is_file()]
                    self.assertEqual([f.read_bytes() for f in files], [member.read_bytes()])

    def test_single_member_different_nested_passwords(self):
        root = Path(self._tmp.name)
        track = root / 'original.txt'
        track.write_bytes(b'original' * 8192)
        for fmt in ('zip', '7z'):
            inner = root / f'hidden-{fmt}.bin'
            outer = root / f'outer-{fmt}.zip'
            for archive, member, kind, key in (
                (inner, track, fmt, 'inner-key'), (outer, inner, 'zip', 'outer-key'),
            ):
                subprocess.run([app_paths.seven_zip_exe(), 'a', '-t' + kind, '-p' + key,
                                archive, member.name], cwd=root, capture_output=True, check=True)
            case = f'different-{fmt}'
            guesses = ['outer-key', *(f'miss-{i}' for i in range(17)), 'inner-key']
            self._run_case(case, [str(outer)], passwords=guesses)
            self.assertEqual([f.read_bytes() for f in (root / case).rglob(track.name)], [track.read_bytes()])
            self.assertFalse(list((root / case).rglob('.pk_attempt_*')))

    def test_wrapper_cleanup_preserves_nested_zip_branches(self):
        self.conf.flatten_wrappers = True
        self.conf.del_after_reunzip = True
        source = Path(self._tmp.name) / 'outer.zip'
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as child:
            child.writestr('disc/01.wav', b'inner')
        with zipfile.ZipFile(source, 'w') as outer:
            outer.writestr('audio/01.wav', b'outer')
            outer.writestr('bonus/inner.zip', buffer.getvalue())
        self._run_case('flatten', [str(source)])
        tracks = list((source.parent / 'flatten').rglob('*.wav'))
        self.assertEqual({p.read_bytes() for p in tracks}, {b'outer', b'inner'})
        self.assertEqual([p.name for p in tracks], ['01.wav', '01.wav'])
        self.assertNotEqual(tracks[0].parent, tracks[1].parent)

    def test_nested_zip_extracts_all_members_with_store_and_deflate(self):
        for method in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            with self.subTest(method=method):
                source = Path(self._tmp.name) / f'outer-{method}.zip'
                expected = {}
                with zipfile.ZipFile(source, 'w', compression=method) as parent:
                    for label in ('birds', 'wind', 'rain', 'stream'):
                        filename = f'{label}.txt'
                        expected[filename] = f'{label} data'.encode()
                        buffer = io.BytesIO()
                        with zipfile.ZipFile(buffer, 'w') as child:
                            child.writestr(filename, expected[filename])
                        parent.writestr(f'{label}.zip', buffer.getvalue())
                case = f'nested-{method}'
                self._run_case(case, [str(source)])
                files = (Path(self._tmp.name) / case).rglob('*.txt')
                self.assertEqual({file.name: file.read_bytes() for file in files}, expected)

    def test_nested_zip_preserves_cp932_and_utf8_paths(self):
        class LegacyName(zipfile.ZipInfo):
            def _encodeFilenameFlags(self):
                return self.filename.encode('cp932'), self.flag_bits & ~0x800

        source = Path(self._tmp.name) / 'outer-legacy-name.zip'
        contents = {
            'イラストJPG/メインビジュアル.txt': b'illustration',
            'おまけ音源/フリートーク.txt': b'extra track',
            '中文说明.txt': b'marked UTF-8',
        }
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, 'w') as inner:
            for name, data in contents.items():
                inner.writestr(name if name == '中文说明.txt' else LegacyName(name), data)
        with zipfile.ZipFile(source, 'w') as outer:
            outer.writestr('inner.zip', buffer.getvalue())

        case = 'nested-cp932'
        self._run_case(case, [str(source)])
        files = list((Path(self._tmp.name) / case).rglob('*.txt'))
        self.assertEqual({file.name: file.read_bytes() for file in files}, {
            Path(name).name: data for name, data in contents.items()
        })
        self.assertTrue(any(file.parent.name == 'イラストJPG' for file in files))
        self.assertTrue(any(file.parent.name == 'おまけ音源' for file in files))

    def test_unencrypted_zip_volumes_with_legacy_timestamps(self):
        source = Path(self._tmp.name) / 'legacy.zip'
        contents = {
            'track_01.txt': (1980, os.urandom(192 * 1024)),
            'track 01.txt': (1999, os.urandom(192 * 1024)),
        }
        with zipfile.ZipFile(source, 'w') as archive:
            for filename, (year, data) in contents.items():
                archive.writestr(zipfile.ZipInfo(filename, (year, 1, 1, 0, 0, 0)), data)
        raw = source.read_bytes()
        parts = []
        for offset in range(0, len(raw), 128 * 1024):
            part = source.with_suffix(f'.zip.{len(parts) + 1:03d}')
            part.write_bytes(raw[offset:offset + 128 * 1024])
            parts.append(str(part))
        self._run_case('old-volumes', parts)
        self._run_failure_case('missing-volume', [parts[0], parts[-1]])
        files = (Path(self._tmp.name) / 'old-volumes').rglob('*.txt')
        self.assertEqual(
            {file.name: file.read_bytes() for file in files},
            {filename: data for filename, (_, data) in contents.items()},
        )

    def test_driver_extracts_literal_member_with_option_prefix(self):
        root = Path(self._tmp.name)
        archive = root / 'literal.zip'
        with zipfile.ZipFile(archive, 'w') as output:
            output.writestr('@track 01.txt', b'first')
            output.writestr('@track_01.txt', b'second')
        names, _info = self.unzipper.driver.get_namelist(str(archive))
        self.assertEqual(names, ['@track 01.txt', '@track_01.txt'])
        target = root / 'exact'
        code, _ = self.unzipper.driver.unzip(
            str(archive), str(target), output_file='@track 01.txt',
        )
        self.assertEqual(code, 0)
        self.assertEqual([(path.name, path.read_bytes()) for path in target.iterdir()],
                         [('@track 01.txt', b'first')])

    def test_native_aes_single_member_and_clean_compatibility_fallback(self):
        import pyzipper

        root = Path(self._tmp.name)
        source = root / 'single-aes.zip'
        with pyzipper.AESZipFile(source, 'w', encryption=pyzipper.WZ_AES) as archive:
            archive.setpassword(b'testpw')
            archive.writestr('作品 01.txt', b'verified content')
        driver = self.unzipper.driver
        real_unzip = driver.unzip

        for mismatch in (False, True):
            with self.subTest(mismatch=mismatch):
                attempts = []

                def extract(*args, **kwargs):
                    native = kwargs.get('native_aes', False)
                    target = Path(args[1])
                    self.assertFalse(list(target.iterdir()))
                    attempts.append((native, target))
                    if native and mismatch:
                        (target / 'unexpected.txt').write_bytes(b'bad output name')
                        return 0, ''
                    return real_unzip(*args, **kwargs)

                case = f'aes-native-{mismatch}'
                with (
                    mock.patch('zip_wz_aes._NATIVE_SINGLE_ENTRY_MIN_PACKED', 0),
                    mock.patch.object(driver, 'unzip', side_effect=extract),
                ):
                    self._run_case(case, [str(source)], passwords=('testpw',))
                self.assertEqual([native for native, _ in attempts],
                                 [True, False] if mismatch else [True])
                self.assertEqual(len({target for _, target in attempts}), len(attempts))
                files = list((root / case).rglob('*.txt'))
                self.assertEqual([(file.name, file.read_bytes()) for file in files],
                                 [('作品 01.txt', b'verified content')])

    def test_native_aes_accepts_archive_written_by_7zip(self):
        root = Path(self._tmp.name)
        source = root / 'native-aes.zip'
        (root / 'inside.txt').write_bytes(b'native writer')
        driver = self.unzipper.driver
        subprocess.run([driver.location_path, 'a', '-tzip', '-mx=0', '-mem=AES256',
                        '-ptestpw', str(source), 'inside.txt'], cwd=root,
                       capture_output=True, check=True)
        with (
            mock.patch('zip_wz_aes._NATIVE_SINGLE_ENTRY_MIN_PACKED', 0),
            mock.patch.object(driver, 'unzip', wraps=driver.unzip) as extract,
        ):
            self._run_case('native-aes-writer', [str(source)], passwords=('testpw',))
        self.assertEqual(extract.call_count, 1)
        self.assertTrue(extract.call_args.kwargs.get('native_aes'))
        outputs = list((root / 'native-aes-writer').rglob('inside.txt'))
        self.assertEqual([file.read_bytes() for file in outputs], [b'native writer'])

    def test_aes_unicode_path_field_keeps_compatible_decoder(self):
        import pyzipper
        from zlib import crc32

        root = Path(self._tmp.name)
        source = root / 'legacy-aes.zip'
        with pyzipper.AESZipFile(source, 'w', encryption=pyzipper.WZ_AES) as archive:
            archive.setpassword(b'testpw')
            archive.writestr('legacy.txt', b'metadata decides the name')
        # pyzipper's writer supplies its own extra fields. Add the Unicode
        # path to the central directory to model existing archives on disk.
        unicode_path = b'\x01' + struct.pack('<I', crc32(b'legacy.txt')) + '旧名.txt'.encode()
        field = struct.pack('<HH', 0x7075, len(unicode_path)) + unicode_path
        raw = bytearray(source.read_bytes())
        end = raw.rindex(b'PK\x05\x06')
        size, central = struct.unpack_from('<II', raw, end + 12)
        name_len, extra_len = struct.unpack_from('<HH', raw, central + 28)
        insert = central + 46 + name_len + extra_len
        raw[insert:insert] = field
        struct.pack_into('<H', raw, central + 30, extra_len + len(field))
        struct.pack_into('<I', raw, end + len(field) + 12, size + len(field))
        source.write_bytes(raw)
        driver = self.unzipper.driver
        with (
            mock.patch('zip_wz_aes._NATIVE_SINGLE_ENTRY_MIN_PACKED', 0),
            mock.patch.object(driver, 'unzip', wraps=driver.unzip) as extract,
        ):
            self._run_case('legacy-aes-name', [str(source)], passwords=('testpw',))
        self.assertEqual(extract.call_count, 1)
        self.assertFalse(extract.call_args.kwargs.get('native_aes'))
        outputs = list((root / 'legacy-aes-name').rglob('*.txt'))
        self.assertEqual([(file.name, file.read_bytes()) for file in outputs],
                         [('旧名.txt', b'metadata decides the name')])

    def test_encrypted_7z_batches_require_header_evidence_and_share_threads(self):
        root = Path(self._tmp.name)
        expected = {f'proof-{index}.txt': f'payload {index}'.encode() for index in range(8)}
        for name, data in expected.items():
            (root / name).write_bytes(data)
        driver = self.unzipper.driver
        real_plan = self.unzipper._plan_archive_batches
        self.resource.max_workers = 4
        self.resource.parallel_formats = frozenset({'encrypted_7z'})
        for encrypted_header in (True, False):
            with self.subTest(encrypted_header=encrypted_header):
                directory = root / f'input-{encrypted_header}'
                directory.mkdir()
                inner = directory / 'inner.7z'
                outer = directory / 'outer.7z'
                subprocess.run([driver.location_path, 'a', '-t7z', '-ms=off', '-ptestpw',
                                '-mhe=on' if encrypted_header else '-mhe=off',
                                str(inner), *expected], cwd=root, capture_output=True, check=True)
                subprocess.run([driver.location_path, 'a', '-t7z', '-ptestpw', '-mhe=on',
                                str(outer), inner.name], cwd=directory, capture_output=True, check=True)

                def plan(archive, _size, *args):
                    return real_plan(archive, 2048, *args)

                case = f'encrypted-batches-{encrypted_header}'
                with (
                    mock.patch('unzipper.os.process_cpu_count', return_value=32, create=True),
                    mock.patch.object(self.unzipper, '_plan_archive_batches', side_effect=plan),
                    mock.patch.object(driver, 'unzip', wraps=driver.unzip) as extract,
                ):
                    self._run_case(case, [str(outer)], passwords=('testpw',), note='testpw')
                batches = [call.kwargs for call in extract.call_args_list if call.kwargs.get('members')]
                self.assertEqual([batch['batch_threads'] for batch in batches],
                                 [8] * 4 if encrypted_header else [])
                if batches:
                    self.assertCountEqual([name for batch in batches for name in batch['members']], expected)
                files = (root / case).rglob('proof-*.txt')
                self.assertEqual({file.name: file.read_bytes() for file in files}, expected)

    def test_batch_failure_drains_writers_before_clean_whole_fallback(self):
        source = Path(self._tmp.name) / 'batch.zip'
        data = {'one.txt': b'one', 'two.txt': b'two'}
        with zipfile.ZipFile(source, 'w') as archive:
            for name, content in data.items():
                archive.writestr(name, content)
        batches = [[(name, name, len(content))] for name, content in data.items()]
        driver = self.unzipper.driver
        real_unzip = driver.unzip
        entered = threading.Barrier(2)
        stopped = threading.Event()

        def extract(*args, members=None):
            if members is None:
                self.assertTrue(stopped.is_set(), '整包回退前仍有分批写入者')
                self.assertFalse(list(Path(args[1]).parent.glob('.pk_batches_*')))
                return real_unzip(*args)
            target = Path(args[1])
            target.mkdir()
            (target / 'partial.txt').write_bytes(b'partial')
            entered.wait(timeout=3)
            if members == ('one.txt',):
                raise OSError('simulated batch write failure')
            try:
                while True:
                    pause_checkpoint()
                    stopped.wait(timeout=0.01)
            finally:
                stopped.set()

        with mock.patch.object(self.unzipper, '_plan_archive_batches', return_value=batches), \
                mock.patch.object(driver, 'unzip', side_effect=extract):
            self._run_case('batch-failure', [str(source)])
        files = (Path(self._tmp.name) / 'batch-failure').rglob('*.txt')
        self.assertEqual({file.name: file.read_bytes() for file in files}, data)

    def test_changed_after_promotion_preserves_archive(self):
        source = Path(self._tmp.name) / 'source.zip'
        with zipfile.ZipFile(source, 'w') as archive:
            archive.writestr('keep.txt', b'important')
        archive = Zip(str(source), del_after_unzip=True)
        timeline = Timeline(archive, 'find_zip', archive)
        promote = task_runner._promote_staging

        def replace_after_move(src, dest):
            promote(src, dest)
            other = Path(dest, 'other.txt')
            other.write_bytes(b'same size')
            other.replace(Path(dest, 'keep.txt'))

        with mock.patch.object(task_runner, '_promote_staging', side_effect=replace_after_move), \
                mock.patch.object(task_runner, 'delete_file') as recycle:
            result = task_runner.unzip(timeline)
        recycle.assert_not_called()
        self.assertTrue(source.is_file())
        self.assertEqual(Path(result, 'keep.txt').read_bytes(), b'same size')

    def test_same_name_promotion_failure_keeps_source_and_staging(self):
        root = Path(self._tmp.name)
        source = root / 'source.zip'
        staging = root / '.pk_source'
        destination = root / 'source'
        with zipfile.ZipFile(source, 'w') as archive:
            archive.writestr('keep.txt', b'important')
        archive = Zip(str(source), del_after_unzip=True)
        timeline = Timeline(archive, 'find_zip', archive)

        with (
            mock.patch.object(task_runner, '_resolve_unzip_output_path',
                              return_value=(str(staging), 'same_name_staging')),
            mock.patch.object(task_runner, '_legacy_top_work_root', return_value=str(destination)),
            mock.patch.object(task_runner, '_promote_staging', side_effect=PermissionError('locked')),
            mock.patch.object(task_runner, 'delete_file') as recycle,
        ):
            self.assertEqual(task_runner.unzip(timeline), str(staging))
        recycle.assert_not_called()
        self.assertTrue(source.is_file())
        self.assertEqual((staging / 'keep.txt').read_bytes(), b'important')

    def test_plain_zip_7z_and_rar_finish_without_false_error(self):
        for fmt, source in self.fixtures['plain'].items():
            with self.subTest(fmt=fmt):
                self._run_case(f'plain_{fmt}', [source])

    def test_password_archives_finish_without_false_error(self):
        for fmt, source in self.fixtures['password'].items():
            with self.subTest(fmt=fmt):
                self._run_case(f'password_{fmt}', [source], passwords=('testpw',))

    def test_encrypted_zip_renamed_to_s_finishes_without_false_success(self):
        source_dir = os.path.join(self._tmp.name, 'renamed_password_source')
        os.makedirs(source_dir)
        disguised = fixtures.build_disguised_copies(
            source_dir,
            self.fixtures['password']['zip'],
            ['locked.S'],
        )
        self._run_case(
            'password_renamed_s',
            [disguised['locked.S']],
            passwords=('testpw',),
        )

    def test_disguised_and_extensionless_finish_without_false_error(self):
        cases = {
            'dat': self.fixtures['disguised']['game.dat'],
            'mp3': self.fixtures['disguised']['audio.mp3'],
            'txt': self.fixtures['disguised']['readme.txt'],
            'noext': self.fixtures['disguised']['noext'],
            'wrong_ext': self.fixtures['wrong_ext'],
        }
        for name, source in cases.items():
            with self.subTest(name=name):
                self._run_case(name, [source])

    def test_split_volumes_finish_without_false_error(self):
        for fmt, sources in self.fixtures['volumes'].items():
            with self.subTest(fmt=fmt):
                self._run_case(f'volumes_{fmt}', sources)

    def test_steganography_carriers_finish_without_false_error(self):
        for name, source in self.fixtures['stego'].items():
            with self.subTest(name=name):
                self._run_case(f'stego_{name}', [source])

    def test_nested_archives_finish_without_false_error(self):
        for name, source in self.fixtures['nested'].items():
            with self.subTest(name=name):
                self._run_case(f'nested_{name}', [source])

    def test_nested_encrypted_zip_renamed_to_s_finishes(self):
        source_dir = os.path.join(self._tmp.name, 'nested_renamed_source')
        os.makedirs(source_dir)
        payload = fixtures.write_payload_file(
            source_dir,
            'secret.txt',
            b'nested secret payload',
        )
        encrypted_zip = os.path.join(source_dir, 'inner.zip')
        fixtures.seven_zip_add(
            encrypted_zip,
            payload,
            password='testpw',
            format_flag='zip',
        )
        inner_s = os.path.join(source_dir, 'inner.S')
        shutil.copy2(encrypted_zip, inner_s)
        outer_zip = os.path.join(source_dir, 'outer.zip')
        fixtures.seven_zip_add(outer_zip, inner_s, format_flag='zip')

        self._run_case(
            'nested_encrypted_renamed_s',
            [outer_zip],
            passwords=('testpw',),
        )

    def test_wrong_password_and_corrupt_archive_remain_failures(self):
        self._run_failure_case(
            'wrong_password',
            [self.fixtures['password']['zip']],
        )
        corrupt_dir = os.path.join(self._tmp.name, 'corrupt_source')
        os.makedirs(corrupt_dir)
        corrupt = os.path.join(corrupt_dir, 'broken.zip')
        with open(corrupt, 'wb') as handle:
            handle.write(b'PK\x03\x04' + b'\xff' * 256)
        self._run_failure_case('corrupt', [corrupt])


if __name__ == '__main__':
    unittest.main()
