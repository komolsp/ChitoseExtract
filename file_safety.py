"""Filesystem guards for Windows workflow inputs and staged writes."""
import os
from pathlib import Path
import stat


def is_link(path):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return False
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def require_plain(path):
    path = Path(os.path.abspath(path))
    for component in (path, *path.parents):
        if is_link(component):
            raise OSError(f'跳过链接或重解析路径：{component}')


class UnsafeEntry(OSError):
    pass


def walk(root, topdown=True, onerror=None, *, reject_links=False):
    """Prune before descending, including bottom-up callers on Windows."""
    require_plain(root)
    rows = []
    pending = [os.fspath(root)]
    while pending:
        folder = pending.pop()
        if is_link(folder):
            raise OSError(f'遍历期间目录变为链接：{folder}')
        dirs, files = [], []
        try:
            with os.scandir(folder) as entries:
                for entry in entries:
                    # Windows supplies file attributes with the directory listing.
                    info = entry.stat(follow_symlinks=False)
                    if (stat.S_ISLNK(info.st_mode) or
                            getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                        if reject_links:
                            raise UnsafeEntry(f'目录包含链接，已停止操作：{entry.path}')
                        continue
                    (dirs if stat.S_ISDIR(info.st_mode) else files).append(entry.name)
        except UnsafeEntry:
            raise
        except OSError as error:
            if onerror:
                onerror(error)
            continue
        if topdown:
            yield folder, dirs, files
        else:
            rows.append((folder, dirs, files))
        # Respect pruning by top-down callers.
        pending.extend(os.path.join(folder, name) for name in reversed(dirs))
    yield from reversed(rows)


def require_tree(root, *, checkpoint=None):
    def fail(error):
        raise error
    for _ in walk(root, onerror=fail, reject_links=True):
        if checkpoint:
            checkpoint()


def replace_preserving_metadata(tmp, path):
    """Preserve Windows ACLs and named streams. Never split a hard link silently."""
    require_plain(path)
    if os.stat(path).st_nlink != 1:
        raise OSError(f'文件存在硬链接，已保留原件：{path}')
    if os.name != 'nt':
        return os.replace(tmp, path)
    import ctypes
    replace = ctypes.WinDLL('kernel32', use_last_error=True).ReplaceFileW
    replace.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_wchar_p,
                        ctypes.c_ulong, ctypes.c_void_p, ctypes.c_void_p)
    if not replace(os.path.abspath(path), os.path.abspath(tmp), None, 0, None, None):
        raise ctypes.WinError(ctypes.get_last_error())


def has_extra_streams(path):
    if os.name != 'nt':
        return False
    import ctypes as c

    class Stream(c.Structure):
        _fields_ = [('size', c.c_longlong), ('name', c.c_wchar * 296)]

    kernel = c.WinDLL('kernel32', use_last_error=True)
    first = kernel.FindFirstStreamW
    first.restype = c.c_void_p
    data = Stream()
    handle = first(c.c_wchar_p(os.path.abspath(path)), 0, c.byref(data), 0)
    if handle == c.c_void_p(-1).value:
        return c.get_last_error() != 38
    try:
        if data.name != '::$DATA' or kernel.FindNextStreamW(c.c_void_p(handle), c.byref(data)):
            return True
        return c.get_last_error() != 38
    finally:
        kernel.FindClose(c.c_void_p(handle))


def can_delete_all(paths):
    """Check the entire set before touching any member, including Windows sharing locks."""
    if os.name != 'nt':
        return True
    import ctypes
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    create = kernel.CreateFileW
    create.restype = ctypes.c_void_p
    for path in paths:
        handle = create(ctypes.c_wchar_p(os.path.abspath(path)), 0x10000, 7, None, 3, 0, None)
        if handle == ctypes.c_void_p(-1).value:
            return False
        kernel.CloseHandle(ctypes.c_void_p(handle))
    return True
