"""Read, convert and match timed lyric sidecars."""
from __future__ import annotations

import codecs
from dataclasses import dataclass
from html import escape, unescape
from html.entities import html5
import os
import file_safety
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Callable
import re

import chardet

from workflow_pause import pause_checkpoint

FORMATS = ('lrc', 'srt', 'vtt')
_AUDIO_SUFFIXES = {'.mp3', '.flac', '.wav', '.wave', '.m4a', '.aac', '.ogg', '.opus',
                   '.wma', '.aif', '.aiff', '.alac', '.mp4', '.mkv', '.webm'}
_TIME = r'(?:\d+:)?\d{1,2}:\d{2}[.,]\d{1,3}'
_RANGE = re.compile(rf'^\s*({_TIME})\s*-->\s*({_TIME})(?:\s+.*)?$')
_LRC_TIME = re.compile(r'\[(\d+:\d{2}(?::\d{2}\.\d{1,3}|[.:]\d{1,3})?)\]')
_LRC_PREFIX = re.compile(rf'(?:\A|(?<=[\r\n]))[ \t]*(?:{_LRC_TIME.pattern}[ \t]*)+')
_LRC_CENTISECONDS = re.compile(r'\d+:\d{2}\.\d{2}')
_LRC_OFFSET = re.compile(r'^\s*\[offset\s*:\s*([+-]?\d+)\]\s*$', re.I | re.M)
_MARKUP = re.compile(r'</?(?:[bius]|font|c|v|lang|ruby|rt)(?:[. ][^<>]*)?>|<\d[\d:.,]*>', re.I)
_VTT_READING = re.compile(r'<rt(?:[. ][^<>]*)?>.*?</rt\s*>', re.I | re.S)


@dataclass(frozen=True)
class Cue:
    start: int
    end: int | None
    text: str


def format_of(path: Path) -> str | None:
    suffix = path.suffix.lower().lstrip('.')
    if suffix == 'vvt':
        return 'vtt'
    return suffix if suffix in FORMATS else None


def _decode(raw: bytes) -> str:
    if raw.startswith((b'\xff\xfe\x00\x00', b'\x00\x00\xfe\xff')):
        return raw.decode('utf-32')
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        return raw.decode('utf-16')
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        detected = chardet.detect(raw).get('encoding')
    # Short Japanese lyrics can be misidentified as EBCDIC. A decoder must
    # preserve the ASCII timing syntax already visible in the source bytes.
    timing = re.search(rb'\[\d+:\d{2}|-->', raw)
    for encoding in dict.fromkeys(filter(None, (detected, 'cp932', 'gb18030'))):
        try:
            text = raw.decode(encoding)
            if timing and timing[0].decode('ascii') not in text:
                continue
            return text
        except (UnicodeError, LookupError):
            continue
    raise ValueError('无法识别歌词文本编码')


def _milliseconds(timestamp: str) -> int:
    clock, _, fraction = timestamp.replace(',', '.').partition('.')
    components = [int(value) for value in clock.split(':')]
    return sum(value * 60 ** index for index, value in enumerate(reversed(components))) * 1000 + int(fraction.ljust(3, '0'))


def _lrc_milliseconds(timestamp: str) -> int:
    # MM:SS:ff uses a colon for fractions, while HH:MM:SS.ff includes hours.
    if timestamp.count(':') == 2 and '.' not in timestamp:
        clock, fraction = timestamp.rsplit(':', 1)
        timestamp = f'{clock}.{fraction}'
    return _milliseconds(timestamp)


_ENTITY = re.compile(r'&(#(?:[xX][0-9a-fA-F]+|[0-9]+)|[a-zA-Z][a-zA-Z0-9]*);')


def _decode_entity(match):
    name = match[1]
    if not name.startswith('#'):
        return html5.get(name + ';', match[0])
    digits = name[2:] if name[1] in 'xX' else name[1:]
    if len(digits) > 7:
        return match[0]
    value = unescape(match[0])
    return value if value and value != '\ufffd' else match[0]


def _plain(text: str) -> str:
    return _ENTITY.sub(_decode_entity, _MARKUP.sub('', text)).strip()


def identify_head(path: Path, head: bytes) -> str | None:
    fmt = format_of(path)
    if fmt is None or not head:
        return None
    try:
        text = _decode(head)
    except ValueError:
        return None
    lines = text.splitlines()
    if fmt == 'vtt':
        return fmt if lines and lines[0].split()[:1] == ['WEBVTT'] else None
    if fmt == 'lrc':
        return fmt if any(_LRC_TIME.match(line.lstrip()) for line in lines) else None
    return fmt if any(_RANGE.fullmatch(line) for line in lines) else None


def _merged_cue(body):
    for pos, line in enumerate(body):
        if _RANGE.fullmatch(line):
            return True
        clocks = re.finditer(r'(?<!\d)(?:\d+:)?\d{1,2}:\d{2}(?:[.,]\d+)?', line)
        first, second = next(clocks, None), next(clocks, None)
        if not second or line[:first.start()].strip():
            continue
        if pos and body[pos-1].strip().isdecimal():
            return True
        # A missing or damaged separator still counts, prose between clocks does not.
        between = line[first.end():second.start()]
        if (not re.search(r'\w', between)
                and all(re.search(r'[.,]\d+$', stamp[0]) for stamp in (first, second))):
            return True
    return False


def read_cues(path: Path, *, strict=False) -> list[Cue]:
    kind = format_of(path)
    if kind is None:
        raise ValueError('不支持的歌词格式')
    text = _decode(path.read_bytes())
    cues = []
    invalid = 0
    if kind == 'lrc':
        found = _LRC_OFFSET.search(text)
        offset = int(found[1]) if found else 0
        clear_times = set()
        for line in text.splitlines():
            matched = []
            end = 0
            for stamp in _LRC_TIME.finditer(line):
                if line[end:stamp.start()].strip():
                    break
                matched.append(stamp)
                end = stamp.end()
            if not matched:
                if line.strip() and not line.lstrip().startswith(('#', ';', '//')) and not re.fullmatch(r'\s*\[[a-zA-Z][\w-]*:.*\]\s*', line):
                    invalid += 1
                continue
            content = _plain(line[end:])
            for stamp in matched:
                start = max(0, _lrc_milliseconds(stamp[1]) + offset)
                if content:
                    cues.append(Cue(start, None, content))
                elif not line[end:].strip():
                    clear_times.add(start)
        if clear_times:
            times = sorted(clear_times | {cue.start for cue in cues})
            cue_ends = {start: end for start, end in zip(times, times[1:]) if end in clear_times}
            combined = []
            for cue in sorted(cues, key=lambda cue: cue.start):
                end = cue_ends.get(cue.start)
                content = cue.text
                if end is not None and combined and combined[-1].start == cue.start:
                    content = combined.pop().text + '\n' + content
                combined.append(Cue(cue.start, end, content))
            cues = combined
    else:
        groups = re.split(r'\n[ \t]*\n', text.replace('\r\n', '\n').replace('\r', '\n').rstrip())
        # Only a standalone trailing credit, never timed text or an interior block.
        if kind == 'vtt' and re.fullmatch(r'Telegram@[A-Za-z0-9_]{5,32}', groups[-1].strip()):
            groups.pop()
        for group in groups:
            lines = group.strip().splitlines()
            if not lines:
                continue
            if kind == 'vtt' and lines[0].startswith(('NOTE ', 'NOTE\t')) or (
                kind == 'vtt' and lines[0] in ('NOTE', 'STYLE', 'REGION')
            ):
                continue
            if kind == 'vtt' and re.match(r'^WEBVTT(?:\s|$)', lines[0]) and '-->' not in group:
                continue
            prior = len(cues)
            for index, line in enumerate(lines[:2]):
                timing = _RANGE.fullmatch(line)
                if timing:
                    start, end = map(_milliseconds, timing.groups())
                    body = '\n'.join(lines[index + 1:])
                    if kind == 'vtt':
                        body = _VTT_READING.sub('', body)
                    content = _plain(body)
                    if strict and _merged_cue(lines[index + 1:]):
                        invalid += 1
                    if content and end > start:
                        cues.append(Cue(start, end, content))
                    break
            if len(cues) == prior:
                invalid += 1
    if not cues:
        raise ValueError('找不到带时间戳的歌词或字幕')
    if strict and invalid:
        raise ValueError(f'发现 {invalid} 个无法完整解析的字幕块，未转换，已保留原字幕')
    return sorted(cues, key=lambda cue: cue.start)


def _centiseconds(ms: int) -> int:
    return (ms + 5) // 10


def _stamp(ms: int, fmt: str, *, lrc_centiseconds: bool = True) -> str:
    if fmt == 'lrc' and lrc_centiseconds:
        minutes, remainder = divmod(_centiseconds(ms), 6000)
        seconds, centiseconds = divmod(remainder, 100)
        return f'{minutes:02}:{seconds:02}.{centiseconds:02}'
    seconds, millis = divmod(ms, 1000)
    minutes, seconds = divmod(seconds, 60)
    if fmt == 'lrc':
        return f'{minutes:02}:{seconds:02}.{millis:03}'
    hours, minutes = divmod(minutes, 60)
    return f'{hours:02}:{minutes:02}:{seconds:02}{"." if fmt == "vtt" else ","}{millis:03}'


def _normalize_lrc(path: Path) -> str:
    file_safety.require_plain(path)
    path = path.resolve()
    before = path.stat()
    raw = path.read_bytes()
    encodings = ((codecs.BOM_UTF32_LE, 'utf-32-le'), (codecs.BOM_UTF32_BE, 'utf-32-be'),
                 (codecs.BOM_UTF16_LE, 'utf-16-le'), (codecs.BOM_UTF16_BE, 'utf-16-be'),
                 (codecs.BOM_UTF8, 'latin-1'))
    # Latin-1 maps each byte directly so ASCII-compatible lyrics keep their original encoding.
    bom, encoding = next(((bom, encoding) for bom, encoding in encodings if raw.startswith(bom)),
                         (b'', 'latin-1'))
    original = raw[len(bom):].decode(encoding)

    def round_timestamp(match: re.Match[str]) -> str:
        if _LRC_CENTISECONDS.fullmatch(match[1]):
            return match[0]
        return f'[{_stamp(_lrc_milliseconds(match[1]), "lrc")}]'

    converted, count = _LRC_PREFIX.subn(lambda match: _LRC_TIME.sub(round_timestamp, match[0]), original)
    if not count:
        raise ValueError('找不到带时间戳的歌词或字幕')
    if converted == original:
        return 'lrc_current'

    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(bom + converted.encode(encoding))
        after = path.stat()
        if (not os.path.samestat(before, after) or before.st_size != after.st_size
                or before.st_mtime_ns != after.st_mtime_ns):
            raise ValueError('现有 LRC 在转换期间已变化，已保留')
        file_safety.require_plain(path)
        file_safety.replace_preserving_metadata(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return 'written'


def render(cues: list[Cue], target: str, *, lrc_end_times: bool = True) -> str:
    if target == 'lrc':
        lines = []
        for index, cue in enumerate(cues):
            start = _stamp(cue.start, target, lrc_centiseconds=lrc_end_times)
            lines.extend(f'[{start}]{line}\n' for line in cue.text.splitlines() if line)
            next_start = cues[index + 1].start if index + 1 < len(cues) else None
            if (lrc_end_times and cue.end is not None and _centiseconds(cue.end) > _centiseconds(cue.start)
                    and (next_start is None or _centiseconds(cue.end) < _centiseconds(next_start))):
                lines.append(f'[{_stamp(cue.end, target)}]\n')
        return ''.join(lines)
    # 同时出现的 LRC 行合成一条字幕，结束时间取下一条开始时间。
    combined = []
    for cue in cues:
        if cue.end is None and combined and combined[-1].start == cue.start:
            previous = combined.pop()
            cue = Cue(cue.start, None, previous.text + '\n' + cue.text)
        combined.append(cue)
    blocks = []
    for index, cue in enumerate(combined):
        next_start = combined[index+1].start if index+1 < len(combined) else cue.start+3000
        end = cue.end if cue.end is not None else max(cue.start+1, next_start)
        times = f'{_stamp(cue.start, target)} --> {_stamp(end, target)}'
        if target == 'vtt':
            blocks.append(f'{times}\n{escape(cue.text, quote=False)}')
        else:
            blocks.append(f'{index+1}\n{times}\n{escape(cue.text, quote=False)}')
    return ('WEBVTT\n\n' if target == 'vtt' else '') + '\n\n'.join(blocks) + '\n'


def _track_stem(path: Path) -> Path:
    stem = path.with_suffix('')
    return stem.with_suffix('') if stem.suffix.lower() in _AUDIO_SUFFIXES else stem


def output_path(source: Path, target: str) -> Path:
    stem = _track_stem(source)
    if target != 'vtt':
        return stem.with_name(f'{stem.name}.{target}')
    suffix = source.with_suffix('').suffix.lower()
    if suffix not in _AUDIO_SUFFIXES:
        matches = {file.suffix.lower() for file in source.parent.iterdir()
                   if file.stem.casefold() == stem.name.casefold()
                   and file.suffix.lower() in _AUDIO_SUFFIXES and file.is_file()}
        suffix = next(iter(matches)) if len(matches) == 1 else '.mp3'
    return stem.with_name(f'{stem.name}{suffix}.vtt')


def sidecars_in(folder: Path) -> dict[str, list[Path]]:
    index = {}
    for path in folder.iterdir():
        if format_of(path) and path.is_file():
            for name in {path.stem.casefold(), _track_stem(path).name.casefold()}:
                index.setdefault(name, []).append(path)
    return index


def matching_sidecars(audio: Path, index=None) -> list[Path]:
    if index is None:
        index = sidecars_in(audio.parent)
    names = (audio.name.casefold(), audio.stem.casefold())
    matches = {path for name in names for path in index.get(name, ())}
    ranks = {name: rank for rank, name in enumerate(names)}
    return sorted(matches, key=lambda path: (
        ranks.get(path.stem.casefold(), len(ranks)),
        FORMATS.index(format_of(path)), path.name.casefold(),
    ))


def convert_path(
        root: Path, target: str, processed: set[Path], *,
        source_formats=FORMATS, recycle_source: Callable[[Path], bool] | None = None,
        recycle_directory: Path | None = None,
        text_converter: Callable[[str], str] | None = None,
):
    """Yield source, destination and outcome for the files belonging to this task."""
    if root.is_dir():
        sources = []
        excluded = recycle_directory.resolve() if recycle_directory else None
        for folder, dirs, names in file_safety.walk(root):
            parent = Path(folder)
            if excluded is not None:
                dirs[:] = [name for name in dirs if (parent / name).resolve() != excluded]
            sources.extend(parent / name for name in names if format_of(Path(name)) in source_formats)
    elif root.is_file() and format_of(root):
        sources = [root]
    elif root.is_file() and root.suffix.lower() in _AUDIO_SUFFIXES:
        sources = matching_sidecars(root)
    else:
        sources = []
    # Keep original end times when an LRC and a timestamp-range caption share a stem.
    sources.sort(key=lambda path: (format_of(path) == 'lrc', str(path).casefold()))
    for source in sources:
        pause_checkpoint()
        key = source.resolve()
        same_format = source.suffix.lower() == f'.{target}'
        if (key in processed or format_of(source) not in source_formats
                or (same_format and target != 'lrc')):
            continue
        processed.add(key)
        dest = None
        try:
            dest = source if same_format else output_path(source, target)
            file_safety.require_plain(source)
            file_safety.require_plain(dest)
            if same_format or dest.exists():
                outcome = _normalize_lrc(dest) if target == 'lrc' else 'exists'
                if target == 'lrc':
                    processed.add(dest.resolve())
                yield source, dest, outcome
                continue
            before = source.stat() if recycle_source is not None else None
            cues = read_cues(source, strict=True)
            if text_converter:
                cues = [Cue(c.start, c.end, text_converter(c.text)) for c in cues]
            content = render(cues, target)
            try:
                with dest.open('x', encoding='utf-8', newline='\n') as handle:
                    try:
                        handle.write(content)
                    except OSError:
                        handle.close()
                        dest.unlink(missing_ok=True)
                        raise
            except FileExistsError:
                outcome = _normalize_lrc(dest) if target == 'lrc' else 'exists'
                if target == 'lrc':
                    processed.add(dest.resolve())
                yield source, dest, outcome
            else:
                if recycle_source is None:
                    yield source, dest, 'written'
                    continue
                after = source.stat()
                if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (
                    after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns
                ):
                    yield source, dest, '原字幕在转换期间已变化，已保留'
                elif dest.read_bytes() != content.encode('utf-8'):
                    yield source, dest, '目标字幕内容核对失败，已保留原字幕'
                elif recycle_source(source):
                    yield source, dest, 'recycled'
                else:
                    yield source, dest, '原字幕移入逻辑回收站失败'
        except (OSError, ValueError) as error:
            yield source, dest, str(error)
