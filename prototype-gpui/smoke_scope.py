"""Packaged workflow checks. Use synthetic archives and isolated profiles only."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import wave
import zipfile

from smoke_editors import check, exchange


BASE = Path(__file__).resolve().parent
ENGINE = BASE / 'dist/chitose-engine/chitose-engine.exe'
SEVEN = ENGINE.parent / '_internal/7zip/7z.exe'


def request(step, *paths, auto=False, note=''):
    return dict(command='run', step=step, auto=auto, items=[
        dict(id=i, path=str(path), note=note) for i, path in enumerate(paths)])


def execute(profile, *commands):
    events = exchange(ENGINE, profile, commands)
    done = [e for e in events if e['kind'] == 'done']
    check(len(done) == len(commands) and all(not e.get('error') for e in done), done)
    return [e for e in events if e['kind'] == 'row']


def run(root):
    def setup(**settings):
        path = Path(tempfile.mkdtemp(dir=root))
        settings.setdefault('workflow_steps', {'rename': False})
        settings.setdefault('logical_deletion', False)
        settings['path'] = {k: str(path / k) for k in ('output', 'resource', 'recycle')}
        (path / 'config.yaml').write_text(json.dumps(settings), encoding='utf8')
        return path

    def seven(*args):
        subprocess.run([SEVEN, 'a', '-mx=0', *args], cwd=root, capture_output=True,
                       check=True, timeout=30, creationflags=0x08000000)

    def pack(path, name='voice.wav'):
        with zipfile.ZipFile(path, 'w') as z:
            z.write(wav, name)

    wav = root / 'voice.wav'
    with wave.open(str(wav), 'wb') as out:
        out.setparams((1, 2, 44100, 0, 'NONE', ''))
        out.writeframes(bytes(range(256)) * 512)
    for where in ('same', 'suffix', 'library', 'disc'):
        profile = setup()
        folder = {'library': profile / 'output', 'disc': profile / 'output/RJ123456/disc'}.get(where, profile)
        side = {'same': folder / 'RJ123456', 'suffix': folder / 'RJ123456_pk'}.get(where, folder)
        side.mkdir(parents=True, exist_ok=True)
        pack(side / 'spare.zip', 'foreign.wav')
        shutil.copyfile(wav, side / 'private_FULL.wav')
        if where == 'disc':
            sibling = folder.parent / 'other'
            sibling.mkdir()
            shutil.copyfile(wav, sibling / 'other_FULL.wav')
        source = folder / 'RJ123456.zip'
        pack(source)
        rows = execute(profile, request('unzip', source, auto=True))
        check(not rows[-1]['failed'], rows[-1])
        check((side / 'spare.zip').exists() and (side / 'private_FULL.wav').exists(), where)
        check(not list(profile.rglob('foreign.wav')), where)
        check([f.read_bytes() for f in profile.rglob('voice.wav')] == [wav.read_bytes()], where)
        if where == 'disc':
            check((sibling / 'other_FULL.wav').exists(), 'sibling work changed')
    print('Fresh queue, pre-existing work, library root and disc isolation OK')

    profile = setup(del_after_unzip=True)
    source = profile / 'RJ123457.zip'
    pack(source)
    rows = execute(profile, *(request(step, source) for step in ('unzip', 'archive', 'filter', 'convert_audio')))
    check(not source.exists() and (profile / 'output/RJ123457/voice.flac').exists(), rows)
    check(len(list(profile.rglob('*.flac'))) == 1, 'replayed earlier steps')
    print('Manual steps after source archive was deleted OK')

    profile = setup()
    one, two = (profile / name for name in ('RJ100001.zip', 'RJ100002.zip'))
    pack(one, 'first.wav')
    pack(two, 'second.wav')
    rows = execute(profile, request('unzip', one), request('unzip', one, two),
                   request('archive', one, two), request('convert_audio', one, two))
    check(not any(e['failed'] for e in rows), rows)
    check(sorted(f.name for f in profile.rglob('*.flac')) == ['first.flac', 'second.flac']
          and not list(profile.rglob('*.wav')), 'duplicate extraction or dropped continuation')
    print('Adding a second row and resuming both without replay OK')

    profile = setup()
    locked = profile / 'RJ123456_FULL.txt'
    locked.write_bytes(b'data')
    work = profile / 'RJ123457'
    work.mkdir()
    shutil.copyfile(wav, work / '01.wav')
    shutil.copyfile(wav, work / 'FULL.wav')
    with locked.open('rb'):
        rows = execute(profile, request('filter', locked, work))
    check(any(row['id'] == 0 and row['failed'] for row in rows), 'missing failure')
    check(locked.exists() and not (work / 'FULL.wav').exists(), 'batch interrupted')
    (work / '01.wav').unlink()
    rows = execute(profile, request('convert_audio', work))
    check('跳过' in rows[-1]['state'], rows[-1])
    print('Per-file failure isolation and zero conversion candidates OK')

    profile = setup(filter={'rules': {'mp3': True}})
    album = profile / 'RJ123459'
    album.mkdir()
    for folder in ('01_WAV', '02_MP3', '03_MP3', '04_MP3'):
        (album / folder).mkdir()
    shutil.copyfile(wav, album / '01_WAV/01.wav')
    for sub in ('02_MP3', '03_MP3'):
        (album / sub / '01.mp3').write_bytes(sub.encode())
    shutil.copyfile(wav, album / '02.wav')
    shutil.copyfile(wav, album / '04_MP3/02.wav')
    (album / '04_MP3/02.lrc').write_text('[00:00.00]ok')
    (album / '03.lrc').write_text('[00:00.00]original')
    shutil.copyfile(wav, album / '04_MP3/03.wav')
    (album / '04_MP3/03.srt').write_text('1\n00:00:00,000 --> 00:00:00,500\nnew')
    for _ in range(2):
        rows = execute(profile, request('filter', album))
        check(not rows[-1]['failed'], rows[-1])
    for sub in ('02_MP3', '03_MP3'):
        check((album / sub / '01.mp3').read_bytes() == sub.encode(), 'ambiguous MP3 lost')
    check((album / '02_1.wav').exists() and (album / '02_1.lrc').exists(), 'paired move')
    check((album / '03_1.wav').exists() and (album / '03_1.srt').exists()
          and (album / '03.lrc').read_text() == '[00:00.00]original', 'cross-format collision')
    print('Repeated filtering preserves ambiguous tracks and aligned lyrics OK')

    profile = setup(del_after_unzip=True)
    source = profile / 'RJ123450.zip'
    with zipfile.ZipFile(source, 'w') as z:
        z.write(wav, 'FULL.wav')
        z.writestr('empty.mp3', b'')
    rows = execute(profile, request('unzip', source))
    check(rows[-1]['failed'] and source.exists(), 'empty file counted as a survivor')
    print('Last non-empty track guard OK')

    if root.drive.lower() != BASE.drive.lower():
        with tempfile.TemporaryDirectory(dir=BASE) as target:
            profile = setup()
            settings = json.loads((profile / 'config.yaml').read_text())
            settings['path']['output'] = target
            (profile / 'config.yaml').write_text(json.dumps(settings))
            source = profile / 'RJ123451'
            source.mkdir()
            for n in ('a.wav', 'b.wav', 'c.wav'):
                shutil.copyfile(wav, source / n)
            with (source / 'b.wav').open('rb'):
                rows = execute(profile, request('archive', source, auto=True))
            check('清理未完成' in rows[-1]['state'] and '过滤' in rows[-1]['state'], rows[-1])
            check(len(list(source.glob('*.wav'))) == 3 and len(list(Path(target).rglob('*.wav'))) == 3,
                  'partial cleanup of locked group')
            print('Cross-volume warning survives auto-filter OK')

    pack(root / 'inner.zip', 'nested.wav')
    for solid in ('on', 'off'):
        profile = setup(del_after_unzip=True)
        source = profile / 'RJ123458.7z'
        seven('-ms=' + solid, '-mhe=on', '-pfixture', source, 'inner.zip', 'voice.wav')
        data = bytearray(source.read_bytes())
        data[-5000] ^= 1
        source.write_bytes(data)
        rows = execute(profile, request('unzip', source, auto=True, note='fixture'))
        check(rows[-1]['failed'] and source.read_bytes() == data, rows[-1])
        check(not (profile / 'output').exists() or not list((profile / 'output').iterdir()), 'published corruption')
        check(not list(profile.rglob('nested.wav')), 'processed partial output')
    print('CRC failures, solid and non-solid, source retained OK')

    profile = setup(del_after_unzip=True)
    seven('-v32k', '-mhe=on', '-pfixture', profile / 'RJ111111.7z', 'voice.wav')
    seven('-v32k', profile / 'RJ222222.7z', 'voice.wav')
    other = {f: f.read_bytes() for f in profile.glob('RJ222222.*')}
    source = profile / 'RJ111111.7z.001'
    with subprocess.Popen([ENGINE], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          encoding='utf8', creationflags=0x08000000,
                          env=dict(os.environ, CHITOSE_GPUI_PROFILE=str(profile))) as engine:
        def attempt(note):
            engine.stdin.write(json.dumps(request('unzip', source, note=note)) + '\n')
            engine.stdin.flush()
            last = None
            for line in engine.stdout:
                event = json.loads(line)
                if event['kind'] == 'row':
                    last = event
                if event['kind'] == 'done':
                    check(last and not event.get('error'), event)
                    return last['failed']
            raise AssertionError('Engine stopped')

        check(attempt('wrong'), 'unexpected first attempt')
        moved = list(profile.glob('RJ111111.*'))
        for part in moved:
            part.rename(root / part.name)
        check(attempt('fixture'), 'accepted foreign group')
        check(other and all(f.read_bytes() == data for f, data in other.items()), 'wrong source removed')
        for part in moved:
            (root / part.name).rename(part)
        check(not attempt('fixture'), 'retry after restoring group failed')
        check([f.read_bytes() for f in profile.rglob('voice.wav')] == [wav.read_bytes()], 'retry content')
    print('Missing group rejected and correct volumes retried OK')


if __name__ == '__main__':
    with tempfile.TemporaryDirectory(prefix='gpui-scope-') as temp:
        run(Path(temp))
