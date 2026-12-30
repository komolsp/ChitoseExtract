"""Explicit library boundaries and Windows CV junction ownership."""
from contextlib import closing
from functools import lru_cache
import stat
import sys
import logging
import os
from pathlib import Path
import re
import sqlite3

import file_safety

MARKER = '.chitose-category'
LEGACY_INDEX = '.chitose-links.sqlite3'
INDEX = '.chitose-library.sqlite3'
# The onedir backend is one directory below the desktop executable.
STORE = ((Path(sys.executable).parent.parent if getattr(sys, 'frozen', False)
          else Path(__file__).resolve().parent / 'prototype-gpui') / INDEX)
PROFILE = None
MANAGEMENT_FILES = (MARKER, LEGACY_INDEX, INDEX)

log = logging.getLogger(__name__)


def _hide_metadata(path):
    if os.name == 'nt':
        import ctypes
        if not ctypes.windll.kernel32.SetFileAttributesW(str(path), 2):
            log.warning("无法隐藏分类管理文件：%s", path)


def _expect_index():
    # Only a presence flag in the existing profile. Never infer an empty
    # library after the user moves the program without its database.
    if PROFILE is not None:
        flag = PROFILE / 'library-index.required'
        file_safety.require_plain(flag)
        if not flag.exists():
            flag.touch(exist_ok=False)


def _index_exists():
    if os.path.lexists(STORE):
        return True
    if PROFILE is not None and (PROFILE / 'library-index.required').exists():
        raise OSError(f'分类数据库缺失，请恢复后再操作：{STORE}')
    return False


@lru_cache(maxsize=4)
def _category_ids(path, version):
    _check_index(path)
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        return frozenset(db.execute('SELECT library,identity FROM categories'))


def _registered(folder):
    if not folder.is_dir() or file_safety.is_link(folder) or not _index_exists():
        return False
    info = STORE.lstat()
    try:
        version = (info.st_ino, info.st_mtime_ns, info.st_size)
        identities = _category_ids(STORE, version)
    except sqlite3.Error as exc:
        raise OSError(f'分类数据库无法读取，已停止目录操作：{STORE}') from exc
    return (_identity(folder.parent), _identity(folder)) in identities


def is_category(path):
    folder = Path(path).absolute()
    if file_safety.is_link(folder):
        return False
    if os.path.lexists(folder / MARKER):
        return True
    if folder.is_dir() and os.path.lexists(folder.parent / LEGACY_INDEX):
        raise OSError(f'旧分类数据库尚未完成迁移：{folder.parent}')
    return _registered(folder)


def _register(root, entries):
    library = _identity(root)
    with closing(_database(root)) as db, db:
        db.executemany('INSERT INTO categories(library,identity,name) VALUES (?,?,?) '
                       'ON CONFLICT(library,identity) DO UPDATE SET name=excluded.name',
                       [(library, identity, name) for identity, name in entries])
    _category_ids.cache_clear()
    _expect_index()


def _plain_marker(marker):
    info = marker.lstat()
    if (not stat.S_ISREG(info.st_mode) or file_safety.is_link(marker)
            or info.st_size or info.st_nlink != 1):
        return False
    if os.name == 'nt':
        import win32file
        return win32file.FindStreams(str(marker)) == [(0, '::$DATA')]
    return True


def _retire_marker(folder, identity, marker_id):
    file_safety.require_plain(folder)
    marker = folder / MARKER
    if _identity(folder) != identity or not _registered(folder):
        raise OSError('分类身份或数据库登记已变化')
    if os.name == 'nt':
        import win32file as win
        # Open the reparse point itself with DELETE | FILE_READ_ATTRIBUTES.
        # Deny concurrent writes and replacements, delete only this handle.
        handle = win.CreateFile(str(marker), 0x10000 | 0x80, win.FILE_SHARE_READ, None,
                                win.OPEN_EXISTING, 0x00200000, None)
        try:
            if _identity(marker) != marker_id or not _plain_marker(marker):
                raise OSError('旧标记已被替换或包含数据')
            win.SetFileInformationByHandle(handle, win.FileDispositionInfo, True)
        finally:
            handle.Close()
    elif _identity(marker) == marker_id and _plain_marker(marker):
        marker.unlink()
    else:
        raise OSError('旧标记已被替换或包含数据')


def migrate(root, logger=None):
    """Only inspect direct, physical children. Commit and reopen before cleanup."""
    logger = logger or log
    root = Path(root).absolute()
    if not root.is_dir():
        return 0
    file_safety.require_plain(root)
    _import_index(root, logger)
    if _index_exists():
        with closing(_database(root)) as db:
            if db.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise OSError('分类数据库损坏，已停止目录操作')
        _expect_index()
    pending = []
    with os.scandir(root) as items:
        for item in items:
            if not item.is_dir(follow_symlinks=False):
                continue
            folder = Path(item.path)
            marker = folder / MARKER
            try:
                if file_safety.is_link(folder) or not os.path.lexists(marker):
                    continue
                if not _plain_marker(marker):
                    logger.warning('保留异常分类标记：%s', marker)
                    continue
                pending.append((folder, _identity(folder), _identity(marker)))
            except Exception as exc:
                logger.warning('保留无法验证的分类标记 %s：%s', marker, exc)
    if not pending:
        return 0
    _register(root, [(identity, folder.name) for folder, identity, _ in pending])
    removed = 0
    for folder, identity, marker_id in pending:
        try:
            _retire_marker(folder, identity, marker_id)
            removed += 1
        except Exception as exc:
            logger.warning('保留旧分类标记 %s，稍后重试：%s', folder, exc)
    logger.info('已迁移 %d 个分类目录，清理 %d 个旧标记', len(pending), removed)
    return removed


def selected_works(root, path):
    """None means ordinary input. Only expand registered, direct categories."""
    import file_ops
    root, path = Path(root).absolute(), Path(path).absolute()
    if path.parent != root or not path.is_dir():
        return None
    file_safety.require_plain(path)
    if os.path.lexists(root / LEGACY_INDEX):
        raise OSError(f'分类索引尚未完成迁移：{root}')
    if not _registered(path):
        return None
    works = []
    for child in sorted(path.iterdir()):
        if file_safety.is_link(child) or not child.is_dir() or is_category(child):
            continue
        # A side folder without an explicit work identifier must not be moved
        # to the resource library just because its parent was selected.
        if (file_ops.has_prefixed_rj_in_text(child.name)
                or file_ops.find_rj_from_folder_icon(str(child))
                or (file_ops.count_audio_files_in_directory(str(child)) > 0
                    and file_ops.find_rj_candidates_for_folder(str(child), allow_bare=False))):
            works.append(str(child))
    return works


def work_folders(root):
    """Enumerate one level deeper only for marked containers. Never follow aliases."""
    file_safety.require_plain(root)
    for item in Path(root).iterdir():
        if file_safety.is_link(item) or not item.is_dir():
            continue
        if is_category(item):
            for work in item.iterdir():
                if not file_safety.is_link(work) and work.is_dir() and not is_category(work):
                    yield work
        else:
            yield item


def _name(value, fullwidth=True):
    if not isinstance(value, str):
        return ''
    value = re.sub(r'[\x00-\x1f]', '', value).strip().rstrip(' .')
    illegal = '\\/:*?"<>|'
    value = value.translate(str.maketrans(illegal, '＼／：＊？＂＜＞｜') if fullwidth
                            else str.maketrans('', '', illegal))
    value = value.strip().rstrip(' .')
    if not value or value.lower() in MANAGEMENT_FILES or Path(value).is_reserved():
        return ''
    return value


def groups(metadata, mode, policy, fullwidth=True):
    if mode == 'maker':
        return [_name(metadata.get('maker_name'), fullwidth) or '未分类']
    names = {}
    cvs = metadata.get('cvs')
    for raw in cvs if isinstance(cvs, (list, tuple)) else ():
        name = _name(raw, fullwidth)
        if name:
            names.setdefault(os.path.normcase(name), name)
    values = list(names.values()) or ['未分类']
    if len(values) > 1:
        if policy == 'multiple':
            return ['多人作品']
        if policy == 'combined':
            joined = '、'.join(values)
            return [joined if len(joined.encode('utf-16-le')) <= 510 else '多人作品']
        if policy == 'first':
            return values[:1]
    return values


def category(conf, name):
    if not name or _name(name) != name:
        raise ValueError(f'分类名称无效：{name}')
    folder = Path(conf.output_path).absolute() / name
    file_safety.require_plain(folder)
    for key in ('resource_path', 'recycle_path'):
        special = getattr(conf, key, None)
        if special and (Path(special).is_relative_to(folder) or folder.is_relative_to(special)):
            raise OSError(f'分类目录与资源库或回收站冲突：{folder}')
    folder.mkdir(parents=True, exist_ok=True)
    file_safety.require_plain(folder)
    if not is_category(folder):
        # Do not silently convert an existing work, even if its name matches a CV.
        import file_ops
        if file_ops.has_prefixed_rj_in_text(folder.name) and any(folder.iterdir()):
            raise OSError(f'分类名称与现有作品冲突：{folder}')
        for child in folder.iterdir():
            if (file_safety.is_link(child) or not child.is_dir() or is_category(child)
                    or not file_ops.has_prefixed_rj_in_text(child.name)):
                raise OSError(f'无法确认已有文件夹是分类目录，保留原状：{folder}')
        _register(folder.parent, [(_identity(folder), folder.name)])
    if not _registered(folder):
        raise OSError(f'分类目录未通过数据库核验：{folder}')
    return folder


def _identity(path):
    info = os.lstat(path)
    if not info.st_ino:
        raise OSError(f'无法确认目录身份：{path}')
    return f'{info.st_dev}:{info.st_ino}:{getattr(info, "st_birthtime_ns", 0)}'


def _check_index(path):
    for suffix in ('', '-journal', '-wal', '-shm'):
        candidate = str(path) + suffix
        file_safety.require_plain(candidate)
        if os.path.exists(candidate) and os.lstat(candidate).st_nlink != 1:
            raise OSError(f'联接索引存在硬链接，停止维护：{candidate}')


def _database(root):
    path = STORE
    _check_index(path)
    create = not _index_exists()
    db = sqlite3.connect(path)
    try:
        if create:
            with db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS links (library TEXT, owner TEXT, alias TEXT, '
                           'target TEXT, identity TEXT, PRIMARY KEY(library,alias))')
                db.execute('CREATE TABLE IF NOT EXISTS categories (library TEXT, identity TEXT, '
                           'name TEXT NOT NULL, PRIMARY KEY(library,identity))')
            _hide_metadata(path)
        db.execute('SELECT library,owner,alias,target,identity FROM links LIMIT 0')
        db.execute('SELECT library,identity,name FROM categories LIMIT 0')
        return db
    except Exception:
        db.close()
        raise


def _legacy_signature(old):
    _check_index(old)
    info = old.lstat()
    if (not stat.S_ISREG(info.st_mode) or not info.st_size or
            any(os.path.lexists(str(old) + s) for s in ('-journal', '-wal', '-shm'))):
        raise OSError(f'旧数据库正在使用或不是普通数据库：{old}')
    if os.name == 'nt':
        import win32file
        if win32file.FindStreams(str(old)) != [(info.st_size, '::$DATA')]:
            raise OSError(f'旧数据库有附加数据流，保留原文件：{old}')
    return (_identity(old), info.st_size, info.st_mtime_ns)


def _import_index(root, logger):
    old = root / LEGACY_INDEX
    if not os.path.lexists(old):
        return
    signature = _legacy_signature(old)
    library = _identity(root)
    with closing(sqlite3.connect(old.as_uri() + '?mode=ro', uri=True)) as src:
        schema = dict(src.execute("SELECT name,type FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'"))
        if schema not in ({'links': 'table'}, {'links': 'table', 'categories': 'table'}):
            raise OSError('无法确认旧分类数据库的表结构，已保留原文件')
        for table, expected in [('links', ['owner', 'alias', 'target', 'identity']),
                                ('categories', ['identity', 'name'])]:
            if table in schema and [r[1] for r in src.execute(f'PRAGMA table_info({table})')] != expected:
                raise OSError(f'旧分类表字段异常：{table}')
        if src.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise OSError('旧分类数据库完整性检查失败')
        cats = set(src.execute('SELECT identity,name FROM categories')) if 'categories' in schema else set()
        links = set(src.execute('SELECT owner,alias,target,identity FROM links'))
    with closing(_database(root)) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.executemany('INSERT OR IGNORE INTO categories VALUES (?,?,?)', [(library, *r) for r in cats])
        db.executemany('INSERT OR IGNORE INTO links VALUES (?,?,?,?,?)', [(library, *r) for r in links])
    _category_ids.cache_clear()
    with closing(sqlite3.connect(STORE.as_uri() + '?mode=ro', uri=True)) as check:
        if (check.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
                or not cats.issubset(check.execute('SELECT identity,name FROM categories WHERE library=?', (library,)))
                or not links.issubset(check.execute('SELECT owner,alias,target,identity FROM links WHERE library=?', (library,)))):
            raise OSError('迁移核验失败或已有冲突，保留旧数据库')
    _expect_index()
    if os.name == 'nt':
        import win32file as win
        handle = win.CreateFile(str(old), 0x10000 | 0x80, win.FILE_SHARE_READ, None,
                                win.OPEN_EXISTING, 0x00200000, None)
        try:
            if _legacy_signature(old) != signature or _identity(root) != library:
                raise OSError('迁移期间旧数据库发生变化')
            win.SetFileInformationByHandle(handle, win.FileDispositionInfo, True)
        finally:
            handle.Close()
    elif _legacy_signature(old) == signature and _identity(root) == library:
        old.unlink()
    logger.info('迁移完成：%d 个分类、%d 个目录联接，已核验并清理旧数据库', len(cats), len(links))


def _points_to(link, target):
    if not os.path.isjunction(link):
        return False
    actual = os.readlink(link).removeprefix('\\\\?\\')
    return Path(actual) == Path(target)


def _refresh_alias_icon(link, work, identity, logger):
    """Enable desktop.ini on the junction itself, leaving target attributes intact."""
    if os.name != 'nt':
        return
    try:
        import ctypes
        import win32file as win
        file_safety.require_plain(link.parent)
        file_safety.require_plain(work)
        ini = work / 'desktop.ini'
        if not ini.is_file() or file_safety.is_link(ini):
            return
        if _identity(link) != identity or not _points_to(link, work):
            raise OSError('联接身份或目标已改变')
        if not link.lstat().st_file_attributes & stat.FILE_ATTRIBUTE_SYSTEM:
            # OPEN_REPARSE_POINT | BACKUP_SEMANTICS. Do not follow the junction,
            # round its creation timestamp, or set READONLY (blocks rmdir).
            handle = win.CreateFile(str(link), 0x180, win.FILE_SHARE_READ, None,
                                    win.OPEN_EXISTING, 0x02200000, None)
            try:
                if _identity(link) != identity or not _points_to(link, work):
                    raise OSError('联接已被替换')
                attrs = link.lstat().st_file_attributes | stat.FILE_ATTRIBUTE_SYSTEM
                class BasicInfo(ctypes.Structure):
                    _fields_ = [('times', ctypes.c_int64 * 4), ('attributes', ctypes.c_uint32)]
                info = BasicInfo(attributes=attrs)
                kernel = ctypes.WinDLL('kernel32', use_last_error=True)
                if not kernel.SetFileInformationByHandle(ctypes.c_void_p(int(handle)), 0,
                                                         ctypes.byref(info), ctypes.sizeof(info)):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                handle.Close()
        # SHCNE_UPDATEITEM and SHCNE_UPDATEDIR, SHCNF_PATHW.
        notify = ctypes.windll.shell32.SHChangeNotify
        notify(0x2000, 5, str(link), None)
        notify(0x1000, 5, str(link.parent), None)
    except Exception as exc:
        logger.warning('联接封面刷新失败，实体已保留：%s：%s', link, exc)


def _remove(root, alias, target, identity):
    # A registry row alone never authorizes deletion. Reject paths outside a
    # direct category, replaced entries, symlinks and changed junction targets.
    link = Path(alias)
    if '..' in link.parts or link.parent.parent != root or not _registered(link.parent):
        raise OSError(f'联接不在分类目录中：{link}')
    file_safety.require_plain(link.parent)
    if not os.path.lexists(link):
        return
    if _identity(link) != identity or not _points_to(link, target):
        raise OSError(f'联接已被替换，保留原状：{link}')
    os.rmdir(link)  # Directory junction itself only. Never recurse or recycle.


def release_destination(root, work, dest):
    """A former secondary CV can become primary. Release only our own alias."""
    root = Path(root).absolute()
    if not os.path.isjunction(dest) or not _index_exists():
        return
    with closing(_database(root)) as db, db:
        row = db.execute('SELECT alias,target,identity FROM links WHERE library=? AND owner=? AND alias=?',
                         (_identity(root), _identity(work), str(dest))).fetchone()
        if row and Path(row[1]) == Path(work):
            _remove(root, *row)
            db.execute('DELETE FROM links WHERE library=? AND alias=?', (_identity(root), row[0],))


def grouped_work(root, work):
    """A real work immediately inside a registered category of this library."""
    root, work = Path(root).absolute(), Path(work).absolute()
    return (work.parent.parent == root and work.parent != root
            and _registered(work.parent) and not file_safety.is_link(work)
            and work.is_dir() and not is_category(work))


def return_to_root(root, work):
    root, source = Path(root).absolute(), Path(work).absolute()
    file_safety.require_plain(source)
    if not grouped_work(root, source) or source.name.lower() in MANAGEMENT_FILES:
        raise OSError(f'无法确认作品所属分类，已保留原目录：{source}')
    dest = root / source.name
    if os.path.lexists(dest):
        raise FileExistsError(f'音声库根目录已有同名项目，保留原作品和联接：{dest}')
    file_safety.require_tree(source)
    owner = _identity(source)
    # Same volume. Windows rename refuses existing entries, including races.
    # Never fall back to recursive copy, merging or source deletion.
    os.rename(source, dest)
    file_safety.require_plain(dest)
    if _identity(dest) != owner:
        raise OSError(f'移回后目录身份不一致，停止联接清理：{dest}')
    return str(dest)


def _available_alias(folder, work, owned):
    """Never adopt an unmanaged junction or overwrite an existing entry."""
    file_safety.require_plain(folder)
    for number in range(1000):
        suffix = '' if not number else ('（联接）' if number == 1 else f'（联接 {number}）')
        stem = work.name
        while len((stem + suffix).encode('utf-16-le')) > 510:
            stem = stem[:-1]
        candidate = folder / (stem + suffix)
        if not os.path.lexists(candidate):
            return candidate
        previous = owned.get(candidate)
        if previous and _identity(candidate) == previous[1] and _points_to(candidate, previous[0]):
            return candidate
    raise FileExistsError(f'没有空闲的联接名称：{folder / work.name}')


def sync(conf, work, names=None, logger=None):
    """None preserves existing memberships after rename. [] removes memberships."""
    logger = logger or log
    root = Path(conf.output_path).absolute()
    work = Path(work).absolute()
    # An explicit empty membership list can also retire aliases of a work
    # returned to the library root. Never infer new memberships for flat works.
    flat = work.parent == root and names == []
    if not flat and (work.parent.parent != root or not _registered(work.parent)):
        if names:
            raise OSError(f'无法确认联接所属分类：{work}')
        return
    if not names and not _index_exists():
        return
    file_safety.require_plain(work)
    if not work.is_dir():
        raise OSError(f'联接实体目录不存在：{work}')
    errors, alternatives = [], []
    owner = _identity(work)
    with closing(_database(root)) as db, db:
        rows = db.execute('SELECT alias,target,identity FROM links WHERE library=? AND owner=?', (_identity(root), owner)).fetchall()
        if names is None:
            names = [Path(alias).parent.name for alias, _, _ in rows]
        owned = {Path(alias): (target, identity) for alias, target, identity in rows}
        desired, blocked = set(), set()
        for name in names:
            if not name or _name(name) != name:
                errors.append(f'无效的 CV 目录名称：{name}')
                continue
            folder = root / name
            if folder == work.parent:
                continue
            try:
                desired.add(_available_alias(folder, work, owned))
            except OSError as exc:
                blocked.add(folder)
                errors.append(f'{folder}：{exc}')
        for alias, target, identity in rows:
            link = Path(alias)
            if link.parent in blocked:
                continue
            try:
                file_safety.require_plain(link.parent)
                if (link in desired and Path(target) == work and os.path.lexists(link)
                        and _identity(link) == identity and _points_to(link, work)):
                    _refresh_alias_icon(link, work, identity, logger)
                    desired.remove(link)
                    continue
                if flat and os.path.lexists(target):
                    file_safety.require_plain(target)
                    if _identity(target) != owner:
                        raise OSError(f'旧目标已被其他目录占用，保留联接：{link}')
                _remove(root, alias, target, identity)
                db.execute('DELETE FROM links WHERE library=? AND alias=?', (_identity(root), alias,))
            except OSError as exc:
                errors.append(f'保留冲突入口 {link}：{exc}')
                desired.discard(link)
        for link in sorted(desired):
            # category() can write the same database through another connection.
            db.commit()
            try:
                if category(conf, link.parent.name) != link.parent or os.path.lexists(link):
                    raise OSError(f'目标已存在：{link}')
                import _winapi
                _winapi.CreateJunction(str(work), str(link))
                if not _points_to(link, work):
                    raise OSError(f'联接验证失败：{link}')
                identity = _identity(link)
                try:
                    db.execute('INSERT OR REPLACE INTO links VALUES (?,?,?,?,?)',
                               (_identity(root), owner, str(link), str(work), identity))
                    db.commit()
                except (OSError, sqlite3.Error):
                    db.rollback()
                    _remove(root, str(link), str(work), identity)
                    raise
                _refresh_alias_icon(link, work, identity, logger)
                if link.name != work.name:
                    alternatives.append(str(link))
                    logger.info('同名入口已保留，CV 联接改用：%s', link)
                else:
                    logger.info('已建立 CV 联接：%s → %s', link, work)
            except (ImportError, OSError, ValueError, sqlite3.Error) as exc:
                errors.append(f'{link}：{exc}')
    for reason in errors:
        logger.warning('CV 联接维护失败，实体已保留：%s', reason)
    return errors, alternatives
