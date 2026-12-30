"""Offline packed-engine test, including real Windows junctions."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import shutil
import sys
import tempfile

from smoke_editors import exchange, require_success


def run(exe, root):
    profile = root / 'profile'
    cache = profile / 'dlrenamer'
    cache.mkdir(parents=True)
    library = profile / 'output'
    cfg = dict(path={key: str(profile/key) for key in ('output', 'resource', 'recycle')},
               workflow_steps={'filter': False, 'rename': True},
               renamer={'scraper_locale': 'ja_jp', 'scraper_http_proxy': 'http://127.0.0.1:1',
                        'renamer_make_folder_icon': False, 'renamer_template': '[rjcode] work_name'})
    (profile / 'config.yaml').write_text(json.dumps(cfg), encoding='utf8')
    meta = dict(rjcode='RJ123456', work_name='作品', maker_name='社团', maker_id='RG12345',
                series_name='', tags=[], cvs=['甲', '乙', '丙'], release_date='2025-01-01',
                age_category='GEN', metadata_schema_version=100, scraper_locale='ja_jp', rjcodes_by_locale={})
    with closing(sqlite3.connect(cache / 'cache.db')) as db:
        db.execute('CREATE TABLE workmetadatacache (rjcode TEXT PRIMARY KEY, metadata TEXT)')
        db.execute('INSERT INTO workmetadatacache VALUES (?,?)', (meta['rjcode'], json.dumps(meta)))
        db.commit()

    legacy = library / '旧分类'
    legacy.mkdir(parents=True)
    marker = legacy / '.chitose-category'
    marker.touch()
    old_index = library/'.chitose-links.sqlite3'
    old_group = library/'原社团'
    old_group.mkdir()
    info = old_group.lstat()
    with closing(sqlite3.connect(old_index)) as db, db:
        db.execute('CREATE TABLE categories(identity TEXT PRIMARY KEY, name TEXT NOT NULL)')
        db.execute('CREATE TABLE links(owner TEXT, alias TEXT PRIMARY KEY, target TEXT, identity TEXT)')
        db.execute('INSERT INTO categories VALUES (?,?)',
                   (f'{info.st_dev}:{info.st_ino}:{info.st_birthtime_ns}', old_group.name))
    quick = exchange(exe, profile, [
        dict(command='set_archive_option', key='archive_group', value='cv'),
        dict(command='set_archive_option', key='archive_multi_cv', value='combined'),
    ])
    require_success(quick)
    assert not marker.exists(), quick
    assert not old_index.exists(), quick
    store = exe.parent.parent/'.chitose-library.sqlite3'
    assert store.is_file()
    with closing(sqlite3.connect(store)) as db:
        assert set(db.execute('SELECT name FROM categories')) == {('旧分类',), ('原社团',)}
    print('PACKAGED_CATEGORY_MIGRATION_OK')
    saved = exchange(exe, profile, [dict(command='load_settings'), dict(command='inspect')])
    require_success(saved)
    fields = next(e['data']['fields'] for e in saved if e['kind'] == 'settings')
    archive = {f['key']: f['value'] for f in fields if f['section'] == '归档'}
    assert archive == {'archive_group': 'cv', 'archive_multi_cv': 'combined'}
    assert next(f['section'] for f in fields if f['key'] == 'workflow_steps.archive') == '工作流'
    state = next(e for e in saved if e['kind'] == 'profile')
    assert all(state[key] == value for key, value in archive.items())
    print('PACKAGED_ARCHIVE_QUICK_SETTINGS_OK')

    def execute(paths, mode, auto=False):
        events = exchange(exe, profile, [
            dict(command='save_settings', values=dict(archive_group=mode, archive_multi_cv='junction'),
                 template=None),
            dict(command='load_settings'),
            dict(command='run', auto=auto, step='archive',
                 items=[dict(id=i, path=str(p), note='') for i, p in enumerate(paths)])])
        require_success(events)
        fields = next(e['data']['fields'] for e in events if e['kind'] == 'settings')
        assert next(f['value'] for f in fields if f['key'] == 'archive_group') == mode
        return [e for e in events if e['kind'] in ('log', 'row')]

    work = root/'download'/'RJ123456'
    work.mkdir(parents=True)
    (work/'track.wav').write_bytes(b'unique audio')
    events = execute([work], 'cv', True)
    primary, second, third = [library/cv/'[RJ123456] 作品' for cv in '甲乙丙']
    assert primary.is_dir() and not os.path.isjunction(primary), events
    assert all(os.path.isjunction(p) and p.samefile(primary) for p in (second, third)), events
    assert not any((p.parent/'.chitose-category').exists() for p in [primary, second, third])
    from PIL import Image
    import win32file
    from win32com.shell import shell, shellcon
    icon = '@folder-icon-RJ123456.ico'
    Image.new('RGB', (256, 256), 'red').save(primary/icon)
    (primary/'desktop.ini').write_text(f'[.ShellClassInfo]\nIconResource={icon},0\n', encoding='utf-16')
    win32file.SetFileAttributes(str(primary/'desktop.ini'), 6)
    win32file.SetFileAttributes(str(primary), 1)
    before_attrs = primary.lstat().st_file_attributes
    os.rmdir(third)
    events = execute([second, primary], 'cv')
    assert third.samefile(primary) and any(e.get('failed') and e.get('id') == 0 for e in events), events
    for alias in (second, third):
        location = shell.SHGetFileInfo(str(alias), 0, shellcon.SHGFI_ICONLOCATION)[1][3]
        assert Path(location).samefile(primary/icon), (location, events)
    assert primary.lstat().st_file_attributes == before_attrs
    print('PACKAGED_EXISTING_AND_NEW_JUNCTION_ICONS_OK')
    for folder, code in [(legacy, 'RJ234567'), (old_group, 'RJ345678'), (legacy, 'RJ456789')]:
        (folder/code).mkdir()
        (folder/code/'track.wav').write_bytes(b'keep')
    (old_group/'封面').mkdir()
    (old_group/'封面'/'RJ123456.jpg').touch()
    before = primary.stat()
    events = execute([legacy, old_group, primary.parent, second.parent, primary], 'none')
    rows = {e['id']: e for e in events if e['kind'] == 'row'}
    assert all(i in rows and not rows[i]['failed'] for i in range(5)), rows
    assert all(code in rows[0]['detail'] for code in ('RJ234567', 'RJ456789')), rows
    assert 'RJ345678' in rows[1]['detail'] and '封面' not in rows[1]['detail'], rows
    assert 'RJ123456' in rows[2]['detail'] and rows[3]['state'] == rows[4]['state'] == '已跳过', rows
    assert (old_group/'封面').is_dir()
    print('PACKAGED_MULTI_CATEGORY_SELECTION_OK')
    flat = library/primary.name
    assert os.path.samestat(before, flat.stat()) and (flat/'track.wav').read_bytes() == b'unique audio'
    assert not any(os.path.lexists(p) for p in (primary, second, third))
    assert all((library/code/'track.wav').read_bytes() == b'keep' for code in ('RJ234567', 'RJ345678', 'RJ456789'))
    with closing(sqlite3.connect(store)) as db:
        assert db.execute('SELECT count(*) FROM links').fetchone() == (0,)
    print('PACKAGED_RETURN_TO_ROOT_OK')
    events = execute([flat], 'maker')
    assert (library/'社团'/primary.name/'track.wav').read_bytes() == b'unique audio', events
    assert not any(os.path.lexists(p) for p in (primary, second, third)), events
    events = execute([library/'社团'], 'none')
    assert os.path.samestat(before, flat.stat()) and (flat/'track.wav').read_bytes() == b'unique audio'
    print('PACKAGED_CV_GROUPS_OK')

    second.mkdir()
    (second/'keep').write_bytes(b'keep')
    events = execute([flat], 'cv')
    alternative = second.with_name(second.name + '（联接）')
    assert alternative.is_junction() and alternative.samefile(primary), events
    row = [e for e in events if e['kind']=='row'][-1]
    assert not row['failed'] and '联接已改名' in row['state'] and str(alternative) in row['detail'], events
    execute([primary], 'none')
    assert not os.path.lexists(alternative) and (second/'keep').read_bytes()==b'keep'
    third.parent.rename(library/'原丙')
    third.parent.write_bytes(b'blocked')
    events = execute([flat], 'cv', True)
    row = [e for e in events if e['kind']=='row'][-1]
    assert row['failed'] and '联接失败' in row['state'] and str(third) in row['detail'], events
    assert alternative.samefile(primary) and third.parent.read_bytes()==b'blocked'
    assert (primary/'track.wav').read_bytes()==b'unique audio'
    third.parent.rename(library/'blocked-file')
    events = execute([primary], 'cv')
    assert not [e for e in events if e['kind']=='row'][-1]['failed'] and third.samefile(primary), events
    print('PACKAGED_LINK_CONFLICT_FAILURE_RETRY_OK')


if __name__ == '__main__':
    base = Path(__file__).resolve().parent
    exe = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else base/'dist/chitose-engine/chitose-engine.exe'
    with tempfile.TemporaryDirectory() as temp:
        # Never add test libraries to the user's live database.
        engine = Path(temp)/'app'/'chitose-engine'
        shutil.copytree(exe.parent, engine)
        run(engine/exe.name, Path(temp))
