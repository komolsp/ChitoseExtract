"""Exercise the packaged unzip step without running the post-filter workflow."""
import argparse
import hashlib
import os
import json
from pathlib import Path
import subprocess
import tempfile
import zipfile

from smoke_editors import check, exchange, require_success


def verify(engine, folder, kind, *, gui=False):
    profile = folder / 'profile'
    profile.mkdir(parents=True)
    settings = {
        'path': {key: str(folder / key) for key in ('output', 'recycle', 'resource')},
        'auto_next': False,
        'del_after_unzip': kind == 'empty',
        'del_after_reunzip': False,
        'filter': {'rules': {'full': kind != 'disabled'}},
    }
    (profile / 'config.yaml').write_text(json.dumps(settings), encoding='utf-8')
    source = folder / ('RJ123456.7z' if kind == 'nested' else 'RJ123456.zip')
    entries = {'skip_FULL.wav': b'filtered'}
    if kind != 'empty':
        entries.update({'keep one.wav': b'first' * 1024, 'track/keep2.wav': b'second' * 512})
    inner = folder / 'inner.zip' if kind == 'nested' else source
    with zipfile.ZipFile(inner, 'w') as archive:
        for name, data in entries.items():
            archive.writestr(name, data)
    if kind == 'nested':
        hidden = folder / 'hidden.bin'
        padding = b'wrapper' * 40000
        hidden.write_bytes(padding + inner.read_bytes() + padding)
        seven = engine.parent / '_internal/7zip/7z.exe'
        subprocess.run([seven, 'a', '-mhe=on', '-pfixture', source, hidden.name],
                       cwd=folder, check=True, capture_output=True, timeout=30)
        inner.unlink()
        hidden.unlink()
    original = hashlib.sha256(source.read_bytes()).digest()
    request = {'command': 'run', 'step': 'unzip', 'auto': False,
               'items': [{'id': 0, 'path': str(source), 'note': 'fixture' if kind == 'nested' else ''}]}
    if gui:
        result = folder / 'result.json'
        subprocess.run([engine.parent.parent / '千岁解压.exe', '--smoke-result', result, source],
                       env=dict(os.environ, CHITOSE_GPUI_PROFILE=str(profile)),
                       cwd=folder, check=True, timeout=40)
        data = json.loads(result.read_text(encoding='utf-8'))
        check(not data['error'] and not data['status_error'], data)
        check(data['rows'][-1]['state'] == '已解压', data['rows'])
    else:
        events = exchange(engine, profile, [request])
        require_success(events)
        rows = [e for e in events if e['kind'] == 'row']
        check(rows and rows[-1]['failed'] == (kind == 'empty'), (kind, rows))
    check(hashlib.sha256(source.read_bytes()).digest() == original, 'source changed')
    if kind != 'disabled':
        entries.pop('skip_FULL.wav')
    files = list(folder.rglob('*.wav'))
    check(len(files) == len(entries), (kind, files))
    for name, data in entries.items():
        check(any(f.as_posix().endswith('/' + name) and f.read_bytes() == data for f in files), name)
    check(not list(folder.rglob('.pk_attempt_*')), 'staging cleanup')


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--gui', action='store_true', help='Also run one isolated GPUI window')
    args = parser.parse_args()
    exe = Path(__file__).resolve().parent / 'dist/chitose-engine/chitose-engine.exe'
    with tempfile.TemporaryDirectory(prefix='chitose-filter-') as work:
        for scenario in ('enabled', 'disabled', 'nested', 'empty'):
            verify(exe, Path(work) / scenario, scenario)
            print(scenario, 'OK')
        if args.gui:
            verify(exe, Path(work) / 'gui', 'enabled', gui=True)
            print('GPUI OK')
