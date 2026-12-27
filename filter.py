from __future__ import annotations

import os
from collections import Counter
import file_safety
import re
import unicodedata
from functools import lru_cache

from workflow_pause import pause_checkpoint
import file_ops
import task_runner
from filter_rules import (
    FOLDER_ONLY_PATTERNS,
    compile_directory_name_patterns,
    compile_filter_pattern,
    pattern_allows_directory_match,
)

# 无损主音源：有这些时才允许按规则删除 MP3（避免误删 MP3-only 作品）
_LOSSLESS_PATTERN = re.compile(r'\.(?:WAV|FLAC|AIF|AIFF)\Z', re.IGNORECASE)
_AUDIO_PATTERN = re.compile(r'\.(?:wav|wave|flac|aiff?|mp3|m4a|aac|ogg|opus|alac|wma|ape|mka|dsf|wv|ac3|dts)\Z', re.I)


_FORMAT = r'(?:mp3|wav|flac|aiff?)(?:版|形式|格式)?'
_LABEL = rf'(?:【\s*{_FORMAT}\s*】|\[\s*{_FORMAT}\s*\]|\(\s*{_FORMAT}\s*\))'
_SEP = r'[\s_.-]'
_PLAIN_FORMAT = re.compile(rf'(?:\d+{_SEP}*)?(?:{_LABEL}|{_FORMAT})')
_PREFIX = re.compile(rf'^(?:{_LABEL}{_SEP}*|{_FORMAT}{_SEP}+)')
_SUFFIX = re.compile(rf'(?:{_SEP}*{_LABEL}|{_SEP}+{_FORMAT})$')
_NUMBERED = re.compile(r'^(?:track|tr|トラック)?\s*([0-9]{1,3})(?:[\s_.、:┊-]+(.+))?$')
_VERSION = re.compile(r'(?:disc|disk|cd|part|vol|ver|bonus|sample|特典|通常|限定|サンプル|本編|早期|版|\d+枚)')
_WIDTH = str.maketrans({i: i - 0xfee0 for i in range(0xff01, 0xff5f)})


def _normal(text):
    # Only fold ASCII width and canonical Unicode equivalents. Keep symbols,
    # editions, language, channel and effect markers in the identity.
    if not text.isascii():
        text = unicodedata.normalize('NFC', text.translate(_WIDTH))
    return ' '.join(text.casefold().split())


def _without_format(text):
    return _SUFFIX.sub('', _PREFIX.sub('', text)) or text


@lru_cache(maxsize=1024)
def _folder_key(folder):
    keys = []
    for component in re.split(r'[\\/]', folder):
        part = _normal(component)
        if not part or _PLAIN_FORMAT.fullmatch(part):
            continue
        title = _without_format(part)
        if title == part:
            keys.append(part)
        else:
            keys.append(('format', title))
    return tuple(keys)


def _track(path):
    folder, name = os.path.split(os.path.splitext(path.replace('\\', '/'))[0])
    stem = _without_format(_normal(name))
    number = _NUMBERED.fullmatch(stem)
    if number:
        stem = (int(number[1]), number[2] or '')
    return (*_folder_key(folder), stem)


def _paired_tracks(needed, ambiguous, candidates, usable):
    if not needed:
        return set()
    counts = Counter()
    occupied = {k[:-2] + k[-1:] for k in needed | ambiguous
                if len(k) > 1 and isinstance(k[-2], tuple)}
    for path in candidates:
        key = _track(path)
        if key in needed:
            if usable(path):
                counts[key] += 1
        elif (len(key) > 1 and isinstance(key[-2], tuple)
              and key not in ambiguous and not _VERSION.search(key[-2][1])
              and _normal(os.path.basename(os.path.dirname(path))).startswith(('【', '[', '('))):
            parent = key[:-2] + key[-1:]
            if parent in needed and parent not in occupied and usable(path):
                counts[parent] += 1
    return {key for key, count in counts.items() if count == 1}


_MP3_PATTERN = re.compile(r'\.MP3$', re.IGNORECASE)
_MP3_DIR_PATTERN = re.compile(r'MP3', re.IGNORECASE)


def protected_archive(path):
    if re.search(r'\.(?:rar|zip|7z|tar|gz|bz2|xz|cab|iso|tgz|[rz]\d+|\d{3,})$', str(path), re.I):
        return True
    from file_type_detection import inspect_path
    return inspect_path(path, volumes=True).kind in {
        'archive', 'embedded', 'volume', 'damaged', 'error', 'package'}


def _mp3_tracks(names, matches):
    # Two format directories can represent different recordings of one track.
    mp3 = [name for name in names if _MP3_PATTERN.search(name)]
    needed = {_track(name) for name in mp3 if matches(name)}
    if not needed:
        return set(), set()
    counts = Counter(map(_track, mp3))
    ambiguous = {key for key in needed if counts[key] > 1}
    return needed - ambiguous, ambiguous


def _valid_lossless(path):
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


class FilterDeleteError(RuntimeError):
    pass


def _compile_filter_patterns(keyword_list: list, logger) -> list[tuple[re.Pattern, str, bool]]:
    compiled: list[tuple[re.Pattern, str, bool]] = []
    for key in keyword_list:
        if not key:
            continue
        pattern = compile_filter_pattern(key, logger)
        if pattern is None:
            continue
        compiled.append((pattern, key, pattern_allows_directory_match(key)))
    return compiled


def match_target(path: str, base: str | None) -> str:
    """把待匹配路径转换为「相对作品根」的匹配对象。

    过滤关键词只应作用于作品内部的名字。若直接匹配绝对路径，作品根之上任意一层
    目录名命中关键词（例如音声库根叫 FULL、上级分组目录叫 反転）都会让整部作品
    的每个文件都被判为过滤目标，进而整树删除。

    返回值保留一个前导分隔符，以兼容依赖 [\\/] 前缀识别文件夹名的既有规则。
    作品根自身返回空串（不参与匹配），作品根之外的路径按原样返回（防御性）。
    """
    if not base:
        return path
    try:
        rel = os.path.relpath(path, base)
    except ValueError:
        # 不同盘符等无法计算相对路径的情况，退回原路径。
        return path
    if rel == os.curdir:
        return ''
    if rel == os.pardir or rel.startswith(os.pardir + os.sep):
        return path
    return os.sep + rel


class Filter():
    def __init__(self, keyword_list: list, filter_dir: bool, logger, *, user_patterns=()):
        self.keyword_patterns = _compile_filter_patterns(keyword_list, logger)
        self.keyword_patterns.extend(user_patterns)
        self.dir_name_patterns = compile_directory_name_patterns(keyword_list, logger)
        self.filter_dir = filter_dir
        self.logger = logger

    def _matches_file(self, path: str, base: str | None = None) -> str | None:
        target = match_target(path, base)
        for pattern, source, _allows_dir in self.keyword_patterns:
            if source in FOLDER_ONLY_PATTERNS:
                # Archive members can start directly with the matching folder.
                parent = os.path.dirname(target)
                if self.filter_dir and parent and pattern.search(os.sep + parent):
                    return source
                continue
            if pattern.search(target):
                return source
        return None

    def _matches_directory(self, dir_path: str, base: str | None = None) -> str | None:
        base_name = os.path.basename(dir_path.rstrip('\\/'))
        for pattern, source in self.dir_name_patterns:
            if pattern.search(base_name):
                return source
        target = match_target(dir_path, base)
        for pattern, source, allows_dir in self.keyword_patterns:
            if not allows_dir:
                continue
            if pattern.search(target):
                return source
        return None

    @staticmethod
    def _scope_has_lossless(names: list[str]) -> bool:
        return any(_LOSSLESS_PATTERN.search(name) for name in names)

    @staticmethod
    def _looks_like_mp3(path: str, *, for_directory: bool = False) -> bool:
        if for_directory:
            return bool(_MP3_DIR_PATTERN.search(os.path.basename(path.rstrip('\\/'))))
        return bool(_MP3_PATTERN.search(path))

    def _skip_mp3_without_lossless(self, target_path: str, has_lossless: bool) -> bool:
        """作品目录内若无 WAV/FLAC 等无损音源，则跳过对 MP3 文件的删除。"""
        if not self._looks_like_mp3(target_path):
            return False
        if isinstance(has_lossless, bool):
            return not has_lossless
        return not has_lossless or _track(target_path) not in has_lossless

    def _move_to_parent(self, src: str, parent: str) -> None:
        name = os.path.basename(src)
        dest = os.path.join(parent, name)
        if os.path.normcase(os.path.abspath(src)) == os.path.normcase(os.path.abspath(dest)):
            return
        base, ext = os.path.splitext(name)
        counter = 1
        while file_ops.path_exists(dest):
            dest = os.path.join(parent, f'{base}_{counter}{ext}')
            counter += 1
        os.rename(src, dest)
        self.logger.info('移出非过滤文件: [ {} ] -> [ {} ]'.format(src, dest))

    def _is_extension_only_dir_match(self, matched: str) -> bool:
        return matched.endswith(':dir')

    @staticmethod
    def _delete_path(path: str) -> None:
        file_safety.require_plain(path)
        if os.path.isdir(path):
            file_safety.require_tree(path)
        task_runner.delete_file(path)
        # 兼容现有删除钩子：旧实现成功时可能返回 None，以源路径是否仍存在
        # 作为最终依据；只要源仍存在，就不能把过滤记录为成功。
        # 存在性判断必须走 file_ops（\\?\ 扩展路径）：Win32 普通路径会吃掉
        # 末尾空格/点，导致漏删的文件被判为「已删除」。
        if file_ops.path_exists(path):
            raise FilterDeleteError('过滤目标删除失败：{}'.format(os.path.normpath(path)))

    def _try_delete_path(self, path: str) -> bool:
        """单目标删除失败不再中断整棵作品的过滤，只记录并继续。"""
        try:
            self._delete_path(path)
            return True
        except Exception as err:
            self.logger.error('过滤目标删除失败，已跳过：[ {} ]: {}'.format(path, err))
            return False

    def _delete_directory_tree(self, dir_path: str, matched: str) -> bool:
        if not file_ops.is_dir_path(dir_path):
            return False
        self._delete_path(dir_path)
        self.logger.info('过滤文件夹: [ {} ] 命中关键词： [ {} ]'.format(dir_path, matched))
        return True

    def _remove_matching_directory(self, dir_path: str, has_lossless: bool, matched: str,
                                   base: str | None = None) -> bool:
        parent = os.path.dirname(dir_path)
        hit = False
        failed: list[str] = []
        for root, dirs, files in file_safety.walk(dir_path, topdown=False):
            survivors = []
            for file_name in files:
                pause_checkpoint()
                file_path = os.path.join(root, file_name)
                if not file_ops.is_file_path(file_path):
                    continue
                if self._skip_mp3_without_lossless(file_path, has_lossless):
                    survivors.append(file_name)
                    hit = True
                    continue
                if self._matches_file(file_path, base):
                    if self._try_delete_path(file_path):
                        self.logger.info('过滤文件: [ {} ] 命中关键词： [ {} ]'.format(file_path, matched))
                    else:
                        failed.append(file_path)
                    hit = True
                else:
                    survivors.append(file_name)
                    hit = True
            groups = file_ops.paired_track_moves(root, survivors, parent, suffix='_{}')
            for name in survivors:
                pause_checkpoint()
                source = os.path.join(root, name)
                if name not in groups:
                    self._move_to_parent(source, parent)
                elif groups[name][0][0] == source:
                    file_ops.move_track_group(groups[name])
            for dir_name in dirs:
                sub_dir = os.path.join(root, dir_name)
                try:
                    os.rmdir(sub_dir)
                except OSError as err:
                    self.logger.warning('过滤文件夹残留（非空或被占用）：[ {} ]: {}'.format(sub_dir, err))
        if file_ops.is_dir_path(dir_path):
            try:
                os.rmdir(dir_path)
                hit = True
            except OSError as err:
                self.logger.warning(f'过滤目录非空或被占用，保留剩余文件：{dir_path}：{err}')
                failed.append(dir_path)
        failed = [target for target in failed if file_ops.path_exists(target)]
        if failed:
            raise FilterDeleteError(
                '过滤有 {} 个目标未能删除：{}'.format(
                    len(failed), ' | '.join(os.path.normpath(target) for target in failed[:10])))
        return hit

    def pre_filter(self, file_list: list, *, root=None, sizes=None):
        # file_list 是压缩包内的相对成员名，不存在祖先目录问题，保持原样匹配。
        def survives(name):
            if self._matches_file(name):
                return False
            if self.filter_dir:
                parent = os.path.dirname(os.path.normpath(name))
                while parent:
                    match = self._matches_directory(os.sep + parent)
                    if match and not self._is_extension_only_dir_match(match):
                        return False
                    ancestor = os.path.dirname(parent)
                    if parent == ancestor:
                        break
                    parent = ancestor
            return True

        needed, ambiguous = _mp3_tracks(file_list, self._matches_file)
        has_lossless = _paired_tracks(
            needed, ambiguous, (n for n in file_list if _LOSSLESS_PATTERN.search(n)),
            lambda n: survives(n) and (sizes.get(n, 0) > 0 if sizes is not None
                                       else root is None or _valid_lossless(root / n)))
        hit = False
        result_list = []
        for file in file_list:
            pause_checkpoint()
            if self._skip_mp3_without_lossless(file, has_lossless):
                result_list.append(file)
                continue
            matched = self._matches_file(file)
            if matched and not (root is not None and protected_archive(root / file)):
                self.logger.info('跳过文件: [ {} ] 命中关键词： [ {} ]'.format(file, matched))
                hit = True
                continue
            result_list.append(file)
        if not hit:
            return None
        if (any(_AUDIO_PATTERN.search(name) for name in file_list)
                and not any(_AUDIO_PATTERN.search(name)
                            and (sizes is None or sizes.get(name, 0) > 0) and
                            (survives(name) or self._skip_mp3_without_lossless(name, has_lossless))
                            for name in result_list)):
            self.logger.warning('过滤后将不剩任何音频，停止解压并保留源包')
            return []
        return result_list

    def post_filter(self, path):
        if not path or not file_ops.path_exists(path):
            if path:
                self.logger.warning(f'过滤路径不存在，已跳过（不做模糊匹配）：[{path}]')
            return False

        # 关键词只匹配「相对作品根」的名字：绝对路径中的祖先目录（库根、上级分组）
        # 不应触发过滤，否则上层目录名含 FULL/反転 会让整部作品被整树删除。
        path = base = os.path.normpath(path)

        # 先扫一遍判断是否有无损主音源；正式删除用实时 walk，
        # 删掉文件夹后从 dirs 剔除，避免对已移走的子路径再删一次误报失败。
        def fail(error):
            raise error

        candidates = []
        audio = []
        for root, dirs, files in file_safety.walk(path, onerror=fail, reject_links=True):
            pause_checkpoint()
            folder = root
            remove_tree = False
            while self.filter_dir and folder != path:
                matched = self._matches_directory(folder, base)
                if matched and not self._is_extension_only_dir_match(matched):
                    remove_tree = True
                    break
                parent = os.path.dirname(folder)
                if folder == parent:
                    break
                folder = parent
            for name in files:
                if not _AUDIO_PATTERN.search(name):
                    continue
                file = os.path.join(root, name)
                matched = self._matches_file(file, base)
                audio.append((file, remove_tree, matched))
                if not remove_tree and not matched and _LOSSLESS_PATTERN.search(name):
                    candidates.append(file)
        matches = {f for f, _, match in audio if match}
        needed, ambiguous = _mp3_tracks((f for f, _, _ in audio), matches.__contains__)
        # Do not flatten ambiguous MP3s into apparently unique names on a later pass.
        preserve_layout = set()
        has_lossless = _paired_tracks(needed, ambiguous, candidates, _valid_lossless)
        for file in matches:
            if not self._skip_mp3_without_lossless(file, has_lossless):
                continue
            # Keep version/disc folders intact. Flattening an unmatched track
            # could make it look like a different track on the next run.
            folder = os.path.dirname(file)
            if (_track(file) not in ambiguous and os.path.dirname(folder) == base
                    and _PLAIN_FORMAT.fullmatch(_normal(os.path.basename(folder)))):
                continue
            while folder and folder != base and folder != os.path.dirname(folder):
                preserve_layout.add(folder)
                folder = os.path.dirname(folder)
        if (any(tree or (match and not self._skip_mp3_without_lossless(file, has_lossless))
                for file, tree, match in audio)
                and not any(not tree and (not match or self._skip_mp3_without_lossless(file, has_lossless))
                            and _valid_lossless(file) for file, tree, match in audio)):
            raise FilterDeleteError('过滤后将不剩任何音频，已保留原文件')
        hit = False
        failed: list[str] = []
        deferred_dirs = []
        for root, dirs, files in file_safety.walk(path, topdown=True):
            pause_checkpoint()
            if self.filter_dir:
                for dir_name in dirs[:]:
                    dir_path = os.path.join(root, dir_name)
                    matched = self._matches_directory(dir_path, base)
                    if matched and dir_path in preserve_layout and self._is_extension_only_dir_match(matched):
                        deferred_dirs.append(dir_path)
                        continue
                    if matched:
                        try:
                            if any(protected_archive(os.path.join(folder, name))
                                   for folder, _, names in file_safety.walk(
                                       dir_path, onerror=fail, reject_links=True) for name in names):
                                dirs.remove(dir_name)
                                continue
                            if self._is_extension_only_dir_match(matched):
                                if self._remove_matching_directory(dir_path, has_lossless, matched, base):
                                    hit = True
                            elif self._delete_directory_tree(dir_path, matched):
                                hit = True
                        except Exception as err:
                            failed.append(dir_path)
                            self.logger.error('过滤文件夹失败，已跳过：[ {} ]: {}'.format(dir_path, err))
                        dirs.remove(dir_name)
            for file in files:
                pause_checkpoint()
                file_path = os.path.join(root, file)
                if not file_ops.path_exists(file_path):
                    continue
                if self._skip_mp3_without_lossless(file_path, has_lossless):
                    continue
                matched = self._matches_file(file_path, base)
                if matched and not protected_archive(file_path):
                    try:
                        self._delete_path(file_path)
                    except Exception as err:
                        failed.append(file_path)
                        self.logger.error('过滤文件失败，已跳过：[ {} ]: {}'.format(file_path, err))
                        continue
                    self.logger.info('过滤文件: [ {} ] 命中关键词： [ {} ]'.format(file_path, matched))
                    hit = True
        # A protected track may have belonged to a separately filtered subtree
        # (e.g. mp3/SEなし). Revisit only matched format folders, children first.
        for folder in reversed(deferred_dirs):
            pause_checkpoint()
            try:
                file_safety.require_plain(folder)
                with os.scandir(folder) as entries:
                    if next(entries, None) is not None:
                        continue
                os.rmdir(folder)
                hit = True
                self.logger.info(f'清理过滤后的空目录：[ {folder} ]')
            except FileNotFoundError:
                continue
            except OSError as err:
                failed.append(folder)
                self.logger.warning(f'空目录清理失败，保留目录：[ {folder} ]: {err}')
        if failed:
            # 单个目标失败（例如被播放器占用）不中断整棵作品：走到这里时所有目标
            # 都已尝试处理过，这里只汇总告知哪些没删掉。但失败必须跨边界上报——
            # 否则调用方会把「目标仍残留在磁盘上」记成过滤成功，任务状态与磁盘
            # 实际不符，且不会重试。
            shown = ' | '.join(os.path.normpath(item) for item in failed[:10])
            more = '' if len(failed) <= 10 else ' …（共 {} 个）'.format(len(failed))
            self.logger.warning(
                '过滤未完全成功，有 {} 个目标未能删除：[ {}{} ]'.format(len(failed), shown, more))
            raise FilterDeleteError(
                '过滤有 {} 个目标未能删除：{}{}'.format(len(failed), shown, more))
        return hit
