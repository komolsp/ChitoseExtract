from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import wave

from mutagen.id3 import TIT2, TPE1
from mutagen.wave import WAVE

import subtitle_script as script
import lyric_formats
import audio_tagger
import config


class SubtitleScriptTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.conf = SimpleNamespace(
            subtitle_script='t2s', subtitle_script_enabled=True, subtitle_format_enabled=False,
            subtitle_convert_name=True, subtitle_convert_text=True,
            subtitle_sources=('lrc', 'vtt', 'srt'), lyrics_target='lrc',
            subtitle_recycle_source=False, recycle_path=self.root / 'recycle')

    def convert(self, root=None):
        return list(script.convert_task(root or self.root, self.conf, set(), None))

    def audio(self):
        path = self.root / '聽見.wav'
        with wave.open(str(path), 'wb') as f:
            f.setparams((1, 2, 8000, 0, 'NONE', 'NONE'))
            f.writeframes(bytes(128))
        audio = WAVE(path)
        audio.add_tags()
        audio.tags.add(TIT2(encoding=3, text=['聲音']))
        audio.tags.add(TPE1(encoding=3, text=['藝術家']))
        audio.save()
        return path

    def test_unselected_sidecars_follow_audio_without_text_changes(self):
        self.conf.subtitle_sources = ('srt',)
        for mode in ('folder', 'audio', 'subtitle'):
            with self.subTest(mode=mode), TemporaryDirectory() as tmp:
                self.root = Path(tmp)
                audio = self.audio()
                source = audio.with_suffix('.srt')
                source.write_bytes('1\n00:00:01,000 --> 00:00:02,000\n聲音'.encode())
                original = '[00:01.125]聽見'.encode()
                audio.with_suffix('.lrc').write_bytes(original)
                vtt = 'WEBVTT\n\n00:01.000 --> 00:02.000\n聽見'.encode()
                (self.root / '聽見.wav.vtt').write_bytes(vtt)
                self.convert(dict(folder=self.root, audio=audio, subtitle=source)[mode])
                renamed = self.root / '听见.wav'
                self.assertTrue(renamed.is_file())
                self.assertEqual(renamed.with_suffix('.lrc').read_bytes(), original)
                self.assertEqual((self.root / '听见.wav.vtt').read_bytes(), vtt)
                self.assertIn('声音', renamed.with_suffix('.srt').read_text(encoding='utf8'))
                self.assertEqual(len(lyric_formats.matching_sidecars(renamed)), 3)

    def test_unselected_sidecar_collision_preserves_group(self):
        self.conf.subtitle_sources = ('srt',)
        audio = self.audio()
        audio.with_suffix('.lrc').write_bytes(b'[00:01.00]A')
        occupied = self.root / '听见.lrc'
        occupied.write_bytes(b'[00:02.00]B')
        self.assertIn('已存在', self.convert()[0][2])
        self.assertTrue(audio.exists())
        self.assertEqual(audio.with_suffix('.lrc').read_bytes(), b'[00:01.00]A')
        self.assertEqual(occupied.read_bytes(), b'[00:02.00]B')

    def test_pair_and_title_round_trip(self):
        audio = self.audio()
        path = self.root / '聽見.wav.vtt'
        text = 'WEBVTT\r\n\r\nNOTE 聲音\r\n\r\n識別\r\n00:01.000 --> 00:02.000\r\n<v 聲音>聽見</v>\r\n'
        path.write_bytes(text.encode('utf-8-sig'))
        events = self.convert(audio)
        self.assertCountEqual([e[2] for e in events], ['renamed', 'renamed', 'title', 'text'])
        new = self.root / '听见.wav'
        sidecar = self.root / '听见.wav.vtt'
        self.assertEqual(lyric_formats.matching_sidecars(new), [sidecar])
        self.assertEqual(sidecar.read_bytes(), text.replace('聽見', '听见').encode('utf-8-sig'))
        self.assertEqual(str(WAVE(new)['TIT2']), '声音')
        self.assertEqual(str(WAVE(new)['TPE1']), '藝術家')
        self.assertEqual(self.convert(), [])
        self.conf.subtitle_script = 's2t'
        self.convert(sidecar)
        self.assertEqual(path.read_bytes(), text.encode('utf-8-sig'))
        self.assertEqual(str(WAVE(audio)['TIT2']), '聲音')

    def test_title_only(self):
        audio = self.audio()
        path = audio.with_suffix('.lrc')
        path.write_bytes('[00:01.123]聽見'.encode())
        self.conf.subtitle_convert_name = False
        self.conf.subtitle_convert_text = False
        self.assertEqual(self.convert(), [(audio, audio, 'title')])
        self.assertEqual(path.read_bytes(), '[00:01.123]聽見'.encode())
        self.assertEqual(str(WAVE(audio)['TIT2']), '声音')

    def test_collision_keeps_pair(self):
        audio = self.audio()
        path = audio.with_suffix('.lrc')
        path.write_bytes('[00:00.50]聽見'.encode())
        other = self.root / '听见.lrc'
        other.write_bytes(b'existing')
        self.assertIn('已存在', self.convert()[0][2])
        self.assertTrue(audio.exists() and path.exists())
        self.assertEqual(other.read_bytes(), b'existing')

    def test_following_metadata_step_keeps_custom_title(self):
        self.audio()
        self.convert()
        ok, total = audio_tagger.tag_work_folder(
            str(self.root), {'work_name': 'Album'}, {'preserve_track_title': True})
        self.assertEqual((ok, total), (1, 1))
        self.assertEqual(str(WAVE(self.root / '听见.wav')['TIT2']), '声音')

    def test_source_filter_and_recycle_folder(self):
        self.conf.subtitle_sources = ('srt',)
        self.conf.recycle_path.mkdir()
        excluded = self.conf.recycle_path / '聽見.srt'
        excluded.write_bytes('1\n00:00:01,000 --> 00:00:02,000\n聲音'.encode())
        lrc = self.root / '聲音.lrc'
        lrc.write_bytes('[00:01.00]聽見'.encode())
        self.assertEqual(self.convert(), [])
        self.assertTrue(lrc.exists() and excluded.exists())

    def test_format_and_script(self):
        path = self.root / '聽見.srt'
        path.write_bytes('1\n00:00:01,125 --> 00:00:02,340\n聲音\n'.encode())
        self.conf.subtitle_format_enabled = True
        self.convert()
        self.assertEqual((self.root / '听见.lrc').read_bytes(), '[00:01.13]声音\n[00:02.34]\n'.encode())
        self.assertIn('聲音', (self.root / '听见.srt').read_text(encoding='utf-8'))

    def test_existing_lrc_and_off(self):
        path = self.root / '聽見.lrc'
        path.write_bytes('[ti:聲音]\n[00:01.125]聲音\n'.encode())
        self.conf.subtitle_script_enabled = False
        self.assertEqual(self.convert(), [])
        self.assertEqual(path.read_bytes(), '[ti:聲音]\n[00:01.125]聲音\n'.encode())
        self.conf.subtitle_format_enabled = True
        self.convert()
        self.assertEqual(path.read_bytes(), '[ti:聲音]\n[00:01.13]聲音\n'.encode())
        self.conf.subtitle_script_enabled = True
        self.convert()
        self.assertEqual((self.root / '听见.lrc').read_bytes(), '[ti:聲音]\n[00:01.13]声音\n'.encode())

    def test_migrate_old_switches(self):
        base = {'path': {'output': 'D:/audio', 'recycle': 'D:/recycle'}}
        for direction, keep, expected in [
                ('off', True, (True, False)), ('s2t', True, (False, True)),
                ('t2s', False, (True, True))]:
            raw = config._prepare_config(dict(base, subtitle_script=direction,
                subtitle_keep_format=keep, subtitle_convert_audio_name=True))
            self.assertEqual((raw['subtitle_format_enabled'], raw['subtitle_script_enabled']), expected)
            self.assertTrue(raw['subtitle_convert_name'])
        saved = config._prepare_config(dict(base, subtitle_script='s2t',
            subtitle_script_enabled=False, subtitle_format_enabled=False))
        self.assertFalse(saved['subtitle_script_enabled'] or saved['subtitle_format_enabled'])
        self.assertEqual(saved['subtitle_script'], 's2t')
