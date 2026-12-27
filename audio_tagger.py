"""从 DLsite 元数据写入 FLAC/MP3/WAV 标签并嵌入封面。"""
from __future__ import annotations

import os
import file_safety
import shutil
from tempfile import NamedTemporaryFile
import re
from pathlib import Path
from dataclasses import dataclass
from threading import Lock
from typing import Callable

import requests
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TXXX, USLT, SYLT
from mutagen.mp3 import MP3
from mutagen.wave import WAVE

import file_ops
import lyric_formats
from workflow_pause import pause_checkpoint, process_files
from scraper.work_metadata import WorkMetadata, CV_LIST_SEPARATOR


@dataclass(frozen=True)
class TagConfig:
    extensions: tuple[str, ...] = ('.flac', '.mp3', '.wav')
    embed_cover: bool = True
    save_cover_jpg: bool = True
    force_retag: bool = False
    cv_max_count: int = 4
    max_workers: int = 4
    embed_lyrics: bool = False
    preserve_track_title: bool = False
    converted_sidecars: frozenset[Path] = frozenset()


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


def resolve_rj_for_folder(folder: str) -> str | None:
    rj = file_ops.parse_rj_code_for_folder(folder)
    if rj:
        return rj.upper()
    rj = file_ops.find_rj_for_folder(folder)
    return rj.upper() if rj else None


def find_taggable_files(root: str, extensions: tuple[str, ...]) -> list[str]:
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


def find_audio_subdirs(root: str, extensions: tuple[str, ...]) -> list[str]:
    dirs: list[str] = []
    for dirpath, _, filenames in file_safety.walk(root):
        for filename in filenames:
            _, ext = os.path.splitext(filename)
            if ext.lower() in {e.lower() for e in extensions}:
                dirs.append(dirpath)
                break
    return sorted(set(dirs))


def _format_cv_list(cvs: list[str], max_count: int) -> str:
    items = [item.strip() for item in cvs if item and item.strip()]
    if not items:
        return ''
    if max_count > 0 and len(items) > max_count:
        items = items[:max_count] + ['他']
    return CV_LIST_SEPARATOR.join(items)


def _format_title(title: str) -> str:
    temp = title
    for chunk in re.findall(r'【.*?】', temp):
        temp = temp.replace(chunk, '')
    for left, right in (('『', '』'), ('「', '」'), ('(', ')')):
        if temp.startswith(left):
            end = temp.find(right)
            if end > 0:
                return temp[1:end].strip()
    for marker in ('』', '」'):
        if marker in temp:
            return temp[:temp.find(marker) + 1].strip()
    return temp.strip()


def build_tag_values(metadata: WorkMetadata, track_title: str, config: TagConfig) -> dict[str, str]:
    album = _format_title(metadata.get('work_name') or '')
    artist = _format_cv_list(metadata.get('cvs') or [], config.cv_max_count)
    maker = (metadata.get('maker_name') or '').strip()
    release = (metadata.get('release_date') or '').strip()
    year = release[:4] if len(release) >= 4 else ''
    tags = metadata.get('tags') or []
    genre = tags[0] if tags else ''
    series = (metadata.get('series_name') or '').strip()
    age = (metadata.get('age_category') or '').strip()

    values = {
        'title': track_title,
        'album': album,
        'artist': artist,
        'albumartist': maker,
        'date': release,
        'year': year,
        'genre': genre,
        'series': series,
        'age_category': age,
        'rjcode': (metadata.get('rjcode') or '').upper(),
        'tags': ' '.join(tags),
    }
    return values


def _download_cover(url: str, proxies=None) -> bytes:
    if not url:
        return b''
    response = requests.get(url, timeout=(10, 30), proxies=proxies)
    response.raise_for_status()
    return response.content


def _guess_mime(cover_bytes: bytes) -> str:
    if cover_bytes.startswith(b'\xff\xd8'):
        return 'image/jpeg'
    if cover_bytes.startswith(b'\x89PNG'):
        return 'image/png'
    if cover_bytes.startswith(b'RIFF') and cover_bytes[8:12] == b'WEBP':
        return 'image/webp'
    return 'image/jpeg'


# 标签写入结果：跳过（保留原标签）不等同于失败，调用方需区分以免误报步骤失败。
TAG_WRITTEN = 'written'
TAG_SKIPPED = 'skipped'
TAG_FAILED = 'failed'


def _coerce_config(config: TagConfig | dict) -> TagConfig:
    if isinstance(config, TagConfig):
        return config
    return TagConfig(
        extensions=tuple(config.get('extensions') or TagConfig.extensions),
        embed_cover=bool(config.get('embed_cover', True)),
        save_cover_jpg=bool(config.get('save_cover_jpg', True)),
        force_retag=bool(config.get('force_retag', False)),
        cv_max_count=int(config.get('cv_max_count', 4)),
        max_workers=_clamp_workers(config.get('max_workers', 4)),
        embed_lyrics=bool(config.get('embed_lyrics', False)),
        preserve_track_title=bool(config.get('preserve_track_title', False)),
        converted_sidecars=config.get('converted_sidecars', frozenset()),
    )


def _flac_has_user_tags(audio) -> bool:
    """FLAC 是否带用户标签或内嵌封面。

    不能用 len(audio)：FLAC 的 __len__ 返回元数据块数量，而任何 FLAC 都至少
    含一个 STREAMINFO 块，恒为真，会导致所有 FLAC 都被误判为「已有标签」。
    只认 PICTURE 块与 VORBIS_COMMENT 中的条目。
    """
    if getattr(audio, 'pictures', None):
        return True
    tags = getattr(audio, 'tags', None)
    if not tags:
        return False
    try:
        return len(tags) > 0
    except TypeError:
        return True


def _has_existing_tags(path: str, ext: str) -> bool:
    """判断音频是否已带标签或内嵌封面（供 force_retag=False 时保留原样）。"""
    try:
        if ext == '.flac':
            return _flac_has_user_tags(FLAC(path))
        if ext == '.mp3':
            audio = MP3(path, ID3=ID3)
        elif ext in ('.wav', '.wave'):
            audio = WAVE(path)
        else:
            return False
    except Exception:
        # 读不出来时不拦截：交给写入流程报错，避免把损坏文件当成「已有标签」跳过。
        return False
    return bool(getattr(audio, 'tags', None))


def _tag_text(value) -> list[str]:
    """把 mutagen 的文本标签统一为可比较的字符串列表。"""
    if value is None:
        return []
    value = getattr(value, 'text', value)
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value]
    return [str(value)]


def _text_tag_matches(tags, key: str, expected: str) -> bool:
    actual = _tag_text(tags.get(key)) if tags is not None else []
    return not expected or actual == [expected]


def _flac_tags_match(audio, values: dict[str, str], cover_bytes: bytes | None) -> bool:
    tags = getattr(audio, 'tags', None)
    fields = {
        'title': 'title',
        'album': 'album',
        'artist': 'artist',
        'albumartist': 'albumartist',
        'date': 'date',
        'year': 'year',
        'genre': 'genre',
        'series': 'series',
        'comment': 'rjcode',
        'keywords': 'tags',
    }
    if not all(
            _text_tag_matches(tags, tag_name, values[value_name])
            for tag_name, value_name in fields.items()):
        return False
    if cover_bytes is None:
        return True
    return any(
        getattr(picture, 'type', None) == 3
        and getattr(picture, 'data', None) == cover_bytes
        for picture in (getattr(audio, 'pictures', None) or [])
    )


def _id3_tags_match(audio, values: dict[str, str], cover_bytes: bytes | None) -> bool:
    tags = getattr(audio, 'tags', None)
    fields = {
        'TIT2': 'title',
        'TALB': 'album',
        'TPE1': 'artist',
        'TPE2': 'albumartist',
        'TDRC': 'year',
        'TCON': 'genre',
        'TXXX:Series': 'series',
        'TXXX:RJcode': 'rjcode',
    }
    if not all(
            _text_tag_matches(tags, tag_name, values[value_name])
            for tag_name, value_name in fields.items()):
        return False
    if cover_bytes is None:
        return True
    return any(
        getattr(picture, 'type', None) == 3
        and getattr(picture, 'data', None) == cover_bytes
        for picture in (tags.getall('APIC') if tags is not None else [])
    )


def _existing_tags_are_correct(
        path: str,
        ext: str,
        values: dict[str, str],
        cover_bytes: bytes | None,
) -> bool:
    """现有标签是否与本程序本次准备写入的字段完全一致。"""
    try:
        if ext == '.flac':
            return _flac_tags_match(FLAC(path), values, cover_bytes)
        if ext == '.mp3':
            audio = MP3(path, ID3=ID3)
        elif ext in ('.wav', '.wave'):
            audio = WAVE(path)
        else:
            return False
        return _id3_tags_match(audio, values, cover_bytes)
    except Exception:
        # 无法完成核对时不能声称标签正确；继续走写入流程，由写入阶段给出结果。
        return False


def save_cover_jpg(folder: str, cover_bytes: bytes) -> None:
    if not cover_bytes:
        return
    for name in ('cover.jpg', 'cover.webp', 'cover.png', 'folder.jpg'):
        if os.path.isfile(os.path.join(folder, name)):
            return
    path = os.path.join(folder, 'cover.jpg')
    file_safety.require_plain(path)
    with open(path, 'xb') as handle:
        handle.write(cover_bytes)




def _find_lyrics(path: str, index, log, converted_sidecars=frozenset()):
    try:
        matches = lyric_formats.matching_sidecars(Path(path), index)
        if converted_sidecars:
            matches.sort(key=lambda candidate: candidate not in converted_sidecars)
    except OSError as error:
        if log:
            log(f'查找歌词失败："{path}"：{error}')
        return None
    for source in matches:
        try:
            return lyric_formats.read_cues(source, strict=True)
        except (OSError, ValueError) as error:
            if log:
                log(f'读取歌词失败，已保留原有歌词："{source}"：{error}')
            raise ValueError(f'歌词不完整：{source}：{error}') from error
    return None


def _write_lyrics(audio, cues, *, flac):
    plain = '\n'.join(cue.text for cue in cues)
    if flac:
        fields = {
            'lyrics': lyric_formats.render(cues, 'lrc', lrc_end_times=False).rstrip('\n'),
            'unsyncedlyrics': plain,
        }
        changed = False
        for key, value in fields.items():
            if audio.get(key) != [value]:
                audio[key] = value
                changed = True
        return changed
    if audio.tags is None:
        audio.add_tags()
    frames = [
        USLT(encoding=3, lang='und', desc='', text=plain),
        SYLT(encoding=3, lang='und', format=2, type=1, desc='',
             text=[(cue.text, cue.start) for cue in cues]),
    ]
    changed = False
    for frame in frames:
        existing = audio.tags.get(frame.HashKey)
        if existing is None or existing.text != frame.text:
            audio.tags.add(frame)
            changed = True
    return changed


def _save_copy(audio, path, before):
    """Mutagen writes only to a private copy. Reject concurrent edits before publishing."""
    file_safety.require_plain(path)
    path = Path(path)
    with NamedTemporaryFile(dir=path.parent, suffix=path.suffix, delete=False) as handle:
        tmp = Path(handle.name)
    try:
        shutil.copyfile(path, tmp)
        audio.save(str(tmp))
        # Reopen the new container before replacing the only original.
        type(audio)(str(tmp))
        file_safety.require_plain(path)
        after = path.stat()
        if (not os.path.samestat(before, after)
                or (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)):
            raise OSError('写入标签期间文件发生变化，已保留原件')
        file_safety.replace_preserving_metadata(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _embed_file_lyrics(path: str, cues) -> bool:
    before = os.stat(path)
    ext = Path(path).suffix.lower()
    if ext == '.flac':
        audio = FLAC(path)
    elif ext == '.mp3':
        audio = MP3(path, ID3=ID3)
    elif ext in ('.wav', '.wave'):
        audio = WAVE(path)
    else:
        raise ValueError('此音频格式不支持内嵌歌词')
    changed = _write_lyrics(audio, cues, flac=ext == '.flac')
    if changed:
        _save_copy(audio, path, before)
    return changed


def embed_lyrics_in_task(root: str, config: TagConfig | dict, *, log=None) -> tuple[int, int]:
    cfg = _coerce_config(config)
    path = Path(root)
    if path.is_file():
        files = [root] if path.suffix.lower() in {ext.lower() for ext in cfg.extensions} else []
    else:
        files = find_taggable_files(root, cfg.extensions)
    indexes = {}
    ok = total = 0
    for file in files:
        pause_checkpoint()
        parent = Path(file).parent
        if parent not in indexes:
            indexes[parent] = lyric_formats.sidecars_in(parent)
        try:
            cues = _find_lyrics(file, indexes[parent], log, cfg.converted_sidecars)
        except ValueError:
            total += 1
            continue
        if cues is None:
            continue
        total += 1
        try:
            if _embed_file_lyrics(file, cues) and log:
                log(f'已内嵌歌词："{file}"')
            ok += 1
        except Exception as error:
            if log:
                log(f'写入歌词失败："{file}"：{error}')
    return ok, total


def _apply_flac_tags(path: str, values: dict[str, str], cover_bytes: bytes | None, *, lyrics=None) -> None:
    before = os.stat(path)
    audio = FLAC(path)
    if lyrics is not None:
        _write_lyrics(audio, lyrics, flac=True)
    audio['title'] = values['title']
    if values['album']:
        audio['album'] = values['album']
    if values['artist']:
        audio['artist'] = values['artist']
    if values['albumartist']:
        audio['albumartist'] = values['albumartist']
    if values['date']:
        audio['date'] = values['date']
    if values['year']:
        audio['year'] = values['year']
    if values['genre']:
        audio['genre'] = values['genre']
    if values['series']:
        audio['series'] = values['series']
    if values['rjcode']:
        audio['comment'] = values['rjcode']
    if values['tags']:
        audio['keywords'] = values['tags']
    if cover_bytes and not any(p.data == cover_bytes for p in audio.pictures):
        picture = Picture()
        picture.type = 3
        picture.mime = _guess_mime(cover_bytes)
        picture.desc = 'Cover'
        picture.data = cover_bytes
        audio.add_picture(picture)
    _save_copy(audio, path, before)


def _populate_id3_tags(tags: ID3, values: dict[str, str], cover_bytes: bytes | None) -> None:
    tags.add(TIT2(encoding=3, text=values['title']))
    if values['album']:
        tags.add(TALB(encoding=3, text=values['album']))
    if values['artist']:
        tags.add(TPE1(encoding=3, text=values['artist']))
    if values['albumartist']:
        tags.add(TPE2(encoding=3, text=values['albumartist']))
    if values['year']:
        tags.add(TDRC(encoding=3, text=values['year']))
    if values['genre']:
        tags.add(TCON(encoding=3, text=values['genre']))
    if values['series']:
        tags.add(TXXX(encoding=3, desc='Series', text=values['series']))
    if values['rjcode']:
        tags.add(TXXX(encoding=3, desc='RJcode', text=values['rjcode']))
    if cover_bytes and not any(getattr(p, 'data', None) == cover_bytes for p in tags.getall('APIC')):
        descriptions = {p.desc for p in tags.getall('APIC')}
        desc = 'Cover'
        while desc in descriptions:
            desc += ' (1)'
        tags.add(
            APIC(
                encoding=3,
                mime=_guess_mime(cover_bytes),
                type=3,
                desc=desc,
                data=cover_bytes,
            )
        )


def _update_id3_tags(audio, path, before, values, cover_bytes, lyrics):
    if audio.tags is None:
        audio.add_tags()
    _populate_id3_tags(audio.tags, values, cover_bytes)
    if lyrics is not None:
        _write_lyrics(audio, lyrics, flac=False)
    _save_copy(audio, path, before)


def _apply_mp3_tags(path: str, values: dict[str, str], cover_bytes: bytes | None, *, lyrics=None) -> None:
    before = os.stat(path)
    try:
        audio = MP3(path, ID3=ID3)
    except Exception:
        audio = MP3(path)
    _update_id3_tags(audio, path, before, values, cover_bytes, lyrics)


def _apply_wav_tags(path: str, values: dict[str, str], cover_bytes: bytes | None, *, lyrics=None) -> None:
    before = os.stat(path)
    _update_id3_tags(WAVE(path), path, before, values, cover_bytes, lyrics)


def _tag_file_status(
        path: str,
        metadata: WorkMetadata,
        config: TagConfig | dict,
        *,
        cover_bytes: bytes | None = None,
        log: Callable[[str], None] | None = None,
        lyric_index=None,
) -> str:
    """写入标签，返回 TAG_WRITTEN / TAG_SKIPPED / TAG_FAILED。"""
    cfg = _coerce_config(config)

    if not os.path.isfile(path):
        return TAG_FAILED
    _, ext = os.path.splitext(path)
    ext = ext.lower()
    if ext not in {item.lower() for item in cfg.extensions}:
        return TAG_FAILED

    track_title = os.path.splitext(os.path.basename(path))[0]
    if cfg.preserve_track_title:
        try:
            tags = FLAC(path) if ext == '.flac' else MP3(path) if ext == '.mp3' else WAVE(path)
            titles = _tag_text(tags.get('title' if ext == '.flac' else 'TIT2'))
            if titles:
                track_title = titles[0]
        except Exception as error:
            if log:
                log(f'读取音频标题失败：{path}：{error}')
            return TAG_FAILED
    values = build_tag_values(metadata, track_title, cfg)
    cover = cover_bytes if cfg.embed_cover else None
    try:
        lyrics = _find_lyrics(path, lyric_index, log, cfg.converted_sidecars) if cfg.embed_lyrics else None
    except ValueError:
        return TAG_FAILED

    # force_retag=False 时，已有标签只有在本程序负责的字段均正确时才跳过；
    # 缺失或错误的标签仍需重写，不能仅凭“存在标签”就保留错误内容。
    if not cfg.force_retag and _has_existing_tags(path, ext):
        if _existing_tags_are_correct(path, ext, values, cover):
            if lyrics is not None:
                try:
                    if _embed_file_lyrics(path, lyrics):
                        if log:
                            log(f'已内嵌歌词："{path}"')
                        return TAG_WRITTEN
                except Exception as error:
                    if log:
                        log(f'写入歌词失败："{path}"：{error}')
                    return TAG_FAILED
            if log:
                log(f'已有标签且内容正确，已跳过写入："{os.path.normpath(path)}"')
            return TAG_SKIPPED
        if log:
            log(f'已有标签但内容不正确，将重新写入："{os.path.normpath(path)}"')

    options = {'lyrics': lyrics} if lyrics is not None else {}
    try:
        if ext == '.flac':
            _apply_flac_tags(path, values, cover, **options)
        elif ext in ('.mp3', '.wav', '.wave'):
            if ext in ('.wav', '.wave'):
                _apply_wav_tags(path, values, cover, **options)
            else:
                _apply_mp3_tags(path, values, cover, **options)
        else:
            return TAG_FAILED
    except Exception as err:
        if log:
            log(f'写入标签失败："{os.path.normpath(path)}"：{err}')
        return TAG_FAILED

    if log:
        log(f'已写入元数据："{os.path.normpath(path)}"')
    return TAG_WRITTEN


def tag_file(
        path: str,
        metadata: WorkMetadata,
        config: TagConfig | dict,
        *,
        cover_bytes: bytes | None = None,
        log: Callable[[str], None] | None = None,
) -> bool:
    """单个文件写入标签；跳过（保留原标签）与失败都返回 False。

    需要区分「跳过」与「失败」的调用方请用 _tag_file_status。
    """
    return _tag_file_status(
        path, metadata, config, cover_bytes=cover_bytes, log=log,
    ) == TAG_WRITTEN


def tag_work_folder(
        root: str,
        metadata: WorkMetadata,
        config: TagConfig | dict,
        *,
        cover_bytes: bytes | None = None,
        log: Callable[[str], None] | None = None,
) -> tuple[int, int]:
    cfg = _coerce_config(config)

    if cfg.save_cover_jpg and cover_bytes and os.path.isdir(root):
        for folder in find_audio_subdirs(root, cfg.extensions):
            save_cover_jpg(folder, cover_bytes)

    files = find_taggable_files(root, cfg.extensions)
    if not files:
        return 0, 0

    workers = min(_clamp_workers(cfg.max_workers), len(files))
    log_lock = Lock()
    safe_log = _thread_safe_log(log, log_lock)
    ok = 0
    skipped = 0

    indexes = {}
    if cfg.embed_lyrics:
        for parent in {Path(path).parent for path in files}:
            indexes[parent] = lyric_formats.sidecars_in(parent)

    def _tag_one(path: str) -> str:
        return _tag_file_status(
            path, metadata, cfg, cover_bytes=cover_bytes, log=safe_log,
            lyric_index=indexes.get(Path(path).parent),
        )

    def _tally(status: str) -> None:
        # 保留原标签不算失败：force_retag=false 下这是预期行为，
        # 若计入失败会让整个「写入元数据」步骤被判为失败并回滚任务状态。
        nonlocal ok, skipped
        if status == TAG_WRITTEN:
            ok += 1
        elif status == TAG_SKIPPED:
            skipped += 1

    if workers > 1 and log:
        log(f'并行写入元数据：{len(files)} 个文件，{workers} 线程')
    for status in process_files(files, workers, _tag_one, safe_log, '写入元数据'):
        _tally(status)

    if skipped and safe_log:
        safe_log(
            '{} 个文件已有标签且内容正确，已跳过重复写入'.format(
                skipped)
        )
    return ok + skipped, len(files)
