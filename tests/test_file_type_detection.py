import gzip
from io import BytesIO
import os
from pathlib import Path
import plistlib
import struct
import subprocess
import tempfile
import unittest
import zipfile

from app_paths import seven_zip_exe
from archive_recognition import ArchiveLayout, RecognitionContext, recognize_archive
from file_type_detection import inspect_path
from zip import Zip


def make_zip(entries):
    stream = BytesIO()
    with zipfile.ZipFile(stream, 'w') as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    return stream.getvalue()


def box(name, data):
    return struct.pack('>I4s', len(data) + 8, name) + data


def video(data, *, tracks=True):
    moov = (box(b'trak', box(b'mdia', box(b'hdlr', b'\0' * 8 + b'vide'))) if tracks else b'')
    return box(b'ftyp', b'isom\0\0\0\0isom') + box(b'moov', moov) + box(b'mdat', data)


class FileDetectionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.zip = make_zip({'track.txt': b'fixture'})

    def write(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        return path

    def test_leading_formats_are_independent_of_name_and_size(self):
        for name in ('album', 'album.mp4', 'album.ipa', 'album.docx'):
            with self.subTest(name=name):
                path = self.write(name, self.zip)
                self.assertEqual(inspect_path(path).format, 'zip')
                self.assertTrue(recognize_archive(str(path)).is_candidate)
        false = self.write('renamed.zip', b'just text')
        self.assertEqual(inspect_path(false).format, 'text')
        self.assertFalse(recognize_archive(str(false)).is_candidate)
        corrupt = self.write('bad.zip', self.zip[:-22])
        self.assertEqual(inspect_path(corrupt).kind, 'damaged')
        empty = self.write('empty', make_zip({}))
        self.assertEqual(inspect_path(empty).format, 'zip')

    def test_package_formats_are_protected_under_alternate_extensions(self):
        fixtures = {
            'ipa': {'Payload/Test.app/Info.plist': plistlib.dumps({'CFBundleExecutable': 'Test'}),
                    'Payload/Test.app/Test': b'binary'},
            'apk': {'AndroidManifest.xml': b'\x03\0', 'classes.dex': b'dex\n035\0'},
            'docx': {'[Content_Types].xml': b'<Types/>', '_rels/.rels': b'<Relationships/>',
                     'word/document.xml': b'<document/>'},
            'epub': {'mimetype': b'application/epub+zip', 'META-INF/container.xml': b'<container/>'},
        }
        for kind, entries in fixtures.items():
            with self.subTest(kind=kind):
                path = self.write(f'{kind}.zip', make_zip(entries))
                self.assertEqual(inspect_path(path).format, kind)
                self.assertFalse(recognize_archive(str(path), context=RecognitionContext.NESTED).is_candidate)
        app = self.root / 'Test.app' / 'Contents'
        (app / 'MacOS').mkdir(parents=True)
        (app / 'Info.plist').write_bytes(plistlib.dumps({'CFBundleExecutable': 'Test'}))
        (app / 'MacOS' / 'Test').write_bytes(b'binary')
        self.assertEqual(inspect_path(app.parent).format, 'app')
        self.assertEqual(inspect_path(self.root).kind, 'directory')

    def test_iso_volume_structure_is_protected(self):
        image = bytearray(20 * 2048)
        pvd = memoryview(image)[16 * 2048:17 * 2048]
        pvd[:7] = b'\x01CD001\x01'
        pvd[80:88] = struct.pack('<I', 20) + struct.pack('>I', 20)
        pvd[128:132] = b'\0\x08\x08\0'
        pvd[156] = 34
        renamed = self.write('disc.zip', image)
        self.assertEqual(inspect_path(renamed).format, 'iso')
        self.assertFalse(recognize_archive(str(renamed)).is_candidate)

    def test_real_carrier_validates_overlay_and_is_retained(self):
        carrier = video(b'\0' * 128 + b'PK\x03\x04noise')
        plain = self.write('plain.dat', carrier)
        self.assertEqual(inspect_path(plain).format, 'mp4')
        self.assertFalse(recognize_archive(str(plain)).is_candidate)
        joined = self.write('joined.dat', carrier + self.zip)
        detection = inspect_path(joined)
        self.assertEqual(detection.media, 'mp4')
        self.assertEqual((detection.payload.start, detection.payload.end),
                         (len(carrier), len(carrier) + len(self.zip)))
        recognition = recognize_archive(str(joined))
        self.assertEqual(recognition.layout, ArchiveLayout.COVERED)
        self.assertEqual(recognition.payload, detection.payload)
        self.assertFalse(Zip(str(joined), [], True, recognition=recognition).del_after_unzip)
        fake = self.write('fake.mp4', video(self.zip, tracks=False))
        self.assertEqual(inspect_path(fake).kind, 'embedded')
        self.assertIsNone(inspect_path(fake).media)

    def test_embedded_zip_listing_and_bounded_staging(self):
        from unittest import mock
        from seven_z_driver import SevenZDriver, _payload_file, clear_staged_payload

        clear_staged_payload()
        self.addCleanup(clear_staged_payload)
        folder = self.root / 'temporary'
        folder.mkdir()
        self.enterContext(mock.patch.dict(os.environ, CHITOSE_PAYLOAD_TEMP=str(folder)))
        driver = SevenZDriver(seven_zip_exe())
        archives = []
        for i in range(4):
            path = str(self.write(f'payload{i}.bin', b'prefix' + self.zip + b'suffix'))
            recognition = recognize_archive(path)
            self.assertIsNotNone(recognition.payload)
            archives.append((path, recognition))
        names, _ = driver.get_namelist(archives[0][0], covered=True, recognition=archives[0][1])
        self.assertEqual(names, ['track.txt'])
        self.assertFalse(list(folder.iterdir()))
        with mock.patch('seven_z_driver.shutil.disk_usage', return_value=mock.Mock(free=0)):
            with self.assertRaisesRegex(OSError, '空间不足'):
                with _payload_file(*archives[0]):
                    self.fail('insufficient space')
        copies = []
        for i in (0, 1, 2, 0, 3):
            with _payload_file(*archives[i]) as (source, kind):
                self.assertEqual(kind, 'zip')
                self.assertEqual(Path(source).read_bytes(), self.zip)
                copies.append(source)
        self.assertEqual(copies[0], copies[3])
        self.assertFalse(Path(copies[1]).exists())
        clear_staged_payload()
        self.assertFalse(list(folder.iterdir()))

    def test_deep_scan_and_cancel(self):
        padded = b'\0' * (350 * 1024)
        path = self.write('deep.mp4', video(padded + self.zip + padded))
        self.assertTrue(inspect_path(path).limited)
        self.assertEqual(inspect_path(path, deep=True, cancelled=lambda: True).kind, 'cancelled')
        deep = inspect_path(path, deep=True)
        self.assertEqual(deep.kind, 'embedded')
        self.assertEqual(deep.media, 'mp4')
        self.assertEqual(inspect_path(path), deep)

    @unittest.skipUnless(os.path.isfile(seven_zip_exe()), 'requires 7-Zip')
    def test_volume_labels_follow_existing_group_after_more_parts_arrive(self):
        path = self.write('data.bin', b'X' * 45000)
        archive = self.root / 'album.7z'
        subprocess.run(
            [seven_zip_exe(), 'a', '-t7z', '-mx0', '-v16k', archive, path],
            check=True, capture_output=True,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
        )
        first, second, third = sorted(self.root.glob('album.7z.*'))
        held = [part.read_bytes() for part in (second, third)]
        second.unlink()
        third.unlink()
        self.assertEqual(inspect_path(first, volumes=True).detail, '同组卷未确认')
        for part, data in zip((second, third), held):
            part.write_bytes(data)
        for part in (first, second, third):
            disguised = part.with_name(part.name + '.S')
            part.rename(disguised)
        parts = list(self.root.glob('album.7z.*.S'))
        for part in parts:
            found = inspect_path(part, volumes=True)
            self.assertEqual((found.kind, found.format, found.detail), ('volume', '7z', '已确认 3 卷'))
        self.assertTrue(all(part.is_file() for part in parts))

    def test_appended_stream_and_cache_replacement(self):
        carrier = video(b'\0' * 64)
        path = self.write('stream.mp4', carrier + gzip.compress(b'track'))
        self.assertEqual(inspect_path(path).payload.format, 'gzip')
        altered = self.write('replacement', b'X' * path.stat().st_size)
        os.utime(altered, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
        altered.replace(path)
        self.assertEqual(inspect_path(path).format, 'text')


if __name__ == '__main__':
    unittest.main()
