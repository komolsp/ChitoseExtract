"""Offline checks against the packaged engine using only synthetic data."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from smoke_editors import check, exchange, require_success
from smoke_scope import ENGINE, request


def verify(root):
    profile = root / 'profile'
    profile.mkdir()
    work = root / 'work'
    work.mkdir()
    config = dict(path={k: str(profile / k) for k in ('output', 'resource', 'recycle')},
                  subtitle_recycle_source=True, logical_deletion=True)
    settings = profile / 'config.yaml'
    settings.write_text(json.dumps(config), encoding='utf8')
    library = profile / 'password.txt'
    original = '中文'.encode('gbk')
    library.write_bytes(original)
    events = exchange(ENGINE, profile, [dict(command='load_passwords'), dict(command='save_passwords', rows=[])])
    check(any(e.get('error') and '编码' in e['error'] for e in events), 'ambiguous save')
    check(library.read_bytes() == original, 'ambiguous data changed')
    raw = ' 密码 \t2026-01-01\t3\t2026-01-02\n'.encode('utf16')
    library.write_bytes(raw)
    events = exchange(ENGINE, profile, [dict(command='load_passwords')])
    rows = next(e['rows'] for e in events if e['kind'] == 'passwords')
    check(rows[0]['password'] == ' 密码 ' and rows[0]['hit_count'] == 3, 'metadata')
    require_success(exchange(ENGINE, profile, [dict(command='save_passwords', rows=rows)]))
    check(any(f.read_bytes() == raw for f in profile.glob('*.bak')), 'original missing')
    check(library.read_text(encoding='utf8') == raw.decode('utf16'), 'migration')
    first = '1\n00:00:01,000 --> 00:00:02,001\n&copycat\n'
    (work / 'good.srt').write_text(first + '\n2\n00:00:02,004 --> 00:00:03,000\n12:30.00 and 14:00.00')
    bad = work / 'bad.srt'
    bad.write_text(first + '2\n00:00:04,000 -> 00:00:05,000\nbroken')
    before = bad.read_bytes()
    events = exchange(ENGINE, profile, [request('convert_lyrics', work)])
    check(any(e['kind'] == 'row' and e.get('failed') for e in events), 'missing failure status')
    check((work / 'good.lrc').read_text(encoding='utf8') ==
          '[00:01.00]&copycat\n[00:02.00]12:30.00 and 14:00.00\n[00:03.00]\n', 'timestamp/text')
    check(bad.read_bytes() == before and not bad.with_suffix('.lrc').exists(), 'broken caption')
    settings.write_text(json.dumps(dict(config, lyrics_target='srt')), encoding='utf8')
    vtt = work / 'literal.vtt'
    vtt.write_text('WEBVTT\n\n00:01.000 --> 00:02.000\n&lt;i&gt;sample&lt;/i&gt;')
    require_success(exchange(ENGINE, profile, [request('convert_lyrics', vtt)]))
    check('&lt;i&gt;sample&lt;/i&gt;' in vtt.with_suffix('.srt').read_text(encoding='utf8'), 'literal tags')


if __name__ == '__main__':
    with TemporaryDirectory() as folder:
        verify(Path(folder))
        print('PACKAGED_CONVERSION_SAFETY_OK')
