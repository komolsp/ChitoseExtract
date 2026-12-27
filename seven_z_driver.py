from __future__ import annotations

from contextlib import contextmanager, nullcontext, ExitStack
import os
import tempfile
import shutil
from collections import OrderedDict
import threading
import re
import subprocess
import sys
import zipfile

import app_paths
import file_ops
import zip_wz_aes
from workflow_pause import (
    ExtractionBatchStopped, extraction_batch_stop, native_pause_scope, pause_checkpoint,
)
from archive_recognition import ArchiveRecognition, ExtractBackend
from file_type_detection import ArchiveView

# 用于探测「仅内容加密」：错密码仍能通过 7z l 列目录
_PROBE_INVALID_PASSWORD = '__pk_invalid_probe_password__'
# 单个大文件：未压缩大小下限（50 MiB）
_LARGE_SINGLE_FILE_MIN_BYTES = 50 * 1024 * 1024
_CONSOLE_CHARSET_FLAG = '-sccUTF-8'

# Windows 下隐藏 7-Zip 子进程命令行窗口
_SUBPROCESS_FLAGS = {}
if sys.platform == 'win32':
    _SUBPROCESS_FLAGS['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)


def _decode_7z_text(data: bytes) -> str:
    if not data:
        return ''
    try:
        return data.decode('utf-8-sig')
    except UnicodeDecodeError:
        # 兼容旧版 7-Zip 或未接受 -sccUTF-8 的本地化输出。
        return data.decode('gbk', errors='replace')


def _method_is_store_encrypted(method: str) -> bool:
    """Copy 7zAES：无压缩仅加密，错密 7z t 须解密整块，验密极慢。"""
    if '7zAES' not in method:
        return False
    head = method.strip().split(None, 1)[0]
    return head == 'Copy'


_PAYLOAD_LOCK = threading.Lock()
_payload_cache = OrderedDict()


def clear_staged_payload():
    with _PAYLOAD_LOCK:
        while _payload_cache:
            _payload_cache.popitem()[1][0].cleanup()


@contextmanager
def _payload_file(path, recognition):
    # Seven-Zip's parser mode can select the wrong archive in a multi-format
    # carrier. Give it only the already-validated byte range.
    span = recognition.payload
    with _PAYLOAD_LOCK:
        if not recognition.matches_current_file(path):
            raise OSError('archive source changed')
        key = (path, recognition.fingerprint, span)
        if key not in _payload_cache:
            folder = os.environ.get('CHITOSE_PAYLOAD_TEMP') or tempfile.gettempdir()
            required = span.end - span.start
            while _payload_cache and (
                len(_payload_cache) >= 3 or required > shutil.disk_usage(folder).free
                or required + sum(k[2].end - k[2].start for k in _payload_cache) > 2 * 1024**3
            ):
                _payload_cache.popitem(last=False)[1][0].cleanup()
            if required > shutil.disk_usage(folder).free:
                raise OSError(f'隐写解压临时目录空间不足，需要 {required} 字节：{folder}')
            directory = tempfile.TemporaryDirectory(prefix='chitose-payload-', dir=folder)
            target = os.path.join(directory.name, f'payload.{span.format}')
            try:
                with open(path, 'rb') as source, open(target, 'xb') as destination:
                    source.seek(span.start)
                    remaining = span.end - span.start
                    while remaining:
                        pause_checkpoint()
                        block = source.read(min(1024 * 1024, remaining))
                        if not block:
                            raise OSError('archive source was truncated')
                        destination.write(block)
                        remaining -= len(block)
                if not recognition.matches_current_file(path):
                    raise OSError('archive source changed while reading')
            except BaseException:
                directory.cleanup()
                raise
            _payload_cache[key] = directory, target
        _payload_cache.move_to_end(key)
        yield _payload_cache[key][1], None if span.format == 'rar' else span.format


class SevenZDriver:
    def __init__(self, location_path=None, mmt: int = 0):
        if location_path is None:
            location_path = app_paths.seven_zip_exe()
        self.location_path = location_path
        self.work_dir = os.path.dirname(location_path) or None
        self.pause_exe = os.path.join(self.work_dir or '', '7z-pause.exe')
        self.native_pause_name = None
        self.mmt = max(0, int(mmt or 0))
        if not os.path.isfile(self.location_path):
            raise UnzipError(
                f'未找到 7-Zip：{self.location_path}。请重新打包或安装 7-Zip。'
            )

    def _append_open_flags(self, cmd: list, jap: bool, covered: bool,
                           format_type: str | None, *, multithread: bool = False):
        pause_checkpoint()
        cmd.append(_CONSOLE_CHARSET_FLAG)
        if jap:
            cmd.append('-mcp=932')
        if covered:
            cmd.append('-t#')
        elif format_type:
            cmd.append(f'-t{format_type}')
        if multithread and self.mmt > 0:
            cmd.append(f'-mmt={self.mmt}')

    def _unzip_wz_aes_zip(
        self,
        compress_file: str,
        output_path: str,
        password: str = '',
        output_file: str | None = None,
    ):
        if output_file:
            parent = output_file.split('\\')[0]
            if os.path.join(output_path, parent) == compress_file:
                parent += '(1)'
                output_path = os.path.join(output_path, parent)
        try:
            zip_wz_aes.extract(
                compress_file, output_path, password, member=output_file,
            )
        except zip_wz_aes.WzAesZipError as err:
            raise UnzipError(str(err)) from err
        return 0, password

    @staticmethod
    def _should_use_pyzipper(
        compress_file: str,
        covered: bool,
        recognition: ArchiveRecognition | None = None,
    ) -> bool:
        """pyzipper 仅处理单文件 WzAES ZIP；经典跨卷 ZIP 必须交给 7-Zip。"""
        if recognition is not None and recognition.matches_current_file(compress_file):
            return (
                not covered
                and recognition.backend is ExtractBackend.WZ_AES
                and not recognition.is_volume
            )
        return (
            not covered
            and not file_ops.is_volume_zip(compress_file, readonly=True)
            and file_ops.zip_uses_wz_aes(compress_file)
        )

    def unzip(self, compress_file: str, output_path: str, password: str = '', output_file: str = None,
              jap: bool = False,
              covered: bool = False, format_type: str | None = None,
              recognition: ArchiveRecognition | None = None,
              *, members: tuple[str, ...] | None = None, native_aes: bool = False,
              batch_threads: int = 1):
        if not compress_file:
            raise UnzipError('压缩文件未设置')
        if not output_path:
            raise UnzipError('输出路径未设置')
        if members is not None and (output_file or covered or (recognition and recognition.payload)):
            raise UnzipError('该压缩包无法按计划条目分批解压')
        if recognition and recognition.payload:
            try:
                with _payload_file(compress_file, recognition) as (source, kind):
                    return self.unzip(source, output_path, password, output_file, jap, False, kind)
            except OSError as err:
                raise UnzipError(str(err)) from err
        if not native_aes and self._should_use_pyzipper(compress_file, covered, recognition):
            if members is not None:
                try:
                    zip_wz_aes.extract(compress_file, output_path, password, members=members)
                except zip_wz_aes.WzAesZipError as err:
                    raise UnzipError(str(err)) from err
                return 0, password
            return self._unzip_wz_aes_zip(
                compress_file, output_path, password, output_file,
            )
        use_native_pause = self.native_pause_name and os.path.isfile(self.pause_exe)
        executable = self.pause_exe if use_native_pause else self.location_path
        stop = extraction_batch_stop()
        cmd = [executable, 'x', '-p{}'.format(password), '-y', '-aou']
        if output_file:
            cmd.extend(('-spd', '-ssc'))
            parent = output_file.split("\\")[0]
            if os.path.join(output_path, parent) == compress_file:
                parent += "(1)"
                output_path = os.path.join(output_path, parent)
        self._append_open_flags(
            cmd, jap, covered, format_type,
            multithread=output_file is None and members is None and stop is None,
        )
        if stop is not None and members is None:
            cmd.append('-mmt=1')
        cmd.append(f'-o{output_path}')
        if members is not None:
            listing = os.path.join(os.path.dirname(output_path), os.path.basename(output_path) + '.lst')
            with open(listing, 'x', encoding='utf-8', newline='\n') as handle:
                handle.write('\n'.join(members) + '\n')
            cmd.extend(('-spd', '-ssc', '-scsUTF-8', f'-mmt={batch_threads}', f'-i@{listing}'))
        cmd.extend(('--', compress_file))
        if output_file:
            cmd.append(output_file)

        launch_flags = dict(_SUBPROCESS_FLAGS)
        if use_native_pause:
            launch_flags['env'] = dict(os.environ, CHITOSE_7Z_PAUSE=self.native_pause_name)
        with native_pause_scope() if use_native_pause else nullcontext():
            pause_checkpoint()
            with subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                cwd=self.work_dir, close_fds=True, **launch_flags,
            ) as result:
                if stop is None:
                    out, err = result.communicate()
                else:
                    try:
                        while True:
                            try:
                                out, err = result.communicate(timeout=0.15)
                                break
                            except subprocess.TimeoutExpired:
                                if stop.is_set():
                                    raise ExtractionBatchStopped()
                    finally:
                        if result.poll() is None:
                            result.kill()
                            result.communicate()
        out_msg = _decode_7z_text(out) if out else ''
        err_msg = _decode_7z_text(err) if err else ''
        combined_msg = '\n'.join(
            message for message in (err_msg, out_msg) if message
        )
        if result.returncode and "Cannot delete output file" in combined_msg:
            raise CannotDeleteOutputFile(combined_msg)
        if re.search(r'^No files to process\s*$', combined_msg, re.M):
            raise NoFile2ProcessError(combined_msg)
        if result.returncode and "Wrong password" in combined_msg:
            raise UnzipError(combined_msg)
        if err:
            raise UnzipError(err_msg)
        if result.returncode != 0:
            raise UnzipError(combined_msg or f'7-Zip 退出码 {result.returncode}')
        return result.returncode, password

    def get_namelist(self, compress_file: str, password: str = '', jap: bool = False, covered: bool = False,
                     format_type: str | None = None,
                     recognition: ArchiveRecognition | None = None, *, listing_output: str | None = None):
        span = recognition.payload if recognition else None
        if span and not recognition.matches_current_file(compress_file):
            raise GetNamelistError('archive source changed')
        entries = None
        read_zip_directory = (
            not jap and not covered and format_type in (None, 'zip')
            and ((recognition and recognition.is_direct_archive
                  and recognition.actual_format == 'zip' and not recognition.is_volume)
                 or (recognition is None and format_type == 'zip'))
        )
        checked_zip_encoding = False
        if read_zip_directory or (span and span.format == 'zip' and not jap):
            # Inspect the original ZIP name bytes before 7-Zip converts them.
            try:
                with ExitStack() as stack:
                    source = compress_file
                    if span:
                        stream = stack.enter_context(open(compress_file, 'rb'))
                        source = stack.enter_context(ArchiveView(stream, span.start, span.end))
                    archive = stack.enter_context(zipfile.ZipFile(source))
                    members = archive.infolist()
                    if zip_wz_aes.uses_cp932_names(members):
                        raise JapDecodeError('ZIP 文件名使用 CP932')
                    checked_zip_encoding = True
                    if all(item.filename.isascii() or item.flag_bits & 0x800 for item in members):
                        entries = [{
                            'Path': item.orig_filename,
                            'Size': str(item.file_size),
                            'Packed Size': str(item.compress_size),
                            'Folder': '+' if item.is_dir() else '-',
                            'Encrypted': '+' if item.flag_bits & 1 else '-',
                            **({'Symbolic Link': '+'}
                               if (item.external_attr >> 28) == 0xA else {}),
                        } for item in members]
            except (OSError, zipfile.BadZipFile, UnicodeError, ValueError):
                pass
        if entries is None and span:
            try:
                with _payload_file(compress_file, recognition) as (source, kind):
                    return self.get_namelist(source, password, jap, False, kind)
            except OSError as err:
                raise GetNamelistError(str(err)) from err
        if entries is None:
            if listing_output is not None:
                output = listing_output
            else:
                cmd = [self.location_path, 'l', '-slt', compress_file, f'-p{password}']
                self._append_open_flags(cmd, jap, covered, format_type)
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    cwd=self.work_dir, close_fds=True, **_SUBPROCESS_FLAGS)
                out, err = proc.communicate()
                output = _decode_7z_text(out)
                if proc.returncode or err:
                    msg = (_decode_7z_text(err) + '\n' + output).strip()
                    raise GetNamelistError(f'获取文件list错误:{msg}')
            lines = output.split('\n')
            entries = []
            entry = None
            for line in lines:
                line = line.removesuffix('\r')
                if line == '----------':
                    entry = {}
                elif entry is not None and line.startswith('Path = '):
                    if 'Path' in entry:
                        entries.append(entry)
                    entry = {'Path': line[7:]}
                elif entry is not None:
                    key, sep, value = line.partition(' = ')
                    if sep:
                        entry[key] = value
            if entry and 'Path' in entry:
                entries.append(entry)

        names = []
        normalized = set()
        selective = True
        size = packed = 0
        encrypted = False
        encrypted_entries = []
        batch_entries = []
        for entry in entries:
            name = entry['Path']
            if not jap and not checked_zip_encoding and file_ops.encode_detect(name):
                raise JapDecodeError(f'文件名乱码:{name}')
            key = name.replace('\\', '/').rstrip('/').casefold()
            if key in normalized or any(char in name for char in '\r\n\0*?'):
                selective = False
            normalized.add(key)
            attributes = entry.get('Attributes', '')
            if any(key in entry for key in ('Symbolic Link', 'Hard Link', 'Alternate Stream')):
                selective = False
            if entry.get('Folder') == '+' or attributes.startswith('D'):
                batch_entries.append((name, None, None))
                continue
            names.append(name)
            entry_encrypted = entry.get('Encrypted') == '+' or 'AES' in entry.get('Method', '')
            encrypted |= entry_encrypted
            entry_size, packed_size = entry.get('Size', ''), entry.get('Packed Size', '')
            if entry_size.isascii() and entry_size.isdecimal():
                unpacked_size = int(entry_size)
                size += unpacked_size
                batch_entries.append((name, unpacked_size, entry.get('Block')))
                if entry_encrypted and unpacked_size:
                    encrypted_entries.append((unpacked_size, name))
            else:
                selective = False
            packed += int(packed_size) if packed_size.isascii() and packed_size.isdecimal() else 0
        encrypted |= bool(recognition and recognition.matches_current_file(compress_file)
                          and recognition.password_required)
        return names, {
            'encrypted': encrypted,
            'selective': selective,
            'manifest': tuple((name, length) for name, length, _ in batch_entries if length is not None),
            'member_count': len(names),
            'batch_entries': batch_entries if selective else (),
            'encrypted_member': min(encrypted_entries)[1] if selective and encrypted_entries else None,
            'all_files_encrypted': bool(names) and len(encrypted_entries) == len(names),
            'size': size,
            'compressed': packed,
            'compression_ratio': round(packed / size * 100, 2) if size else 0,
        }

    def test_archive(self, compress_file: str, password: str = '', jap: bool = False,
                     covered: bool = False, format_type: str | None = None,
                     recognition: ArchiveRecognition | None = None,
                     *, member: str | None = None) -> tuple[bool, str]:
        """运行 7z t 校验压缩包结构/完整性（比 7z l 更严格）。"""
        if recognition and recognition.payload:
            try:
                with _payload_file(compress_file, recognition) as (source, kind):
                    return self.test_archive(source, password, jap, False, kind, member=member)
            except OSError as err:
                return False, str(err)
        if self._should_use_pyzipper(compress_file, covered, recognition):
            ok, msg = zip_wz_aes.test_password(compress_file, password)
            return ok, msg
        cmd = [self.location_path, 't', f'-p{password}']
        self._append_open_flags(cmd, jap, covered, format_type, multithread=False)
        if member is not None:
            cmd.extend(('-spd', '-ssc'))
        cmd.extend(('--', compress_file))
        if member is not None:
            cmd.append(member)
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=self.work_dir, close_fds=True, **_SUBPROCESS_FLAGS)
        out, err = proc.communicate()
        err_text = _decode_7z_text(err) if err else ''
        out_text = _decode_7z_text(out) if out else ''
        combined = (err_text + '\n' + out_text).strip()
        if proc.returncode != 0:
            return False, combined or f'7-Zip test exit {proc.returncode}'
        if member is not None and (
            re.search(r'^No files to process\s*$', combined, re.M) or re.search(r'^Size:[ \t]+0\s*$', combined, re.M)
        ):
            return False, combined
        if re.search(r'^(?:ERRORS?[: ]|Wrong password\b|Headers Error\b|Can not open\b)', combined, re.M):
            return False, combined
        return True, combined

    def probe_content_encrypted_single_block(
        self,
        compress_file: str,
        password: str = '',
        jap: bool = False,
        covered: bool = False,
        format_type: str | None = None,
    ) -> dict:
        """
        识别 7z 特殊压缩包，须同时满足：
        1. 能列目录：空/错密码下 7z l 仍可列出相同内容（仅内容加密）
        2. Blocks = 1
        3. 单个大文件：包内仅 1 个文件，且 Size >= 50 MiB
        4. Copy 7zAES：无压缩存储加密，错密验密须解密整块（极慢）
        """
        result = {
            'content_encrypted_solid': False,
            'encrypted': False,
            'solid': False,
            'blocks': None,
            'file_count': 0,
            'file_size': None,
            'store_encrypted': False,
            'content_only_encryption': False,
            'listable_without_password': False,
            'header_password_required': False,
        }
        cmd = [self.location_path, 'l', '-slt', '-p{}'.format(password), compress_file]
        self._append_open_flags(cmd, jap, covered, format_type, multithread=False)
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=self.work_dir, close_fds=True, **_SUBPROCESS_FLAGS)
        out, err = proc.communicate()
        if proc.returncode != 0:
            diagnostic = (_decode_7z_text(err) + '\n' + _decode_7z_text(out)).casefold()
            result['header_password_required'] = (
                not covered and 'wrong password' in diagnostic and 'encrypted archive' in diagnostic
            )
            return result
        out_text = _decode_7z_text(out) if out else ''
        if not out_text.strip():
            return result

        solid = False
        blocks: int | None = None
        encrypted = False
        method_has_aes = False
        archive_method = ''
        file_methods: list[str] = []
        file_sizes: list[int] = []
        in_file_section = False
        for line in out_text.splitlines():
            stripped = line.strip()
            if stripped == '----------':
                in_file_section = True
                continue
            if stripped.startswith('Solid ='):
                solid = stripped.split('=', 1)[1].strip() == '+'
            elif stripped.startswith('Blocks ='):
                try:
                    blocks = int(stripped.split('=', 1)[1].strip())
                except ValueError:
                    blocks = None
            elif stripped.startswith('Method ='):
                method_value = stripped.split('=', 1)[1].strip()
                if in_file_section:
                    file_methods.append(method_value)
                else:
                    archive_method = method_value
                if '7zAES' in method_value:
                    method_has_aes = True
            elif stripped.startswith('Encrypted ='):
                if stripped.split('=', 1)[1].strip() == '+':
                    encrypted = True
            elif '7zAES' in stripped:
                method_has_aes = True
            elif in_file_section and stripped.startswith('Size ='):
                try:
                    file_sizes.append(int(stripped.split('=', 1)[1].strip()))
                except ValueError:
                    pass

        if len(file_methods) == 1:
            store_encrypted = _method_is_store_encrypted(file_methods[0])
        else:
            store_encrypted = _method_is_store_encrypted(archive_method)
        result['store_encrypted'] = store_encrypted

        result['encrypted'] = encrypted or method_has_aes
        result['solid'] = solid
        result['blocks'] = blocks
        result['file_count'] = len(file_sizes)
        result['file_size'] = file_sizes[0] if len(file_sizes) == 1 else None
        if not result['encrypted']:
            if not password and not covered and not err and in_file_section and file_sizes:
                result['plain_listing'] = out_text
            return result

        try:
            namelist_empty, _info = self.get_namelist(
                compress_file, '', jap, covered, format_type, listing_output=out_text,
            )
        except GetNamelistError:
            return result

        if not namelist_empty:
            return result

        try:
            namelist_wrong, _info = self.get_namelist(
                compress_file, _PROBE_INVALID_PASSWORD, jap, covered, format_type,
            )
        except GetNamelistError:
            return result

        listable = bool(namelist_wrong) and set(namelist_wrong) == set(namelist_empty)
        result['listable_without_password'] = listable
        result['content_only_encryption'] = listable
        if not listable:
            return result

        if not password and not covered and not err:
            result['content_listing'] = out_text
        single_large_file = (
            len(file_sizes) == 1
            and file_sizes[0] >= _LARGE_SINGLE_FILE_MIN_BYTES
        )
        result['content_encrypted_solid'] = (
            blocks == 1 and single_large_file and store_encrypted
        )
        return result


class JapDecodeError(Exception):
    def __init__(self, error_info):
        super(JapDecodeError, self).__init__(error_info)
        self.error_info = error_info

    def __str__(self):
        return self.error_info


class GetNamelistError(Exception):
    def __init__(self, error_info):
        super(GetNamelistError, self).__init__(error_info)
        self.error_info = error_info

    def __str__(self):
        return self.error_info


class UnzipError(Exception):
    def __init__(self, error_info):
        super(UnzipError, self).__init__(error_info)
        self.error_info = error_info

    def __str__(self):
        return self.error_info


class NoFile2ProcessError(EOFError):
    def __init__(self, error_info):
        super(NoFile2ProcessError, self).__init__(error_info)
        self.error_info = error_info

    def __str__(self):
        return self.error_info


class CannotDeleteOutputFile(EOFError):
    def __init__(self, error_info):
        super(CannotDeleteOutputFile, self).__init__(error_info)
        self.error_info = error_info

    def __str__(self):
        return self.error_info


def is_password_error_message(message: str) -> bool:
    if not message:
        return False
    markers = (
        'Wrong password',
        'CRC Failed',
        'Data Error in encrypted',
        'password is incorrect',
    )
    return any(marker in message for marker in markers)
