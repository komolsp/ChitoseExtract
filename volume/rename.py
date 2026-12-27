"""分卷重命名（冲突或失败时保留源文件）。"""

from __future__ import annotations

import os
import re

import pk_logger

_logger = pk_logger.Pk_logger('file_ops_logger', 'log.txt').get_logger()

# 规范化后的路径 -> 拖入时的原始路径
_rename_registry: dict[str, str] = {}
# Reverse only our own completed renames, never guess a sibling by directory.
_restored: dict[str, tuple[str, int, int]] = {}


def unique_dest_path(dirname: str, new_name: str) -> str:
    new_path = os.path.join(dirname, new_name)
    if not os.path.exists(new_path):
        return new_path
    match = re.match(r'^(?P<stem>.+)\.(?P<part>\d{3})$', new_name)
    if not match:
        base, ext = os.path.splitext(new_name)
        suffix_no = 1
        while os.path.exists(new_path):
            new_name = f'{base}({suffix_no}){ext}'
            new_path = os.path.join(dirname, new_name)
            suffix_no += 1
        return new_path
    stem, part = match.group('stem'), match.group('part')
    suffix_no = 1
    while True:
        alt_name = f'{stem}({suffix_no}).{part}'
        alt_path = os.path.join(dirname, alt_name)
        if not os.path.exists(alt_path):
            return alt_path
        suffix_no += 1


def safe_rename(src: str, dest: str) -> bool:
    """Volume renames are local. Never overwrite a competing download."""
    import file_safety
    if os.path.normcase(src) == os.path.normcase(dest):
        return True
    try:
        file_safety.require_plain(src)
        file_safety.require_plain(dest)
        if os.path.lexists(dest):
            return False
        os.rename(src, dest)
        return True
    except OSError as err:
        _logger.warning('分卷改名失败，已保留原文件：%s', err)
        return False


def _register_rename(new_path: str, old_path: str):
    new_key = os.path.normcase(new_path)
    old_key = os.path.normcase(old_path)
    original = _rename_registry.pop(old_key, old_path)
    _restored.pop(new_key, None)
    _rename_registry[new_key] = original


def clear_rename_registry():
    _rename_registry.clear()
    _restored.clear()


def current_path_for_drag(path: str) -> str | None:
    """拖入路径若已被分卷规范化重命名，返回当前磁盘路径。"""
    if not path:
        return None
    if os.path.exists(path):
        return path
    orig_key = os.path.normcase(os.path.abspath(path))
    for new_key, original in _rename_registry.items():
        if os.path.normcase(original) != orig_key:
            continue
        if os.path.isfile(new_key):
            return new_key
    return None


def _restored_volume(path):
    entry = _restored.get(os.path.normcase(path))
    if entry:
        original, device, inode = entry
        try:
            info = os.stat(original)
        except OSError:
            return None
        if (info.st_dev, info.st_ino) == (device, inode):
            return original
    return None


def resolve_volume_paths_on_disk(volumes: list[str]) -> list[str]:
    """将可能已过期的分卷路径同步为当前磁盘路径（必要时重新聚组并规范化）。"""
    if not volumes:
        return volumes
    if all(os.path.isfile(path) for path in volumes):
        return volumes

    resolved = [current_path_for_drag(path) or path for path in volumes]
    if all(os.path.isfile(path) for path in resolved):
        return resolved
    anchor = next((path for path in resolved if os.path.isfile(path)), None)
    if not anchor:
        anchor = next((original for path in volumes if (original := _restored_volume(path))), None)
    if not anchor:
        return resolved

    from volume import resolve_volume_archives

    fresh = resolve_volume_archives(anchor)
    return fresh if fresh else resolved


def restore_renames_in_directory(dirname: str) -> int:
    """还原该目录下所有已记录的分卷重命名。"""
    if not dirname:
        return 0
    abs_dir = os.path.normcase(os.path.abspath(dirname))
    restored = 0
    for key in list(_rename_registry.keys()):
        if os.path.normcase(os.path.dirname(key)) != abs_dir:
            continue
        before = key in _rename_registry
        _restore_single(key)
        if before and key not in _rename_registry:
            restored += 1
    if restored:
        try:
            from volume.resolver import clear_index_cache
            clear_index_cache()
        except ImportError:
            pass
    return restored


def restore_all_renames() -> int:
    """还原本次运行登记的全部临时分卷名；未能安全还原的项保留登记。"""
    restored = 0
    for key in list(_rename_registry.keys()):
        before = key in _rename_registry
        _restore_single(key)
        if before and key not in _rename_registry:
            restored += 1
    if restored:
        try:
            from volume.resolver import clear_index_cache
            clear_index_cache()
        except ImportError:
            pass
    return restored


def restore_renamed_volumes(volumes: list[str]) -> list[str]:
    """将规范化后的分卷路径还原为拖入时的原始文件名。"""
    if not volumes:
        return volumes
    dirname = os.path.dirname(os.path.abspath(volumes[0]))
    originals = {
        path: _rename_registry.get(os.path.normcase(path))
        for path in volumes
    }
    restore_renames_in_directory(dirname)
    # An occupied original name can belong to an unrelated download.
    return [path if os.path.normcase(path) in _rename_registry or os.path.isfile(path)
            else originals[path] or path for path in volumes]


def _restore_single(path: str) -> str:
    key = os.path.normcase(path)
    original = _rename_registry.get(key)
    if not original:
        return path
    if not os.path.isfile(path):
        _rename_registry.pop(key, None)
        return path
    if os.path.exists(original) and os.path.normcase(original) != key:
        _logger.warning(
            '还原分卷原名跳过，目标已存在：[{}] -> [{}]'.format(path, original),
        )
        return path
    if safe_rename(path, original):
        _rename_registry.pop(key, None)
        try:
            stat = os.stat(original)
            _restored[key] = (original, stat.st_dev, stat.st_ino)
        except OSError:
            _restored.pop(key, None)
        _logger.info('还原分卷原名[ {} ] -> [ {} ]'.format(path, original))
        return original
    _logger.warning('还原分卷原名失败，沿用现名：[{}]'.format(path))
    return path


def rename_volume(src: str, dest: str) -> bool:
    if os.path.normcase(src) == os.path.normcase(dest):
        return True
    if safe_rename(src, dest):
        _register_rename(dest, src)
        _logger.info('修改分卷名为7zip易识别格式[ {} ] -> [ {} ]'.format(src, dest))
        try:
            from volume.resolver import clear_index_cache
            clear_index_cache()
        except ImportError:
            pass
        return True
    _logger.warning('分卷重命名失败，沿用原名：[{}]'.format(src))
    return False
