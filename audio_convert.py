"""WAV/AIF 等无损源文件转 FLAC（优先使用内置 flac.exe，特殊 WAV 回退 ffmpeg）。"""
from __future__ import annotations

import os
import file_safety
import shutil
import struct
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from collections import Counter
from workflow_pause import process_files
from threading import Lock
from typing import Callable

import app_paths

_WAVE_FORMAT_PCM = 1
_WAVE_FORMAT_IEEE_FLOAT = 3

# Windows 下隐藏 flac / ffmpeg 子进程命令行窗口
_SUBPROCESS_FLAGS: dict = {}
if sys.platform == 'win32':
    _SUBPROCESS_FLAGS['creationflags'] = getattr(subprocess, 'CREATE_NO_WINDOW', 0x08000000)


@dataclass(frozen=True)
class ConvertConfig:
    source_extensions: tuple[str, ...] = ('.wav', '.aif', '.aiff')
    flac_compression: int = 5
    delete_source: bool = True
    flac_path: str = ''
    ffmpeg_fallback_path: str = ''
    max_workers: int = 4


def _clamp_workers(value: int | str | None, default: int = 4) -> int:
    try:
        workers = int(value if value is not None else default)
    except (TypeError, ValueError):
        workers = default
    return max(1, min(32, workers))


def _thread_safe_log(log: Callable[[str], None] | None, lock: Lock) -> Callable[[str], None] | None:
    if log is None:
        return None

    def _log(message: str):
        with lock:
            log(message)

    return _log


def _config_value(config: ConvertConfig | dict, key: str, default='') -> str:
    if isinstance(config, dict):
        return str(config.get(key) or default)
    return str(getattr(config, key, default) or default)


def resolve_flac(custom_path: str = '') -> str | None:
    custom = (custom_path or '').strip()
    if custom:
        if os.path.isfile(custom):
            return custom
        return None
    bundled = app_paths.flac_exe()
    if bundled and os.path.isfile(bundled):
        return bundled
    return shutil.which('flac')


def resolve_ffmpeg_fallback(custom_path: str = '') -> str | None:
    custom = (custom_path or '').strip()
    if custom:
        if os.path.isfile(custom):
            return custom
        return None
    bundled = app_paths.ffmpeg_minimal_exe()
    if bundled and os.path.isfile(bundled):
        return bundled
    return shutil.which('ffmpeg')


def _wav_format_tag(path: str) -> int | None:
    try:
        with open(path, 'rb') as handle:
            if handle.read(4) != b'RIFF':
                return None
            handle.read(4)
            if handle.read(4) != b'WAVE':
                return None
            while True:
                chunk_id = handle.read(4)
                if len(chunk_id) < 4:
                    return None
                size_bytes = handle.read(4)
                if len(size_bytes) < 4:
                    return None
                chunk_size = struct.unpack('<I', size_bytes)[0]
                if chunk_id == b'fmt ':
                    header = handle.read(2)
                    if len(header) < 2:
                        return None
                    return struct.unpack('<H', header)[0]
                handle.seek(chunk_size + (chunk_size % 2), 1)
    except OSError:
        return None
    return None


def _needs_ffmpeg_for_source(path: str) -> bool:
    ext = os.path.splitext(path)[1].lower()
    if ext != '.wav':
        return False
    tag = _wav_format_tag(path)
    return tag is not None and tag != _WAVE_FORMAT_PCM


def _subprocess_detail(result: subprocess.CompletedProcess[str]) -> str:
    text = (result.stderr or result.stdout or '').strip()
    if not text:
        return ''
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in reversed(lines):
        if line.upper().startswith('ERROR:'):
            return line
    return lines[-1]


def find_convertible_files(root: str, extensions: tuple[str, ...]) -> list[str]:
    if not root:
        return []
    file_safety.require_plain(root)
    ext_set = {ext.lower() for ext in extensions}
    if os.path.isfile(root):
        return [root] if os.path.splitext(root)[1].lower() in ext_set else []
    if not os.path.isdir(root):
        return []
    files: list[str] = []
    for dirpath, _, filenames in file_safety.walk(root):
        for filename in filenames:
            _, ext = os.path.splitext(filename)
            if ext.lower() in ext_set:
                files.append(os.path.join(dirpath, filename))
    return sorted(files)


def _convert_with_ffmpeg(
        source: str,
        temp_path: str,
        *,
        ffmpeg: str,
        compression_level: int,
        log: Callable[[str], None] | None = None,
) -> bool:
    cmd = [
        ffmpeg,
        '-hide_banner',
        '-loglevel', 'warning',
        '-y',
        '-i', source,
        '-vn',
        '-sn',
        '-dn',
        '-map_metadata', '-1',
        '-c:a', 'flac',
        '-compression_level', str(compression_level),
        temp_path,
    ]
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        **_SUBPROCESS_FLAGS,
    )
    if result.returncode != 0:
        if log:
            detail = _subprocess_detail(result)
            log(
                f'ffmpeg 转换失败："{os.path.normpath(source)}"'
                + (f'：{detail}' if detail else '')
            )
        return False
    return True


def _convert_with_flac(
        source: str,
        temp_path: str,
        *,
        flac: str,
        compression_level: int,
        log: Callable[[str], None] | None = None,
) -> bool:
    level = max(0, min(int(compression_level), 12))
    cmd = [
        flac,
        '--force',
        f'--compression-level-{level}',
        '-o', temp_path,
        source,
    ]
    result = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        **_SUBPROCESS_FLAGS,
    )
    if result.returncode != 0:
        if log:
            detail = _subprocess_detail(result)
            log(
                f'flac 转换失败："{os.path.normpath(source)}"'
                + (f'：{detail}' if detail else '')
            )
        return False
    return True


def _publish_flac(temp_path, target):
    # Windows rename fails if the destination exists. On POSIX use an exclusive link.
    if os.name == 'nt':
        os.rename(temp_path, target)
    else:
        os.link(temp_path, target)


def _identity(path):
    info = os.stat(path)
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


_RECYCLE_LOCK = Lock()


def _riff_info(stream, chunk, tags):
    names = {b'INAM': 'title', b'IART': 'artist', b'IPRD': 'album', b'ITRK': 'tracknumber',
             b'ICMT': 'comment', b'ICRD': 'date', b'IGNR': 'genre', b'ISFT': 'encodedby',
             b'ICOP': 'copyright'}
    stream.seek(chunk.data_offset)
    end = chunk.data_offset + chunk.data_size
    if stream.read(4) != b'INFO':
        return
    while stream.tell() < end:
        key, size = struct.unpack('<4sI', stream.read(8))
        if size > 1048576 or stream.tell() + size > end:
            return
        raw = stream.read(size).rstrip(b'\0')
        if size % 2:
            stream.read(1)
        if key not in names:
            continue
        tags.setdefault(names[key], []).append(raw.decode('utf-8'))


def _stream_matches(source, target):
    """Read stream headers only. Never decode the FLAC or scan its tags here."""
    from mutagen.wave import WaveStreamInfo
    from mutagen.aiff import AIFFInfo
    from mutagen.flac import StreamInfo

    reader = WaveStreamInfo if source.lower().endswith('.wav') else AIFFInfo
    with open(source, 'rb') as stream:
        info = reader(stream)
    with open(target, 'rb') as stream:
        if stream.read(4) != b'fLaC':
            return False
        block = stream.read(4)
        if len(block) != 4 or block[0] & 127 or block[1:] != bytes((0, 0, 34)):
            return False
        result = StreamInfo(stream)
    return (info.channels == result.channels and info.sample_rate == result.sample_rate
            and round(info.length * info.sample_rate) == result.total_samples
            and info.bits_per_sample <= result.bits_per_sample)


def _copy_metadata(source, target):
    """Best-effort tag transfer for standalone conversions."""
    from mutagen.wave import WAVE
    from mutagen.aiff import AIFF
    from mutagen._riff import RiffFile
    from mutagen.flac import FLAC, Picture
    wav = source.lower().endswith('.wav')
    audio = (WAVE if wav else AIFF)(source)
    tags = {}
    if wav:
        with open(source, 'rb') as stream:
            for chunk in RiffFile(stream).root.subchunks():
                if chunk.id.lower() == 'list':
                    _riff_info(stream, chunk, tags)
    if not audio.tags and not tags:
        return
    fields = {'TIT2':'title', 'TPE1':'artist', 'TPE2':'albumartist', 'TALB':'album',
              'TRCK':'tracknumber', 'TPOS':'discnumber', 'TCON':'genre', 'TDRC':'date',
              'TCOM':'composer', 'TCOP':'copyright', 'USLT':'unsyncedlyrics'}
    pictures = []
    for frame in (audio.tags or {}).values():
        key = fields.get(frame.FrameID)
        if frame.FrameID == 'APIC':
            picture = Picture()
            for attr in ('mime', 'type', 'desc', 'data'):
                setattr(picture, attr, getattr(frame, attr))
            pictures.append(picture)
            continue
        if frame.FrameID == 'SYLT' and frame.format == 2:
            key = 'lyrics'
            values = ['\n'.join(f'[{ms//60000:02}:{ms//1000%60:02}.{ms%1000:03}]{text}'
                                for text, ms in frame.text)]
        elif key:
            values = [frame.text] if isinstance(frame.text, str) else list(map(str, frame.text))
        elif frame.FrameID == 'TXXX' and frame.desc.isascii() and '=' not in frame.desc and frame.desc:
            key = frame.desc.lower()
            if key in fields.values() or key == 'lyrics':
                key = 'id3_txxx_' + key
            values = list(map(str, frame.text))
        else:
            continue
        tags.setdefault(key, []).extend(values)
    if 'unsyncedlyrics' in tags:
        tags.setdefault('lyrics', tags['unsyncedlyrics'])
    if not tags and not pictures:
        return
    result = FLAC(target)
    for key, values in tags.items():
        result[key] = values
    if pictures:
        result.clear_pictures()
        for picture in pictures:
            result.add_picture(picture)
    result.save()


def convert_to_flac(
        source: str,
        *,
        flac: str,
        ffmpeg: str | None = None,
        compression_level: int = 5,
        delete_source: bool = True,
        log: Callable[[str], None] | None = None,
        recycle_source=None,
        copy_tags=True,
        skipped=None,
) -> str | None:
    """将单个音频文件转为 FLAC，成功返回输出路径。"""
    if not os.path.isfile(source):
        return None
    base, _ = os.path.splitext(source)
    target = base + '.flac'
    if os.path.normcase(source) == os.path.normcase(target):
        return None
    file_safety.require_plain(source)
    file_safety.require_plain(target)
    if os.path.lexists(target):
        valid = False
        if os.path.isfile(target):
            with open(target, 'rb') as existing:
                valid = existing.read(4) == b'fLaC'
        if log:
            label = '目标已存在，保留源文件，跳过' if valid else '已有目标无效，已保留源文件和目标'
            log(f'{label}："{target}"')
        if valid and skipped is not None:
            skipped.append(target)
        return target if valid else None

    original = _identity(source)
    temp_dir = os.path.dirname(source) or '.'
    fd, temp_path = tempfile.mkstemp(suffix='.flac', dir=temp_dir)
    os.close(fd)
    try:
        use_ffmpeg = _needs_ffmpeg_for_source(source)
        ok = False
        if use_ffmpeg:
            if ffmpeg:
                if log:
                    tag = _wav_format_tag(source)
                    if tag == _WAVE_FORMAT_IEEE_FLOAT:
                        log(
                            '检测到 float WAV，改用 ffmpeg 转换："{}"'.format(
                                os.path.normpath(source),
                            )
                        )
                ok = _convert_with_ffmpeg(
                    source,
                    temp_path,
                    ffmpeg=ffmpeg,
                    compression_level=compression_level,
                    log=log,
                )
            elif log:
                tag = _wav_format_tag(source)
                log(
                    'flac 不支持该 WAV 编码（format type {}），且未找到 ffmpeg："{}"'.format(
                        tag if tag is not None else '?',
                        os.path.normpath(source),
                    )
                )
        else:
            ok = _convert_with_flac(
                source,
                temp_path,
                flac=flac,
                compression_level=compression_level,
                log=log,
            )
            if not ok and ffmpeg:
                if log:
                    log(
                        'flac 转换失败，尝试 ffmpeg 回退："{}"'.format(
                            os.path.normpath(source),
                        )
                    )
                ok = _convert_with_ffmpeg(
                    source,
                    temp_path,
                    ffmpeg=ffmpeg,
                    compression_level=compression_level,
                    log=log,
                )

        if not ok:
            return None
        file_safety.require_plain(source)
        with open(temp_path, 'rb') as encoded_file:
            if encoded_file.read(4) != b'fLaC':
                return None
        source = os.fspath(source)
        if copy_tags:
            try:
                _copy_metadata(source, temp_path)
            except Exception as err:
                if log:
                    log(f'无法迁移部分标签：{err}')
        complete = True
        if delete_source:
            try:
                complete = _stream_matches(source, temp_path)
            except Exception:
                complete = False
        encoded = _identity(temp_path)
        if not encoded[2] or original != _identity(source):
            if log:
                log(f'源文件发生变化或转换结果为空，已保留源文件：{source}')
            return None
        try:
            _publish_flac(temp_path, target)
        except FileExistsError:
            if log:
                log(f'目标已被其他任务创建，已保留源文件：{source}')
            return None
        if delete_source:
            file_safety.require_plain(source)
            file_safety.require_plain(target)
            if encoded != _identity(target) or original != _identity(source):
                if log:
                    log(f'提交期间文件发生变化，已保留源文件：{source}')
                return None
            try:
                if not complete or file_safety.has_extra_streams(source) or os.stat(source).st_nlink != 1:
                    if log:
                        log(f'音频参数不匹配、存在附加数据流或硬链接，已保留源文件：{source}')
                elif recycle_source:
                    with _RECYCLE_LOCK:
                        if original != _identity(source) or encoded != _identity(target) or not recycle_source(source):
                            raise OSError('回收源文件失败或文件已变化')
                else:
                    os.remove(source)
            except OSError as err:
                if log:
                    log(
                        '转换已完成，但删除源文件失败，已保留源文件：'
                        f'"{os.path.normpath(source)}"：{err}'
                    )
        if log:
            log(f'已转换："{os.path.normpath(source)}" -> "{os.path.normpath(target)}"')
        return target
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass


def convert_work_folder(
        root: str,
        config: ConvertConfig | dict,
        *,
        log: Callable[[str], None] | None = None,
        recycle_source=None,
        pending_files=None,
        copy_tags=True,
        skipped=None,
        tools=None,
) -> tuple[int, int]:
    """转换作品目录内全部可转换文件，返回 (成功数, 总数)。"""
    if isinstance(config, dict):
        cfg = ConvertConfig(
            source_extensions=tuple(config.get('source_extensions') or ConvertConfig.source_extensions),
            flac_compression=int(config.get('flac_compression', 5)),
            delete_source=bool(config.get('delete_source', True)),
            flac_path=_config_value(config, 'flac_path'),
            ffmpeg_fallback_path=_config_value(
                config,
                'ffmpeg_fallback_path',
                config.get('ffmpeg_path', '') if isinstance(config, dict) else '',
            ),
            max_workers=_clamp_workers(config.get('max_workers', 4)),
        )
    else:
        cfg = config

    flac_bin, ffmpeg_bin = tools or (
        resolve_flac(cfg.flac_path), resolve_ffmpeg_fallback(cfg.ffmpeg_fallback_path))
    if not flac_bin:
        if log:
            log('未找到 flac。请运行 prototype-gpui/build.ps1 打包内置版本，或在 config.yaml 的 audio_convert.flac_path 指定路径')
        return 0, 0

    files = pending_files if pending_files is not None else find_convertible_files(root, cfg.source_extensions)
    if not files:
        return 0, 0

    total = len(files)
    targets = Counter(os.path.normcase(os.path.splitext(path)[0]) for path in files)
    conflicts = [path for path in files if targets[os.path.normcase(os.path.splitext(path)[0])] > 1]
    if conflicts:
        if log:
            log('多个源文件对应同一 FLAC，已保留并跳过：' + ' | '.join(conflicts))
        blocked = set(conflicts)
        files = [path for path in files if path not in blocked]
        if not files:
            return 0, total

    needs_ffmpeg = not tools and not ffmpeg_bin and any(_needs_ffmpeg_for_source(path) for path in files)
    if needs_ffmpeg and not ffmpeg_bin and log:
        log(
            '目录内存在 flac 不支持的 WAV（如 32-bit float），'
            '请运行 scripts/build_minimal_ffmpeg.ps1 自编译内置 ffmpeg，'
            '或在 audio_convert.ffmpeg_fallback_path 指定 ffmpeg 路径'
        )

    workers = min(_clamp_workers(cfg.max_workers), len(files))
    log_lock = Lock()
    safe_log = _thread_safe_log(log, log_lock)

    def _convert_one(path: str) -> bool:
        return convert_to_flac(
            path,
            flac=flac_bin,
            ffmpeg=ffmpeg_bin,
            compression_level=cfg.flac_compression,
            delete_source=cfg.delete_source,
            recycle_source=recycle_source,
            copy_tags=copy_tags,
            skipped=skipped,
            log=safe_log,
        ) is not None

    if workers > 1 and log:
        log(f'并行转flac：{len(files)} 个文件，{workers} 线程')
    ok = sum(process_files(files, workers, _convert_one, safe_log, '转flac'))
    return ok, total
