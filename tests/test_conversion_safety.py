"""End-to-end regressions for track ownership, legacy text and caption conversions."""
from pathlib import Path
import tempfile
import unittest
import wave

from mutagen.wave import WAVE

import audio_tagger
import lyric_formats as lyrics
import password
import task_runner


class ConversionSafetyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_merge_and_embed_uses_original_caption(self):
        child = self.root / 'child'
        child.mkdir()
        (self.root / '01.lrc').write_text('[00:00.00]A')
        (self.root / '01 (1).mp3.vtt').touch()
        with wave.open(str(child / '01.wav'), 'wb') as audio:
            audio.setparams((1, 2, 8000, 0, 'NONE', ''))
            audio.writeframes(bytes(1600))
        (child / '01.srt').write_text('1\n00:00:00,000 --> 00:00:00,100\nB\n')
        task_runner._merge_directory_contents(str(child), str(self.root))
        audio = self.root / '01 (2).wav'
        self.assertEqual(audio_tagger.embed_lyrics_in_task(str(audio), audio_tagger.TagConfig()), (1, 1))
        self.assertEqual(WAVE(audio).tags['USLT::und'].text, 'B')
        self.assertEqual((self.root / '01.lrc').read_text(), '[00:00.00]A')

    def test_single_sidecar_and_single_audio_do_not_attach_to_unrelated_tracks(self):
        child = self.root / 'child'
        child.mkdir()
        for name in ['a.wav', 'b.mp3.vtt']:
            (self.root / name).touch()
        for name in ['a.srt', 'b.flac']:
            (child / name).touch()
        task_runner._merge_directory_contents(str(child), str(self.root))
        self.assertTrue((self.root / 'a (1).srt').exists())
        self.assertTrue((self.root / 'b (1).flac').exists())

    def test_ambiguous_library_is_read_only(self):
        path = self.root / 'password.txt'
        for word in ['中文', '测试']:
            raw = (' ' + word + ' \t2026-01-01\t3\t2026-01-02\n').encode('gbk')
            path.write_bytes(raw)
            rows = password.read_password(path)
            self.assertEqual(rows[0].password, ' ' + word + ' ')
            with self.assertRaises(password.PasswordEncodingError):
                password.write_password(rows, path)
            self.assertEqual(path.read_bytes(), raw)

    def test_invalid_or_replacement_text_never_overwrites_library(self):
        path = self.root / 'password.txt'
        for raw in (b'\x81', b'\xff\xfe\x00', '\ufffd'.encode()):
            path.write_bytes(raw)
            with self.assertRaises(password.PasswordEncodingError):
                password.write_password([], path)
            self.assertEqual(path.read_bytes(), raw)

    def test_legacy_backup_and_history(self):
        path = self.root / 'password.txt'
        text = ' 密码 \t2026-01-01\t3\t2026-01-02\n'
        for codec in ('utf-16', 'utf-32', 'gbk'):
            raw = text.encode(codec)
            path.write_bytes(raw)
            rows = password.read_password(path)
            password.write_password(rows, path)
            self.assertEqual(path.read_text(encoding='utf8'), text)
            self.assertIn(raw, [p.read_bytes() for p in self.root.glob('*.bak')])

    def test_only_complete_entities(self):
        self.assertEqual(lyrics._plain('&copycat &copycat; &copy; &#65; &#x42; &amp;'),
                         '&copycat &copycat; © A B &')

    def test_prose_and_broken_timing(self):
        path = self.root / 'a.srt'
        first = '1\n00:00:01,000 --> 00:00:02,000\n'
        path.write_text(first + '12:30.00 and 14:00.00')
        self.assertEqual(lyrics.read_cues(path, strict=True)[0].text, '12:30.00 and 14:00.00')
        for separator in [' --> ', ' -> ', ' ', ' => ']:
            path.write_text(first + 'text\n00:00:03,000' + separator + '00:00:04,000\nbad')
            with self.assertRaises(ValueError):
                lyrics.read_cues(path, strict=True)

    def test_literal_tags_survive_roundtrip(self):
        path = self.root / 'a.vtt'
        path.write_text('WEBVTT\n\n00:01.000 --> 00:02.000\n&lt;i&gt;sample&lt;/i&gt; &amp;copy;')
        result, = lyrics.convert_path(path, 'srt', set())
        self.assertEqual(result[2], 'written')
        self.assertEqual(lyrics.read_cues(result[1]), lyrics.read_cues(path))

    def test_clear_only_when_rounded_gap_is_visible(self):
        for end, start, clear in [(2001, 2004, False), (2004, 2005, True),
                                  (2005, 2004, False), (1001, 2000, False)]:
            cues = [lyrics.Cue(1000, end, 'A'), lyrics.Cue(start, 3000, 'B')]
            lines = lyrics.render(cues, 'lrc').splitlines()
            self.assertEqual(len(lines), 4 if clear else 3)
            self.assertEqual(lines[-1], '[00:03.00]')
