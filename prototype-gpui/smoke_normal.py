"""Offline regression checks for the packaged GPUI workflow."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import wave

from mutagen.flac import FLAC
from mutagen.wave import WAVE
from mutagen.id3 import TXXX
from smoke_editors import check, exchange


def run(exe, root):
    profile = root / 'profile'
    cache = profile / 'dlrenamer'
    cache.mkdir(parents=True)
    cfg = dict(path={k: str(profile/k) for k in ('output', 'resource', 'recycle')},
               logical_deletion=True, auto_next=True,
               workflow_steps={'tag_audio': True, 'convert_lyrics': False},
               audio_tag={'embed_cover': False, 'embed_lyrics': True},
               renamer={'scraper_locale': 'ja_jp', 'scraper_http_proxy': 'http://127.0.0.1:1'})
    (profile / 'config.yaml').write_text(json.dumps(cfg), encoding='utf8')
    meta = dict(rjcode='RJ123456', work_name='Test album', maker_name='Test maker',
                metadata_schema_version=100, scraper_locale='ja_jp', rjcodes_by_locale={})
    with closing(sqlite3.connect(cache / 'cache.db')) as db:
        db.execute('CREATE TABLE workmetadatacache (rjcode TEXT PRIMARY KEY, metadata TEXT)')
        db.execute('INSERT INTO workmetadatacache VALUES (?,?)', (meta['rjcode'], json.dumps(meta)))
        db.commit()

    def execute(path, auto=False, step='convert_audio'):
        events = exchange(exe, profile, [dict(command='run', auto=auto, step=step,
                                              items=[dict(id=0, path=str(path), note='')])])
        rows = [e for e in events if e['kind'] == 'row']
        check(rows and not rows[-1]['failed'] and not events[-1].get('error'), events[-6:])
        return rows[-1]['state']

    work = root / 'RJ123456'
    work.mkdir()
    wav = work / '01.wav'
    with wave.open(str(wav), 'wb') as f:
        f.setparams((1, 2, 44100, 0, 'NONE', ''))
        f.writeframes(bytes(88200))
    file = WAVE(wav)
    file.add_tags()
    file.tags.add(TXXX(desc='Legacy', text='old'))
    file.save()
    data = wav.read_bytes()
    wav.with_suffix('.lrc').write_text('[00:00.00]test\n[00:00.99]\n')
    execute(work, True)
    out = FLAC(wav.with_suffix('.flac'))
    check(not wav.exists() and 'legacy' not in out and out.get('album') == ['Test album']
          and out.get('unsyncedlyrics') == ['test'], dict(out))
    print('Auto FLAC then cached metadata and lyrics OK')
    wav.write_bytes(data)
    check('跳过' in execute(work) and wav.read_bytes() == data, 'existing target')
    check(FLAC(wav.with_suffix('.flac')).get('album') == ['Test album'], 'target changed')
    print('Existing target skipped OK')
    tmp = profile / 'password.txt.tmp'
    tmp.write_bytes(b'unrelated')
    exchange(exe, profile, [dict(command='save_passwords', rows=[])])
    check(tmp.read_bytes() == b'unrelated', 'fixed temporary file reused')

    with tempfile.TemporaryDirectory() as input_root:
        if Path(input_root).drive.lower() == root.drive.lower():
            print('Cross-volume check skipped on same volume')
            return
        for locked in (False, True):
            source = Path(input_root) / ('RJ999991' if locked else 'RJ999992')
            source.mkdir()
            for name in ('a.wav', 'b.wav', 'c.wav'):
                (source / name).write_bytes(data)
            if locked:
                with (source / 'b.wav').open('rb'):
                    state = execute(source, step='archive')
                check('清理未完成' in state and len(list(source.iterdir())) == 3, state)
            else:
                execute(source, step='archive')
                check(not source.exists(), 'source not cleaned')
            dest = profile / 'output' / source.name
            check(all((dest / name).read_bytes() == data for name in ('a.wav', 'b.wav', 'c.wav')), dest)
            print('Cross-volume archive OK, locked =', locked)


if __name__ == '__main__':
    base = Path(__file__).resolve().parent
    with tempfile.TemporaryDirectory(dir=base) as temp:
        run(base / 'dist/chitose-engine/chitose-engine.exe', Path(temp))
