from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import wave

from mutagen.id3 import TIT2, USLT
from mutagen.wave import WAVE

import audio_tagger
from file_type_detection import inspect_path
import lyric_formats as lyrics


class LyricFormatTests(unittest.TestCase):
    def test_short_cp932_lyrics_keep_timestamps(self):
        from unittest.mock import patch
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / '01.lrc'
            path.write_bytes('[00:01.00]おはよう\n[00:05.00]おやすみ'.encode('cp932'))
            with patch.object(lyrics.chardet, 'detect', return_value={'encoding': 'cp1026'}):
                self.assertEqual(list(lyrics.convert_path(path, 'srt', set()))[0][2], 'written')
            cues = lyrics.read_cues(path.with_suffix('.srt'), strict=True)
            self.assertEqual([(c.start, c.text) for c in cues], [(1000, 'おはよう'), (5000, 'おやすみ')])

    def test_vtt_trailing_credit(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'track.vtt'
            cue = '00:00:01.000 --> 00:00:02.000\nTelegram@djyqlfy'
            base = 'WEBVTT\n\n' + cue + '\n\n'
            path.write_bytes((base + 'Telegram@djyqlfy\n\n').encode())
            self.assertEqual(lyrics.read_cues(path, strict=True),
                             [lyrics.Cue(1000, 2000, 'Telegram@djyqlfy')])
            for tail in ('missing timing', 'Telegram@djyqlfy\n\n' + cue):
                path.write_bytes((base + tail).encode())
                with self.assertRaises(ValueError):
                    lyrics.read_cues(path, strict=True)

    def test_lrc_hours_and_colon_fractions(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'track.lrc'
            path.write_bytes('[00:00:00.90][00:01:25]歌词\r\n[01:02:59.995]\r\n'.encode())
            self.assertEqual(inspect_path(path).format, 'lrc')
            self.assertEqual(lyrics.read_cues(path), [
                lyrics.Cue(900, None, '歌词'), lyrics.Cue(1250, 3779995, '歌词')])
            self.assertEqual(list(lyrics.convert_path(path, 'lrc', set()))[0][2], 'written')
            self.assertEqual(path.read_bytes(), '[00:00.90][00:01.25]歌词\r\n[63:00.00]\r\n'.encode())
            self.assertEqual(list(lyrics.convert_path(path, 'lrc', set()))[0][2], 'lrc_current')

    def test_all_timestamp_formats_and_vtt_filename_roundtrip(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'tr07.mp3.vtt'
            source.write_text(
                'WEBVTT\n\nNOTE ignored\n\nidentifier\n'
                '00:01.234 --> 00:03.210 align:start\n日本語 &amp; 中文\n第二行\n',
                encoding='utf-8',
            )
            self.assertEqual(inspect_path(source).format, 'vtt')
            cues = lyrics.read_cues(source)
            self.assertEqual(cues, [lyrics.Cue(1234, 3210, '日本語 & 中文\n第二行')])
            result = list(lyrics.convert_path(source, 'lrc', set()))
            self.assertEqual(result, [(source, root / 'tr07.lrc', 'written')])
            lrc = result[0][1]
            self.assertEqual(lrc.read_text(encoding='utf-8'),
                             '[00:01.23]日本語 & 中文\n[00:01.23]第二行\n[00:03.21]\n')
            self.assertEqual(lyrics.read_cues(lrc), [lyrics.Cue(1230, 3210, cues[0].text)])
            self.assertEqual(lyrics.output_path(lrc, 'vtt'), source)
            self.assertEqual(list(lyrics.convert_path(lrc, 'vtt', set()))[0][2], 'exists')
            srt = list(lyrics.convert_path(source, 'srt', set()))[0][1]
            self.assertEqual(lyrics.read_cues(srt), cues)
            source.unlink()
            vtt = list(lyrics.convert_path(srt, 'vtt', set()))[0][1]
            self.assertEqual(vtt.name, 'tr07.mp3.vtt')
            self.assertEqual(lyrics.read_cues(vtt), cues)

    def test_lrc_clear_times_roundtrip_for_gaps_and_adjacent_cues(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / 'track.srt'
            cues = [lyrics.Cue(100, 305, 'first'), lyrics.Cue(504, 605, 'second'),
                    lyrics.Cue(605, 59995, 'third')]
            source.write_text(lyrics.render(cues, 'srt'), encoding='utf-8')
            lrc = list(lyrics.convert_path(source, 'lrc', set()))[0][1]
            self.assertEqual(lrc.read_text(encoding='utf-8'),
                             '[00:00.10]first\n[00:00.31]\n[00:00.50]second\n'
                             '[00:00.61]third\n[01:00.00]\n')
            source.unlink()
            self.assertEqual(list(lyrics.convert_path(lrc, 'srt', set()))[0][2], 'written')
            self.assertEqual(lyrics.read_cues(source), [
                lyrics.Cue(100, 310, 'first'), lyrics.Cue(500, 610, 'second'),
                lyrics.Cue(610, 60000, 'third'),
            ])

    def test_lrc_repeated_timestamps_offset_and_vtt_alias(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / 'track.lrc'
            source.write_text('[offset:-50]\n[00:01.2][00:03.400]あ [01:23]\n', encoding='utf-16')
            cues = lyrics.read_cues(source)
            self.assertEqual([c.start for c in cues], [1150, 3350])
            self.assertEqual(cues[0].text, 'あ [01:23]')
            srt = list(lyrics.convert_path(source, 'srt', set()))[0][1]
            parsed = lyrics.read_cues(srt)
            self.assertEqual([c.end for c in parsed], [3350, 6350])
            alias = root / 'track.mp3.vvt'
            alias.write_text(lyrics.render(parsed, 'vtt'), encoding='utf-8')
            self.assertEqual(inspect_path(alias).format, 'vtt')
            self.assertEqual(list(lyrics.convert_path(alias, 'vtt', set()))[0][2], 'written')

    def test_source_filter_and_recycle_only_after_a_new_file_is_written(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            recycle = root / 'recycle'
            recycle.mkdir()
            timed = '1\n00:00:00,125 --> 00:00:01,500\ntext\n'
            for name in ('convert.srt', 'occupied.srt'):
                (root / name).write_text(timed, encoding='utf-8')
            (root / 'invalid.srt').write_text('no timestamps', encoding='utf-8')
            (root / 'ignored.vtt').write_text('WEBVTT\n\n00:00.125 --> 00:01.500\ntext\n', encoding='utf-8')
            (root / 'occupied.lrc').write_text('[00:00.12]existing\n', encoding='utf-8')
            (recycle / 'old.srt').write_text(timed, encoding='utf-8')

            def recycle_source(path):
                self.assertEqual(path.name, 'convert.srt')
                self.assertEqual((root / 'convert.lrc').read_text(encoding='utf-8'),
                                 '[00:00.13]text\n[00:01.50]\n')
                path.rename(recycle / path.name)
                return True

            outcomes = {source.name: outcome for source, _, outcome in lyrics.convert_path(
                root, 'lrc', set(), source_formats=('srt',), recycle_source=recycle_source,
                recycle_directory=recycle,
            )}
            self.assertEqual(outcomes['convert.srt'], 'recycled')
            self.assertEqual(outcomes['occupied.srt'], 'lrc_current')
            self.assertIn('时间戳', outcomes['invalid.srt'])
            self.assertEqual(len(outcomes), 3)
            self.assertTrue((recycle / 'convert.srt').is_file())
            self.assertFalse((root / 'convert.srt').exists())
            self.assertTrue((root / 'occupied.srt').is_file())
            self.assertTrue((root / 'invalid.srt').is_file())
            self.assertFalse((root / 'ignored.lrc').exists())
            self.assertFalse((recycle / 'old.lrc').exists())

    def test_existing_lrc_is_normalized_in_place_and_then_skipped(self):
        original = '[offset:-50]\r\n[00:01.235][00:03.40]台詞 [00:02.345]\r\n[00:59.995]\r\n'
        expected = '[offset:-50]\r\n[00:01.24][00:03.40]台詞 [00:02.345]\r\n[01:00.00]\r\n'
        with TemporaryDirectory() as tmp:
            for encoding in ('utf-8-sig', 'utf-16', 'cp932'):
                with self.subTest(encoding=encoding):
                    lrc = Path(tmp) / f'track-{encoding}.mp3.LRC'
                    lrc.write_bytes(original.encode(encoding))
                    self.assertEqual(list(lyrics.convert_path(lrc, 'lrc', set())),
                                     [(lrc, lrc, 'written')])
                    self.assertEqual(lrc.read_bytes(), expected.encode(encoding))
                    mtime = lrc.stat().st_mtime_ns
                    self.assertEqual(list(lyrics.convert_path(lrc, 'lrc', set())),
                                     [(lrc, lrc, 'lrc_current')])
                    self.assertEqual(lrc.stat().st_mtime_ns, mtime)

    def test_existing_lrc_target_keeps_its_text_and_source(self):
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / 'track.srt'
            source.write_text('1\n00:00:02,000 --> 00:00:03,000\noriginal\n', encoding='utf-8')
            dest = source.with_suffix('.lrc')
            dest.write_text('[00:02.001]translated\n[00:03.005]\n', encoding='utf-8')
            recycled = []
            result = list(lyrics.convert_path(source.parent, 'lrc', set(),
                                              recycle_source=recycled.append))
            self.assertEqual(result, [(source, dest, 'written')])
            self.assertEqual(dest.read_text(encoding='utf-8'), '[00:02.00]translated\n[00:03.01]\n')
            self.assertTrue(source.is_file())
            self.assertEqual(recycled, [])

    def test_tag_lyrics_preserves_existing_audio_metadata(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            audio = root / 'Track.07.wav'
            with wave.open(str(audio), 'wb') as handle:
                handle.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
                handle.writeframes(bytes(1600))
            wav = WAVE(audio)
            wav.add_tags()
            wav.tags.add(TIT2(encoding=3, text='existing title'))
            wav.tags.add(USLT(encoding=3, lang='jpn', desc='other', text='original'))
            wav.save()
            (root / 'track.07.mp3.vtt').write_text(
                'WEBVTT\n\n00:00.120 --> 00:00.600\n台詞\n', encoding='utf-8',
            )
            self.assertEqual(audio_tagger.embed_lyrics_in_task(str(audio), audio_tagger.TagConfig()), (1, 1))
            tags = WAVE(audio).tags
            self.assertEqual(str(tags['TIT2']), 'existing title')
            self.assertEqual(tags['USLT:other:jpn'].text, 'original')
            self.assertEqual(tags['USLT::und'].text, '台詞')
            self.assertEqual(tags['SYLT::und'].text, [('台詞', 120)])


if __name__ == '__main__':
    unittest.main()
