"""Optional offline Chinese conversion for subtitle tasks."""
from __future__ import annotations

import codecs
from collections import defaultdict
from functools import lru_cache
import os
import file_safety
from pathlib import Path
import re
import shutil
from tempfile import NamedTemporaryFile

import mutagen
from mutagen.asf import ASFTags
from mutagen.id3 import ID3, ID3NoHeaderError
from mutagen.mp4 import MP4Tags

import lyric_formats as lyrics
from workflow_pause import pause_checkpoint

_AUDIO = lyrics._AUDIO_SUFFIXES - {'.mp4', '.mkv', '.webm'}
_MARKUP = re.compile(r'(<[^>]*>|\{\\[^}]*\})')


@lru_cache(maxsize=2)
def converter(direction):
    from opencc import OpenCC
    return OpenCC(direction).convert


def convert_body(text, kind, convert):
    """Keep cue IDs, markup, timing, comments, metadata and line endings intact."""
    body = comment = False
    result = []
    for line in text.splitlines(keepends=True):
        prefix = ''
        if kind == 'lrc':
            match = lyrics._LRC_PREFIX.match(line)
            if not match:
                result.append(line)
                continue
            prefix, line = match[0], line[match.end():]
        elif not line.strip():
            body = comment = False
        elif not body and kind == 'vtt' and line.split()[0] in ('NOTE', 'STYLE', 'REGION'):
            comment = True
        elif not body and not comment and lyrics._RANGE.fullmatch(line.strip()):
            body = True
            result.append(line)
            continue
        if kind == 'lrc' or body:
            parts = _MARKUP.split(line)
            parts[::2] = map(convert, parts[::2])
            line = ''.join(parts)
        result.append(prefix + line)
    return ''.join(result)


def _replace(path, before, write):
    file_safety.require_plain(path)
    with NamedTemporaryFile(dir=path.parent, suffix=path.suffix, delete=False) as handle:
        tmp = Path(handle.name)
    try:
        write(tmp)
        after = path.stat()
        if not os.path.samestat(before, after) or (before.st_size, before.st_mtime_ns) != (
                after.st_size, after.st_mtime_ns):
            raise ValueError('转换期间文件已变化，已保留原文件')
        file_safety.require_plain(path)
        file_safety.replace_preserving_metadata(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _text(path, convert):
    before = path.stat()
    raw = path.read_bytes()
    text = lyrics._decode(raw)
    changed = convert_body(text, lyrics.format_of(path), convert)
    if text == changed:
        return False
    for bom, encoding in ((codecs.BOM_UTF32_LE, 'utf-32-le'), (codecs.BOM_UTF32_BE, 'utf-32-be'),
                          (codecs.BOM_UTF16_LE, 'utf-16-le'), (codecs.BOM_UTF16_BE, 'utf-16-be'),
                          (codecs.BOM_UTF8, 'utf-8')):
        if raw.startswith(bom):
            data = bom + changed.encode(encoding)
            break
    else:
        data = changed.encode('utf-8')
    _replace(path, before, lambda tmp: tmp.write_bytes(data))
    return True


def _title(path, convert):
    before = path.stat()
    try:
        audio = ID3(path) if path.suffix.lower() == '.mp3' else mutagen.File(path)
    except ID3NoHeaderError:
        return False
    tags = audio if isinstance(audio, ID3) else getattr(audio, 'tags', None)
    if not tags:
        return False
    if isinstance(tags, ID3):
        key = 'TIT2'
    elif isinstance(tags, MP4Tags):
        key = '©nam'
    elif isinstance(tags, ASFTags):
        key = 'Title'
    else:
        key = 'title'
    if key not in tags:
        return False
    values = tags[key].text if isinstance(tags, ID3) else tags[key]
    original = [str(value) for value in values]
    changed = [convert(value) for value in original]
    if changed == original:
        return False
    if isinstance(tags, ID3):
        tags[key].text = changed
    else:
        tags[key] = changed

    def save(tmp):
        shutil.copyfile(path, tmp)
        if isinstance(tags, ID3):
            audio.save(tmp, v2_version=3 if tags.version[1] == 3 else 4)
        else:
            audio.save(tmp)

    _replace(path, before, save)
    return True


def _inputs(root, excluded):
    if root.is_dir():
        for folder, dirs, names in file_safety.walk(root):
            parent = Path(folder)
            dirs[:] = [d for d in dirs if (parent / d).resolve() != excluded]
            for name in names:
                yield parent / name
    elif root.is_file():
        yield root
        if root.suffix.lower() in lyrics._AUDIO_SUFFIXES:
            yield from lyrics.matching_sidecars(root)
        elif lyrics.format_of(root):
            stem = lyrics._track_stem(root)
            for path in root.parent.iterdir():
                if path.stem.casefold() == stem.name.casefold() and path.suffix.lower() in _AUDIO and path.is_file():
                    yield path


def _rename_group(plan):
    # Preflight both sides of a pair before moving either file.
    if len(set(plan.values())) != len(plan):
        raise ValueError('繁简转换后文件名重复，已保留原名')
    for dest in plan.values():
        if os.path.lexists(dest):
            raise FileExistsError(f'繁简转换目标已存在，已保留原名：{dest}')
    done = []
    try:
        for path, dest in plan.items():
            path.rename(dest)
            done.append((path, dest))
    except OSError:
        for path, dest in reversed(done):
            dest.rename(path)
        raise


def convert_task(root, conf, processed, recycle_source, *, preferred_sidecars=None):
    options = dict(source_formats=conf.subtitle_sources,
                   recycle_source=recycle_source if conf.subtitle_recycle_source else None,
                   recycle_directory=Path(conf.recycle_path))
    target = conf.lyrics_target
    if not conf.subtitle_script_enabled:
        if conf.subtitle_format_enabled:
            yield from lyrics.convert_path(root, target, processed, **options)
        return

    convert = converter(conf.subtitle_script)
    groups = defaultdict(list)
    companions = defaultdict(list)
    if conf.subtitle_convert_name and root.is_file() and lyrics.format_of(root):
        # A single subtitle input also selects its audio, but not sibling text.
        for path in root.parent.iterdir():
            if (path != root and lyrics.format_of(path) and path.is_file()
                    and not file_safety.is_link(path)):
                companions[lyrics._track_stem(path)].append(path)
    for path in _inputs(root, options['recycle_directory'].resolve()):
        pause_checkpoint()
        kind = lyrics.format_of(path)
        if not kind and path.suffix.lower() not in _AUDIO:
            continue
        if file_safety.is_link(path) or path.resolve() in processed:
            continue
        if kind in conf.subtitle_sources:
            stem = lyrics._track_stem(path)
        elif path.suffix.lower() in _AUDIO:
            stem = path.with_suffix('')
        else:
            if conf.subtitle_convert_name:
                companions[lyrics._track_stem(path)].append(path)
            continue
        groups[stem.with_name(convert(stem.name))].append(path)

    for paths in groups.values():
        pause_checkpoint()
        plan = {}
        for path in paths:
            if conf.subtitle_convert_name:
                dest = path.with_name(convert(path.stem) + path.suffix)
                if dest != path:
                    plan[path] = dest
                    # Include unselected sidecars in the audio rename plan.
                    # Keep them out of paths so their contents stay untouched.
                    if path.suffix.lower() in _AUDIO:
                        for sidecar in companions.get(path.with_suffix(''), ()):
                            tail = sidecar.name[len(path.stem):]
                            plan[sidecar] = dest.with_name(dest.stem + tail)
        try:
            _rename_group(plan)
        except (OSError, ValueError) as error:
            yield paths[0], None, str(error)
            continue
        for path, dest in plan.items():
            yield path, dest, 'renamed'
        paths = [plan.get(p, p) for p in paths]
        paths.sort(key=lambda p: (lyrics.format_of(p) == 'lrc', str(p).casefold()))
        for path in paths:
            pause_checkpoint()
            if path.resolve() in processed:
                continue
            try:
                kind = lyrics.format_of(path)
                if not kind:
                    processed.add(path.resolve())
                    if _title(path, convert):
                        yield path, path, 'title'
                    continue
                if not conf.subtitle_format_enabled or (kind == target and target != 'lrc'):
                    processed.add(path.resolve())
                    if conf.subtitle_convert_text:
                        changed = _text(path, convert)
                        # An already converted subtitle is still the selected source
                        # for embedding, but must not count as a file write.
                        if preferred_sidecars is not None:
                            preferred_sidecars.add(path)
                        if changed:
                            yield path, path, 'text'
                    continue
                for original, dest, result in lyrics.convert_path(
                        path, target, processed, text_converter=convert if conf.subtitle_convert_text else None,
                        **options):
                    yield original, dest, result
                    if result in ('exists', 'lrc_current', 'written', 'recycled'):
                        existing = result in ('exists', 'lrc_current') or dest.resolve() in processed
                        if existing and conf.subtitle_convert_text and _text(dest, convert):
                            yield dest, dest, 'text'
                        processed.add(dest.resolve())
            except (OSError, ValueError, mutagen.MutagenError) as error:
                yield path, None, str(error)
