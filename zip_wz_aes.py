"""WinZip AES (WzAES) ZIP 解压：7-Zip 对部分 WzAES/Zip64 包无法验密或解压，改用 pyzipper。"""
from __future__ import annotations

from copy import copy
import os
from pathlib import PureWindowsPath
import struct
import stat
import zipfile
from zlib import crc32

import chardet

import file_ops
from workflow_pause import ExtractionBatchStopped, pause_checkpoint

try:
    import pyzipper
except ImportError:  # pragma: no cover - runtime guard
    pyzipper = None  # type: ignore


if pyzipper is not None:
    class _PausableAESReader(pyzipper.AESZipFile.zipextfile_cls):
        def read(self, n=-1):
            pause_checkpoint()
            return super().read(n)

    class _PausableAESZipFile(pyzipper.AESZipFile):
        zipextfile_cls = _PausableAESReader


class WzAesZipError(Exception):
    pass


def _require_pyzipper():
    if pyzipper is None:
        raise WzAesZipError('未安装 pyzipper，无法解压 WinZip AES 加密 ZIP')


def _password_bytes(password: str) -> bytes:
    return password.encode('utf-8')


_LEGACY_ENCODINGS = {
    'big5', 'cp932', 'cp950', 'euc-jp', 'euc_jp', 'gb18030', 'gb2312', 'gbk',
    'shift_jis', 'shift-jis',
}
_JAPANESE_ZIP_ENCODINGS = {'cp932', 'shift_jis', 'shift-jis'}


def _unicode_path(extra: bytes, raw_name: bytes) -> str | None:
    """读取 Info-ZIP Unicode Path (0x7075)，CRC 对应原始文件名字节。"""
    offset = 0
    while offset + 4 <= len(extra):
        tag, length = struct.unpack_from('<HH', extra, offset)
        offset += 4
        value = extra[offset:offset + length]
        offset += length
        if tag != 0x7075 or len(value) != length or length <= 5 or value[0] != 1:
            continue
        if struct.unpack_from('<I', value, 1)[0] != crc32(raw_name):
            continue
        try:
            return value[5:].decode('utf-8')
        except UnicodeDecodeError:
            continue
    return None


def _guess_legacy_path(raw_name: bytes) -> str | None:
    if raw_name.isascii():
        return None
    try:
        return raw_name.decode('utf-8')
    except UnicodeDecodeError:
        pass
    detected = chardet.detect(raw_name)
    encoding = (detected.get('encoding') or '').lower()
    if encoding not in _LEGACY_ENCODINGS or detected['confidence'] < 0.8:
        return None
    try:
        return raw_name.decode(encoding)
    except UnicodeDecodeError:
        return None


def uses_cp932_names(members) -> bool:
    """Detect a legacy Japanese ZIP from its original, unmarked path bytes."""
    sample = []
    for info in members:
        if info.flag_bits & 0x800 or info.orig_filename.isascii():
            continue
        raw_name = info.orig_filename.encode('cp437')
        if _unicode_path(info.extra, raw_name):
            continue
        try:
            raw_name.decode('utf-8')
        except UnicodeDecodeError:
            sample.append(raw_name)
    if not sample:
        return False

    raw_paths = b'\n'.join(sample)
    try:
        japanese = raw_paths.decode('cp932')
    except UnicodeDecodeError:
        return False
    if not any('\u3041' <= char <= '\u30fa' for char in japanese):
        return False
    encoding = chardet.detect(raw_paths).get('encoding') or ''
    return encoding.lower() in _JAPANESE_ZIP_ENCODINGS


def _resolved_name(info, japanese: bool = False) -> str:
    if info.is_utf_filename:
        return info.filename

    raw_name = info.orig_filename.encode('cp437')
    name = _unicode_path(info.extra, raw_name)
    if not name and japanese:
        try:
            name = raw_name.decode('utf-8')
        except UnicodeDecodeError:
            name = raw_name.decode('cp932')
    if not name:
        name = _guess_legacy_path(raw_name)
    if not name or name.endswith('/') != info.is_dir():
        return info.filename
    parts = name.removesuffix('/').split('/')
    if any(
        not part or part in ('.', '..') or part.endswith(('.', ' '))
        or any(ord(char) < 32 or char in '\\:*?"<>|' for char in part)
        or PureWindowsPath(part).is_reserved()
        for part in parts
    ):
        return info.filename
    return name


def _extraction_entries(zf, member: str | None):
    entries = []
    destinations = {}
    members = zf.infolist()
    japanese = uses_cp932_names(members)
    for info in members:
        name = _resolved_name(info, japanese)
        destination = os.path.normcase(os.path.normpath(name.replace('\\', '/')))
        previous = destinations.setdefault(destination, (info, name))
        previous_info, previous_name = previous
        corrected = name != info.filename or previous_name != previous_info.filename
        if (
            corrected and previous_info.filename != info.filename
            and not (previous_info.is_dir() and info.is_dir())
        ):
            raise WzAesZipError(f'ZIP 文件名解码后重名：{name}')
        entries.append((info, name))

    if member:
        member = member.replace('\\', '/')
        for info, name in reversed(entries):
            if member in (name, info.filename):
                return [(info, name)]
        raise KeyError(f'ZIP 中没有该文件：{member}')
    return entries


def _encrypted_member(archive):
    return min(
        (info for info in archive.infolist() if not info.is_dir() and info.is_encrypted),
        key=lambda info: info.compress_size,
        default=None,
    )


def match_password(compress_file: str, passwords) -> str | None:
    """Probe AES passwords in order without launching 7-Zip per candidate."""
    _require_pyzipper()
    errors = (RuntimeError, pyzipper.zipfile.BadZipFile, OSError, ValueError)
    try:
        with pyzipper.AESZipFile(compress_file, 'r') as archive:
            member = _encrypted_member(archive)
            if member is None:
                return None
            for password in passwords:
                pause_checkpoint()
                try:
                    with archive.open(member, pwd=_password_bytes(password)) as handle:
                        handle.read(4)
                except errors:
                    continue
                return password
    except errors:
        return None
    return None


def test_password(compress_file: str, password: str) -> tuple[bool, str]:
    """试探密码：仅读取首条目少量字节，避免整包解压。"""
    if not file_ops.zip_uses_wz_aes(compress_file):
        return False, 'not WzAES zip'
    _require_pyzipper()
    if not password:
        return False, 'empty password'
    try:
        with pyzipper.AESZipFile(compress_file, 'r') as zf:
            first = _encrypted_member(zf)
            if first is None:
                return False, 'no encrypted file'
            with zf.open(first, pwd=_password_bytes(password)) as fh:
                fh.read(4)
    except RuntimeError as err:
        return False, str(err)
    except (OSError, KeyError, ValueError) as err:
        return False, str(err)
    except Exception as err:
        # pyzipper 对不支持的 ZIP 变体（尤其跨卷）会抛出自身的 BadZipFile；
        # 验密探测不应让该异常越过驱动层。
        return False, str(err)
    return True, ''


_NATIVE_SINGLE_ENTRY_MIN_PACKED = 16 * 1024**2


def native_single_member(path: str) -> tuple[str, int] | None:
    """A single AES file with matching native and Python output names."""
    try:
        if os.path.getsize(path) < _NATIVE_SINGLE_ENTRY_MIN_PACKED:
            return None
        with zipfile.ZipFile(path) as archive:
            entries = archive.infolist()
            if len(entries) != 1:
                return None
            entry = entries[0]
    except (OSError, zipfile.BadZipFile, UnicodeError, ValueError):
        return None

    name = entry.orig_filename
    if (
        entry.compress_size < _NATIVE_SINGLE_ENTRY_MIN_PACKED or entry.compress_type != 99
        or not entry.flag_bits & 1 or entry.is_dir() or stat.S_ISLNK(entry.external_attr >> 16)
        or name != entry.filename or not name or name != name.strip() or name.endswith('.')
        or not (name.isascii() or entry.flag_bits & 0x800)
        or any(ord(char) < 32 or char in '\\/:*?"<>|' for char in name)
        or PureWindowsPath(name).is_reserved()
    ):
        return None
    extra = entry.extra
    aes_method = None
    while extra:
        if len(extra) < 4:
            return None
        tag, length = struct.unpack_from('<HH', extra)
        # ZIP64, NTFS/extended timestamps and AES do not override the name.
        if len(extra) < 4 + length or tag not in (0x0001, 0x000A, 0x5455, 0x9901):
            return None
        if tag == 0x9901:
            if length != 7 or aes_method is not None:
                return None
            aes_method = struct.unpack_from('<H', extra, 9)[0]
        extra = extra[4 + length:]
    if aes_method not in (0, 8):
        return None
    return name, entry.file_size


def extract(
    compress_file: str,
    output_path: str,
    password: str = '',
    member: str | None = None,
    *, members: tuple[str, ...] | None = None,
) -> None:
    """解压 WzAES ZIP；member 为 None 时解压全部条目。"""
    _require_pyzipper()
    if not os.path.isdir(output_path):
        os.makedirs(output_path, exist_ok=True)
    pwd = _password_bytes(password) if password else None
    try:
        with _PausableAESZipFile(compress_file, 'r') as zf:
            entries = _extraction_entries(zf, member)
            if members is not None:
                selected = {item.replace('\\', '/') for item in members}
                entries = [(info, name) for info, name in entries if info.filename in selected]
                if len(entries) != len(selected):
                    raise WzAesZipError('部分 ZIP 条目无法精确匹配')
            for info, name in entries:
                pause_checkpoint()
                raw = name.replace('\\', '/')
                if raw.startswith('/') or PureWindowsPath(raw).drive:
                    raise WzAesZipError(f'无法安全写入 ZIP 成员：{name}')
                parts = [p for p in raw.split('/') if p not in ('', '.')]
                if not parts and info.is_dir():
                    continue
                if not parts or '..' in parts:
                    raise WzAesZipError(f'无法安全写入 ZIP 成员：{name}')
                name = '/'.join(parts) + ('/' if info.is_dir() else '')
                if not info.is_dir():
                    # pyzipper sanitizes names before opening them in overwrite mode.
                    # Reject ambiguous destinations rather than trusting sanitization.
                    parts = name.replace('\\', '/').split('/')
                    if any(not p or p in ('.', '..') or p.endswith((' ', '.'))
                           or PureWindowsPath(p).is_reserved()
                           or any(c in p for c in ':*?"<>|') for p in parts):
                        raise WzAesZipError(f'无法安全写入 ZIP 成员：{name}')
                    stem, ext = os.path.splitext(name)
                    index = 0
                    while os.path.lexists(os.path.join(output_path, name)):
                        index += 1
                        name = f'{stem}_{index}{ext}'
                if name != info.filename:
                    # 只改写输出名，保留 orig_filename 供 pyzipper 校验本地文件头。
                    info = copy(info)
                    info.filename = name
                zf.extract(info, output_path, pwd=pwd)
    except ExtractionBatchStopped:
        raise
    except RuntimeError as err:
        msg = str(err)
        if 'Bad password' in msg or 'password' in msg.lower():
            raise WzAesZipError('Wrong password') from err
        raise WzAesZipError(msg) from err
    except (OSError, KeyError, ValueError) as err:
        raise WzAesZipError(str(err)) from err
    except Exception as err:
        raise WzAesZipError(str(err)) from err
