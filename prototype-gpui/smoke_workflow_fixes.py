"""Offline end-to-end checks against a packaged engine in a temporary profile."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path
import sys
import tempfile
import wave
import zipfile

from mutagen.flac import FLAC
from mutagen.id3 import TIT2
from mutagen.wave import WAVE
from smoke_editors import check, exchange, require_success


def audio(path):
    with wave.open(str(path), 'wb') as stream:
        stream.setparams((1, 2, 44100, 0, 'NONE', ''))
        stream.writeframes(bytes(88200))
    sound = WAVE(path)
    sound.add_tags()
    sound.tags.add(TIT2(text='聲音'))
    sound.save()
    return path


def verify(exe, root):
    profile = root / 'profile'
    profile.mkdir()
    cache = profile / 'dlrenamer'
    cache.mkdir()
    with closing(sqlite3.connect(cache / 'cache.db')) as db:
        db.execute('CREATE TABLE workmetadatacache (rjcode TEXT PRIMARY KEY, metadata TEXT)')
        meta = dict(rjcode='RJ123458', work_name='Test album', maker_name='Test maker',
                    metadata_schema_version=100, scraper_locale='ja_jp', rjcodes_by_locale={})
        db.execute('INSERT INTO workmetadatacache VALUES (?,?)', (meta['rjcode'], json.dumps(meta)))
        db.commit()

    def execute(path, step, auto=False, **options):
        cfg = dict(path={k: str(profile / k) for k in ('output', 'resource', 'recycle')},
                   auto_next=auto, workflow_steps={'tag_audio': True},
                   renamer={'scraper_locale': 'ja_jp', 'scraper_http_proxy': 'http://127.0.0.1:1'},
                   audio_tag={'embed_lyrics': True}, **options)
        (profile / 'config.yaml').write_text(json.dumps(cfg), encoding='utf8')
        paths = path if isinstance(path, tuple) else (path,)
        steps = step if isinstance(step, tuple) else (step,)
        items = [dict(id=i, path=str(p), note='') for i, p in enumerate(paths)]
        events = exchange(exe, profile, [dict(command='run', auto=auto, step=s, items=items)
                                         for s in steps])
        require_success(events)
        rows = [e for e in events if e['kind'] == 'row']
        check(rows and not any(row['failed'] for row in rows), rows)

    srt = '1\n00:00:00,000 --> 00:00:00,900\n聲音\n'
    folder = root / 'RJ123456'
    folder.mkdir()
    audio(folder / '01.wav')
    audio(folder / '01_SEなし.wav')
    (folder / '01_SEなし.srt').write_text(srt, encoding='utf8')
    (folder / 'SEなし').mkdir()
    audio(folder / 'SEなし/02.wav')
    rules = dict(filter_dir=True, rules=dict(no_se_folder=True, no_se_wav=False, no_se_all=False))
    archive = root / 'RJ123457.zip'
    with zipfile.ZipFile(archive, 'w') as z:
        for item in folder.rglob('*.*'):
            z.write(item, '本編/' + item.relative_to(folder).as_posix())
    execute(archive, 'unzip', filter=rules)
    execute(folder, 'filter', filter=rules)
    for name in ('01_SEなし.wav', '01_SEなし.srt'):
        copies = [p for p in root.rglob(name) if profile not in p.parents]
        check(len(copies) == 2 and copies[0].read_bytes() == copies[1].read_bytes(), copies)
    check(not (folder / 'SEなし').exists(), 'folder rule disabled')

    wav = audio(root / 'RJ123458.wav')
    original = wav.read_bytes()
    wav.with_suffix('.lrc').write_text('[00:00.00]hello')
    execute(wav, 'convert_audio', True, audio_convert={'delete_source': False})
    check(wav.read_bytes() == original, 'source WAV modified')
    check(FLAC(wav.with_suffix('.flac'))['unsyncedlyrics'] == ['hello'], 'FLAC lyrics')
    check(FLAC(wav.with_suffix('.flac'))['album'] == ['Test album'], 'single FLAC metadata')
    execute(wav, 'tag_audio')
    tags = WAVE(wav).tags
    check(str(tags['TALB']) == 'Test album' and str(tags['TPE2']) == 'Test maker'
          and str(tags['TXXX:RJcode']) == 'RJ123458' and tags.getall('SYLT'), 'single WAV tags')

    # The other RJ file in this directory must not supply metadata to this track.
    loose = audio(root / '123456.wav')
    loose.with_suffix('.lrc').write_text('[00:00.00]loose')
    execute(loose, 'tag_audio')
    tags = WAVE(loose).tags
    check('TALB' not in tags and str(tags['TIT2']) == '聲音'
          and tags.getall('USLT')[0].text == 'loose', 'unrelated RJ or lost lyrics')

    script = dict(subtitle_script_enabled=True, subtitle_script='t2s', subtitle_convert_text=True)
    track = audio(root / '01.wav')
    vtt = root / '01.wav.vtt'
    header = 'WEBVTT\n\n00:00.000 --> 00:00.900\n'
    vtt.write_text(header + '聲音', encoding='utf8')
    execute(track, 'convert_lyrics', True, **script)
    check(WAVE(track).tags.getall('USLT')[0].text == '声音', 'converted lyrics ignored')
    execute(track, 'convert_lyrics', True, **script)
    check(WAVE(track).tags.getall('USLT')[0].text == '声音', 'repeat reverted lyrics')
    check(vtt.read_text(encoding='utf8') == header + '聲音', 'source VTT modified')
    execute(track, 'tag_audio')
    check(WAVE(track).tags.getall('USLT')[0].text == '聲音', 'standalone matching changed')

    track.with_suffix('.lrc').write_text('[00:00.00]聲音', encoding='utf8')
    for auto in (True, False):
        steps = 'convert_lyrics' if auto else ('convert_lyrics', 'tag_audio')
        execute(track, steps, auto, subtitle_format_enabled=False, subtitle_sources=['lrc'], **script)
        check(WAVE(track).tags.getall('USLT')[0].text == '声音', 'script-only lyrics reverted')
        check(vtt.read_text(encoding='utf8') == header + '聲音', 'unselected VTT modified')

    for auto in (True, False):
        for subtitle_first in (True, False):
            folder = root / f'pair-{auto}-{subtitle_first}'
            folder.mkdir()
            song = audio(folder / '01.wav')
            source = folder / '01.wav.vtt'
            source.write_text(header + '聲音', encoding='utf8')
            pair = (source, song) if subtitle_first else (song, source)
            steps = 'convert_lyrics' if auto else ('convert_lyrics', 'tag_audio')
            for attempt in range(2):
                execute(pair, steps, auto, **script)
                tags = WAVE(song).tags
                check(tags.getall('USLT')[0].text == '声音' and
                      tags.getall('SYLT')[0].text == [('声音', 0)], (pair, auto, attempt))
                check(source.read_text(encoding='utf8') == header + '聲音', 'VTT changed')

    audio(root / 'Track聲音.wav')
    subtitle = root / 'track聲音.srt'
    subtitle.write_text(srt, encoding='utf8')
    execute(subtitle, 'convert_lyrics', subtitle_format_enabled=False, subtitle_convert_name=True, **script)
    check((root / 'track声音.srt').exists() and str(WAVE(root / 'Track声音.wav')['TIT2']) == '声音',
          'case-insensitive rename')

    ruby = root / 'ruby.vtt'
    ruby.write_text(header + '<ruby>明日<rt>あした</rt></ruby>も', encoding='utf8')
    execute(ruby, 'convert_lyrics')
    check(ruby.with_suffix('.lrc').read_text(encoding='utf8') == '[00:00.00]明日も\n[00:00.90]\n',
          'ruby annotation')
    print('Workflow regressions including repeated and reordered lyric conversion OK')


if __name__ == '__main__':
    dist = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent / 'dist'
    with tempfile.TemporaryDirectory() as tmp:
        verify(dist / 'chitose-engine/chitose-engine.exe', Path(tmp))
