"""Exercise the packaged engine with disposable inputs and profiles only."""
import json
import os
import queue
import threading
import time
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import wave
import zipfile

from smoke_editors import check, exchange


def verify_pause(engine, profile, folder):
    folder.mkdir()
    paths = [folder / f'{i:02}.wav' for i in range(24)]
    for path in paths:
        with wave.open(str(path), 'wb') as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(44100)
            f.writeframes(b'\x01\x00' * 44100)

    messages = queue.Queue()
    with subprocess.Popen([engine], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          creationflags=0x08000000, encoding='utf8',
                          env=dict(os.environ, CHITOSE_GPUI_PROFILE=str(profile))) as proc:
        def reader():
            for line in proc.stdout:
                messages.put(json.loads(line))

        def send(command, request_id, **data):
            proc.stdin.write(json.dumps(dict(command=command, request_id=request_id, **data)) + '\n')
            proc.stdin.flush()

        def until(kind, **expected):
            while True:
                event = messages.get(timeout=15)
                if event['kind'] == kind and all(event.get(k) == v for k, v in expected.items()):
                    return event
                check(event['kind'] != 'error' and not event.get('error'), event)
                check(event['kind'] != 'done' or event['command'] != 'run', event)

        thread = threading.Thread(target=reader, daemon=True)
        thread.start()
        try:
            send('run', 1, step='convert_audio', auto=False,
                 items=[dict(id=0, path=str(folder), note='')])
            until('phase', step='convert_audio')
            deadline = time.monotonic() + 10
            while all(p.exists() for p in paths):
                check(time.monotonic() < deadline, 'first FLAC timed out')
                time.sleep(.005)
            send('pause', 2)
            until('pause_state', state='paused')
            remaining = {p for p in paths if p.exists()}
            check(0 < len(remaining) < len(paths), 'pause missed active conversion')
            time.sleep(.5)
            check(remaining == {p for p in paths if p.exists()}, 'work continued while paused')
            send('resume', 3)
            until('pause_state', state='running')
            check(not until('done', command='run').get('error'), 'run failed')
            check(all(p.with_suffix('.flac').exists() and not p.exists() for p in paths), 'resume failed')
            print(f'Pause/resume OK ({len(remaining)} pending, {len(paths)} completed)')
        finally:
            proc.stdin.close()
            thread.join(15)


def run(engine, root):
    def profile(name, **settings):
        folder = root / name
        folder.mkdir()
        paths = {key: str(folder / key) for key in ('output', 'resource', 'recycle')}
        settings.update(path=paths, logical_deletion=True, auto_next=False)
        (folder / 'config.yaml').write_text(json.dumps(settings), encoding='utf8')
        return folder

    def request(step, path, note=''):
        return dict(command='run', step=step, auto=False, items=[dict(id=0, path=str(path), note=note)])

    def execute(folder, *commands):
        for index, cmd in enumerate(commands, 1):
            cmd['request_id'] = index
        events = exchange(engine, folder, commands)
        done = [e for e in events if e['kind'] == 'done']
        check([e['request_id'] for e in done] == list(range(1, len(commands)+1)), done)
        check(all(not e.get('error') for e in done), done)
        return events

    def check_row(events, failed):
        rows = [e for e in events if e['kind'] == 'row']
        check(rows and rows[-1]['failed'] == failed, rows)

    # File extension alone still suggests a ZIP while Windows denies read access.
    import ctypes
    from ctypes import wintypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                   wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    locked = root / 'locked.zip'
    locked.write_bytes(b'fixture' * 1024)
    handle = kernel.CreateFileW(str(locked), 0x80000000, 0, None, 3, 0, None)
    check(handle != wintypes.HANDLE(-1).value, 'exclusive open failed')
    try:
        events = execute(profile('lock'), request('recognize', locked))
        check(any(e['kind'] == 'recognition' and e['failed'] and e['state'] == '识别失败'
                  for e in events), 'unreadable ZIP reported as recognized')
    finally:
        kernel.CloseHandle(handle)
    print('Exclusive lock recognition failure OK')

    import warnings
    for i, names in enumerate([('a.wav', 'a.wav'), ('Test.wav', 'test.wav'),
                               ('a.wav', 'A.wav', 'a_1.wav')]):
        source = root / f'RJ56000{i}.zip'
        payloads = [bytes([idx + 1]) * (idx + 7) for idx in range(len(names))]
        with zipfile.ZipFile(source, 'w') as archive, warnings.catch_warnings():
            warnings.simplefilter('ignore', UserWarning)
            for name, data in zip(names, payloads):
                archive.writestr(name, data)
        events = execute(profile(f'duplicate-{i}', del_after_unzip=True), request('unzip', source))
        work = root / (source.stem + '_pk')
        check_row(events, False)
        check(sorted(p.read_bytes() for p in work.iterdir()) == sorted(payloads), ('lost member', names))
        check(not source.exists(), ('manifest verification failed', names, [e for e in events if e['kind']=='log']))
    print('Three duplicate ZIP cases OK')

    import io
    valid = io.BytesIO()
    with wave.open(valid, 'wb') as audio_file:
        audio_file.setparams((1, 2, 8000, 0, 'NONE', ''))
        audio_file.writeframes(bytes(16000))
    for i, names in enumerate([['01.mp3', 'FULL.wav', 'cover.jpg'],
                               ['01.mp3', '02.wav'], ['01.mp3', '01.wav'],
                               ['FULL.wav', 'cover.jpg'], ['01.mp3', '01.flac']]):
        source = root / f'RJ57000{i}.zip'
        with zipfile.ZipFile(source, 'w') as archive:
            for name in names:
                archive.writestr(name, valid.getvalue() if name == '01.wav' else b'' if name == '01.flac' else b'fixture')
        events = execute(profile(f'audio-filter-{i}', filter={'rules': {'mp3': True, 'full': True}},
                                 del_after_unzip=True), request('unzip', source))
        work = root / (source.stem + '_pk')
        check_row(events, i == 3)
        if i == 3:
            check(source.exists(), 'removed archive containing last audio')
        else:
            check((work/'01.mp3').exists() == (i != 2), ('MP3 pairing', names))
    print('Per-track MP3 + last audio OK')

    single = root / 'RJ333333'
    single.mkdir()
    for name in ('01.wav', '02_FULL.wav'):
        with wave.open(str(single / name), 'wb') as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(44100)
            f.writeframes(bytes(88200))
    other = single / '02_FULL.wav'
    original = other.read_bytes()
    execute(profile('one-filter', filter={'rules': {'full': True}}),
            request('filter', single / '01.wav'))
    check(other.read_bytes() == original, 'filter changed sibling')
    check_row(execute(profile('one-convert'), request('convert_audio', single / '01.wav')), False)
    check((single / '01.flac').exists() and not (single / '01.wav').exists(), 'single conversion')
    check(other.read_bytes() == original, 'converted sibling')
    broken = other.with_suffix('.flac')
    broken.write_bytes(b'broken')
    check_row(execute(profile('invalid-flac'), request('convert_audio', other)), True)
    check(other.read_bytes() == original and broken.read_bytes() == b'broken', 'corrupt output overwrite')
    print('Single-file scope + damaged FLAC OK')

    for i, body in enumerate(('12:30 -> 13:00 Meeting', 'ok\n2\n00:00:03,000 ~ 00:00:04,000\nbad', 'A --> B', 'ok\n2\n00:00:03,000 -> 00:00:04,000\nbad')):
        srt = root / f'arrows-{i}.srt'
        srt.write_text('1\n00:00:01,000 --> 00:00:02,000\n' + body, encoding='utf8')
        check_row(execute(profile(f'arrows-{i}', subtitle_recycle_source=True),
                          request('convert_lyrics', srt)), bool(i % 2))
        if i % 2:
            check(srt.exists() and not srt.with_suffix('.lrc').exists(), 'missing separator')
        else:
            check(body in srt.with_suffix('.lrc').read_text(encoding='utf8'), 'arrow dropped')
    print('SRT text arrow + merged blocks OK')

    from mutagen.wave import WAVE
    from mutagen.id3 import TRCK, TXXX, APIC
    tagged = root / 'existing.wav'
    with wave.open(str(tagged), 'wb') as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(44100)
        f.writeframes(bytes(88200))
    track = WAVE(tagged)
    track.add_tags()
    track.tags.add(TRCK(text='7'))
    track.tags.add(TXXX(desc='Rating', text='5'))
    track.tags.add(APIC(mime='image/jpeg', data=b'original'))
    track.save()
    stream = Path(str(tagged) + ':review')
    stream.write_bytes(b'extra')
    tagged.with_suffix('.lrc').write_text('[00:00.00]test\n[00:00.99]\n', encoding='utf8')
    check_row(execute(profile('tags', audio_tag={'embed_lyrics': True}), request('tag_audio', tagged)), False)
    tags = WAVE(tagged).tags
    check(str(tags['TRCK']) == '7' and str(tags['TXXX:Rating']) == '5'
          and tags.getall('APIC')[0].data == b'original' and tags.getall('USLT'), 'lost existing tags')
    print('WAV track + rating + artwork + embedded lyrics OK')

    check(stream.read_bytes() == b'extra', 'alternate stream lost')
    from mutagen.flac import FLAC
    execute(profile('tags-flac'), request('convert_audio', tagged))
    converted = FLAC(tagged.with_suffix('.flac'))
    check(converted['tracknumber'] == ['7'] and converted['rating'] == ['5']
          and converted.pictures[0].data == b'original' and converted['unsyncedlyrics'] == ['test']
          and tagged.exists(), 'metadata conversion')
    original = tagged.read_bytes()
    tagged.with_suffix('.lrc').unlink()
    tagged.with_suffix('.srt').write_text('1\n00:00:01,000 --> 00:00:02,000\npartial\n\n2\nbad')
    check_row(execute(profile('bad-tag', audio_tag={'embed_lyrics': True}),
                      request('tag_audio', tagged)), True)
    check(tagged.read_bytes() == original, 'lyric overwritten')
    linked = root / 'linked.wav'
    os.link(tagged, linked)
    linked.with_suffix('.lrc').write_text('[00:00.00]changed\n[00:00.99]\n')
    check_row(execute(profile('link', audio_tag={'embed_lyrics': True}),
                      request('tag_audio', linked)), True)
    check(linked.samefile(tagged) and tagged.read_bytes() == original, 'link split')
    print('FLAC metadata, malformed lyrics, hard links and streams OK')

    scope = profile('scope', filter={'rules': {'full': True}})
    parent = scope / 'output/RJ777777'
    disc = parent / 'disc1'
    disc.mkdir(parents=True)
    for folder in (parent, disc):
        for name in ('track_FULL.wav', '02.wav'):
            (folder / name).write_bytes(valid.getvalue())
    execute(scope, request('filter', disc))
    check((parent / 'track_FULL.wav').exists() and not (disc / 'track_FULL.wav').exists(), 'scope filter')
    execute(scope, request('convert_audio', disc))
    check((parent / '02.wav').exists() and (disc / '02.flac').exists()
          and any((scope / 'recycle').rglob('02.wav')), 'scope recycle')
    source = root / 'RJ654321_FULL.zip'
    with zipfile.ZipFile(source, 'w') as archive:
        archive.writestr('track.wav', valid.getvalue())
    execute(scope, request('filter', source))
    check(source.exists(), 'filtered archive')
    import pyzipper
    source = root / 'RJ888888.zip'
    with pyzipper.AESZipFile(source, 'w', encryption=pyzipper.WZ_AES) as archive:
        archive.setpassword(b'fixture')
        archive.writestr('./track.wav', b'one')
        archive.writestr('disc1//track.wav', b'two')
    check_row(execute(profile('aes-paths', del_after_unzip=True),
                      request('unzip', source, 'fixture')), False)
    output = root / 'RJ888888_pk'
    check((output / 'track.wav').read_bytes() == b'one'
          and (output / 'disc1/track.wav').read_bytes() == b'two', 'AES member paths')
    print('Selected subfolder, recycle, archive filter and AES paths OK')

    audio = root / 'RJ123456'
    audio.mkdir()
    for name, frames in [('01.wav', 44100), ('02.wav', 22050), ('other.wav', 88200)]:
        with wave.open(str(audio / name), 'wb') as f:
            f.setnchannels(1)
            f.setsampwidth(2)
            f.setframerate(44100)
            f.writeframes(b'\x00\x01' * frames)
    flac = engine.parent / '_internal/flac/flac.exe'
    subprocess.run([flac, '-s', '-o', audio / 'other.flac', audio / 'other.wav'], check=True)
    subprocess.run([flac, '-s', '-d', '--force-aiff-format', '-o', audio / '01.aiff',
                    audio / 'other.flac'], check=True)
    for name in ('other.wav', 'other.flac'):
        (audio / name).unlink()
    originals = {path: path.read_bytes() for path in audio.glob('01.*')}
    events = execute(profile('audio'), request('convert_audio', audio))
    check_row(events, True)
    check(all(path.read_bytes() == data for path, data in originals.items()), 'lost source')
    check(not (audio / '01.flac').exists(), 'conflicting FLAC created')
    check(not (audio / '02.wav').exists(), 'normal conversion did not finish')
    subprocess.run([flac, '-s', '-t', audio / '02.flac'], check=True)
    print('FLAC conflict + verified conversion OK')

    for name in ('RJ654321', 'plain'):
        source = root / (name + '.zip')
        with zipfile.ZipFile(source, 'w') as archive:
            archive.writestr('01.mp3', b'unique')
            archive.writestr('01.flac.lrc', b'sidecar')
            archive.writestr('skip_FULL.wav' if name == 'plain' else 'cover.jpg', b'other')
        requests = [request('unzip', source)]
        if name == 'plain':
            requests.insert(0, request('recognize', source, 'RJ888888'))
        events = execute(profile(name+'-profile', filter={'rules': {'mp3': True, 'full': True}},
                                 del_after_unzip=True), *requests)
        check_row(events, False)
        dest = root / (name + '_pk')
        check((dest / '01.mp3').read_bytes() == b'unique', 'MP3 removed')
        if name == 'plain':
            check((dest / 'skip_FULL.wav').exists(), 'stale RJ after note was cleared')
            check(any(e['kind'] == 'recognition' and not e['failed'] for e in events), 'recognition')
    print('MP3 guard + cleared RJ OK')

    subtitle = root / 'partial.srt'
    text = '1\n00:00:01,000 --> 00:00:02,000\nok\n\n2\n00:00:03,000 -> 00:00:04,000\nbad\n'
    subtitle.write_text(text, encoding='utf8')
    events = execute(profile('subtitle', subtitle_recycle_source=True),
                     request('convert_lyrics', subtitle))
    check_row(events, True)
    check(subtitle.read_text(encoding='utf8') == text and not subtitle.with_suffix('.lrc').exists(),
          'partial subtitle was committed')
    print('Partial subtitle rejection OK')

    rows = [dict(password=value, add_date='2025-01-01', hit_count=i, last_hit_date='')
            for i, value in enumerate((' fixture ', 'fixture', 'fixture'))]
    events = execute(profile('passwords'), dict(command='save_passwords', rows=rows),
                     dict(command='load_passwords'))
    check(next(e['rows'] for e in events if e['kind'] == 'passwords') == rows, 'password history')
    print('Password whitespace + history OK')
    verify_pause(engine, profile('pause', audio_convert={'max_workers': 2}), root / 'RJ987654')


if __name__ == '__main__':
    with TemporaryDirectory(prefix='chitose-safety-') as folder:
        run(Path(__file__).resolve().parent / 'dist/chitose-engine/chitose-engine.exe', Path(folder))
