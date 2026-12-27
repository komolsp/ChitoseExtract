"""Pairing contracts shared by pre-extraction and directory filtering."""
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from filter import Filter

PAIRS = [
    ('MP3/Disc 1/01.mp3', 'Disc 1/WAV/01.flac'),
    ('【ＭＰ３】作品/０１　序章.mp3', '作品_WAV/1-序章.wav'),
    ('Album (MP3)/Track 02 - Hello.mp3', '[FLAC] Album/02_Hello.flac'),
    ('MP3版/トラック03.mp3', 'WAV形式/3.aiff'),
    ('01.Title [MP3].mp3', '01_Title（WAV）.wav'),
    ('01. Intro.mp3', '01 - Intro.aif'),
    ('[mp3] Track 1.mp3', '01.flac'),
    ('【mp3】作品/ボイス.mp3', '【wav】作品/ホ\u3099イス.wav'),
    ('通常版/01.mp3', '通常版/【wav】作品/01.flac'),
    ('MP3/02 song.mp3', 'WAV/02 song.wav'),
]
PROTECTED = [
    ('特典/01.mp3', '通常版/01.wav'),
    ('Disc1/01.mp3', 'Disc2/01.wav'),
    ('01 A.mp3', '01 B.wav'),
    ('01 A.mp3', '02 A.wav'),
    ('01 A.mp3', '01.wav'),
    ('01_L.mp3', '01_R.flac'),
    ('01.mp3', '【WAV】Disc2/01.flac'),
    ('【MP3】A/01.mp3', '【WAV】B/01.wav'),
    ('MP3/CD1/01.mp3', 'WAV/CD2/01.wav'),
    ('01.mp3', '01 (instrumental).wav'),
    ('track.mp3', 'track.flac.lrc'),
    ('01.mp3', '01.wav', 'Track 1.flac'),
    ('01.mp3', 'Track 1.mp3', '01.wav'),
]


class AudioPairCompatibility(unittest.TestCase):
    def test_positive_and_negative(self):
        matcher = Filter([r'\.MP3$'], True, logging.getLogger())
        for names in PAIRS + PROTECTED:
            with self.subTest(names=names), tempfile.TemporaryDirectory() as temp:
                expected = list(names[1:] if names in PAIRS else names)
                sizes = dict.fromkeys(names, 7)
                self.assertEqual(matcher.pre_filter(list(names), sizes=sizes) or list(names), expected)
                root = Path(temp)
                for name in names:
                    f = root / name
                    f.parent.mkdir(parents=True, exist_ok=True)
                    f.write_bytes(name.encode())
                with patch('task_runner.delete_file', side_effect=lambda p: Path(p).unlink()):
                    matcher.post_filter(temp)
                    matcher.post_filter(temp)
                self.assertCountEqual([p.read_bytes().decode() for p in root.rglob('*') if p.is_file()], expected)
