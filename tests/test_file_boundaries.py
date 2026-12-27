import logging
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from filter import Filter, FilterDeleteError
import lyric_formats
import audio_convert


class FileBoundaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.matcher = Filter([r'\.MP3$', 'FULL'], True, logging.getLogger())

    def test_matching_track_must_survive(self):
        self.assertIsNone(self.matcher.pre_filter(['a.mp3', 'b.wav']))
        self.assertEqual(self.matcher.pre_filter(['a.mp3', 'FULL.wav', 'cover.jpg']),
                         ['a.mp3', 'cover.jpg'])
        self.assertEqual(self.matcher.pre_filter(['mp3/a.mp3', 'wav/a.wav']), ['wav/a.wav'])
        self.assertEqual(self.matcher.pre_filter(['FULL.wav', 'cover.jpg']), [])

    def test_last_audio_guard_is_before_any_delete(self):
        for name in ('FULL.wav', 'cover.jpg'):
            (self.root / name).touch()
        with patch('task_runner.delete_file') as delete:
            with self.assertRaises(FilterDeleteError):
                self.matcher.post_filter(str(self.root))
            delete.assert_not_called()

    def test_srt_arrows_and_missing_separator(self):
        path = self.root / 'test.srt'
        first = '1\n00:00:01,000 --> 00:00:02,000\nA --> B\n'
        path.write_text(first)
        self.assertEqual(lyric_formats.read_cues(path, strict=True)[0].text, 'A --> B')
        path.write_text(first + '2\n00:00:03,000 -> 00:00:04,000\nbad')
        with self.assertRaises(ValueError):
            lyric_formats.read_cues(path, strict=True)

    def test_real_wave_tags_and_failed_save(self):
        import wave
        import audio_tagger
        from mutagen.wave import WAVE
        from mutagen.id3 import TRCK, TXXX, APIC
        path = self.root / 'track.wav'
        with wave.open(str(path), 'wb') as out:
            out.setnchannels(1)
            out.setsampwidth(2)
            out.setframerate(44100)
            out.writeframes(bytes(88200))
        audio = WAVE(path)
        audio.add_tags()
        audio.tags.add(TRCK(text='7'))
        audio.tags.add(TXXX(desc='Rating', text='5'))
        audio.tags.add(APIC(mime='image/jpeg', desc='Cover', data=b'user art'))
        audio.save()
        before = path.read_bytes()

        def fail(_audio, dest):
            Path(dest).write_bytes(b'partial')
            raise OSError('fixture')

        with patch.object(WAVE, 'save', fail):
            self.assertFalse(audio_tagger.tag_file(str(path), {'work_name': 'Album'}, {}))
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(audio_tagger.tag_file(str(path), {'work_name': 'Album'}, {},
                                              cover_bytes=b'new art'))
        tags = WAVE(path).tags
        self.assertEqual(str(tags['TRCK']), '7')
        self.assertEqual(str(tags['TXXX:Rating']), '5')
        self.assertEqual({p.data for p in tags.getall('APIC')}, {b'user art', b'new art'})
        self.assertEqual(str(tags['TALB']), 'Album')
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_icon_keeps_existing_cover_and_ini(self):
        from renamer import Renamer
        from scraper.scraper import Scraper
        from PIL import Image
        scraper = Scraper.__new__(Scraper)
        scraper.urlretrieve = lambda url, dest: Image.new('RGB', (256, 256), 'red').save(dest)
        renamer = Renamer.__new__(Renamer)
        renamer._Renamer__scraper = scraper
        renamer._Renamer__remove_jpg_file = True
        cover = self.root / 'cover.jpg'
        ini = self.root / 'desktop.ini'
        cover.write_bytes(b'user cover')
        ini.write_bytes(b'[.ShellClassInfo]\r\nInfoTip=private\r\n')
        with patch.object(Renamer, '_win_set_file_attributes'), \
                patch.object(Renamer, '_win_or_file_attributes'), \
                patch.object(Renamer, '_refresh_shell_icon'):
            renamer.changeIcon('RJ123456', 'fixture', str(self.root))
        self.assertEqual(cover.read_bytes(), b'user cover')
        self.assertIn('InfoTip=private', ini.read_text(encoding='utf16'))
        self.assertTrue((self.root/'@folder-icon-RJ123456.ico').is_file())

    def test_corrupt_existing_flac_preserves_both(self):
        source = self.root / '01.wav'
        target = source.with_suffix('.flac')
        source.write_bytes(b'fixture')
        target.write_bytes(b'broken')
        with patch('audio_convert.subprocess.run') as run:
            run.return_value.returncode = 1
            self.assertIsNone(audio_convert.convert_to_flac(str(source), flac='flac'))
            run.assert_not_called()
        self.assertEqual(source.read_bytes(), b'fixture')
        self.assertEqual(target.read_bytes(), b'broken')
