"""Read-only content detection shared by the queue and archive discovery."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import codecs
import io
import os
from pathlib import Path
import plistlib
import re
import stat
import struct
import threading
from xml.parsers.expat import ExpatError
import zipfile
import zlib

from volume import magic as volume_magic, parse as volume_parse, stem_index
from volume.resolver import VolumeResolver, is_complete_volume_group, missing_rar_part


_WINDOW = 128 * 1024
_CHUNK = 1024 * 1024
_DIRECTORY_LIMIT = 2 * _CHUNK
_HEADER_LIMIT = 256 * 1024
_CACHE_LIMIT = 512
_ZIP_END = b'PK\x05\x06'
_SEVEN = b'7z\xbc\xaf\x27\x1c'
_RAR4 = b'Rar!\x1a\x07\x00'
_RAR5 = b'Rar!\x1a\x07\x01\x00'
_GZIP = b'\x1f\x8b\x08'
_SCAN_MAGIC = re.compile(b'|'.join(map(re.escape, (_ZIP_END, _SEVEN, _RAR4, _RAR5, _GZIP))))
_PACKAGE_LABELS = {
    'ipa': 'iOS 应用包（IPA）', 'app': 'Apple 应用包目录', 'apk': 'Android 安装包（APK）',
    'aab': 'Android 应用包（AAB）', 'msix': 'Windows 应用包', 'jar': 'Java 应用包（JAR）',
    'epub': 'EPUB 电子书', 'docx': 'Word 文档（DOCX）', 'docm': 'Word 文档（DOCM）',
    'xlsx': 'Excel 工作簿（XLSX）', 'xlsm': 'Excel 工作簿（XLSM）',
    'pptx': 'PowerPoint 演示文稿（PPTX）', 'pptm': 'PowerPoint 演示文稿（PPTM）',
    'odf': 'OpenDocument 文档', 'iso': 'ISO 光盘镜像', 'udf': 'UDF 光盘镜像', 'dmg': 'Apple 磁盘镜像（DMG）',
    'pkg': 'Apple 安装包（PKG）',
}
_FILE_LABELS = {
    'pdf': 'PDF 文档', 'ole': 'OLE 复合文档', 'pe': 'Windows 程序（PE）',
    'macho': 'Mach-O 程序', 'elf': 'ELF 程序', 'png': 'PNG 图片', 'jpeg': 'JPEG 图片',
    'gif': 'GIF 图片', 'webp': 'WebP 图片', 'bmp': 'BMP 图片',
    'heic': 'HEIF 图片', 'avif': 'AVIF 图片', 'mp4': 'MP4 视频', 'mov': 'QuickTime 视频',
    'iso-media': 'ISO BMFF 媒体容器', 'm4a': 'MPEG-4 音频', 'mkv': 'Matroska 媒体',
    'webm': 'WebM 媒体', 'avi': 'AVI 视频', 'ts': 'MPEG-TS 视频', 'wav': 'WAV 音频',
    'flac': 'FLAC 音频', 'mp3': 'MP3 音频', 'ogg': 'Ogg 媒体', 'text': '文本文件', 'lrc': 'LRC 歌词', 'srt': 'SRT 字幕', 'vtt': 'WebVTT 字幕',
}
_EXTENSIONS = {
    'zip': {'.zip', '.zipx', '.cbz'}, '7z': {'.7z', '.7zz', '.7', '.cb7'},
    'rar': {'.rar', '.cbr'}, 'tar': {'.tar'}, 'gzip': {'.gz', '.gzip', '.tgz'},
    'bzip2': {'.bz2', '.tbz2', '.tbz'}, 'xz': {'.xz', '.txz'}, 'zstd': {'.zst', '.tzst'},
    'jpeg': {'.jpg', '.jpeg', '.jpe'}, 'm4a': {'.m4a', '.m4b', '.mp4', '.mov'},
    'mp4': {'.mp4', '.m4v', '.mov', '.3gp'}, 'mov': {'.mov', '.qt', '.mp4'},
    'pe': {'.exe', '.dll', '.sys', '.scr'}, 'ole': {'.doc', '.xls', '.ppt', '.msi', '.ole'},
    'text': {'.txt', '.text', '.log', '.md', '.csv', '.tsv', '.srt', '.vtt', '.vvt', '.ass', '.lrc', '.nfo', '.json', '.xml', '.cue', '.yaml', '.yml', '.ini'},
    'ts': {'.ts', '.mts', '.m2ts'}, 'msix': {'.msix', '.appx'},
    'odf': {'.odt', '.ods', '.odp', '.odg', '.odf', '.odb'},
}
_ARCHIVE_SUFFIXES = {suffix for fmt in ('zip', '7z', 'rar', 'tar', 'gzip', 'bzip2', 'xz', 'zstd') for suffix in _EXTENSIONS[fmt]}
_CACHE: OrderedDict = OrderedDict()
_CACHE_LOCK = threading.Lock()


@dataclass(frozen=True)
class ArchiveSpan:
    format: str
    start: int
    end: int
    encrypted: bool = False
    aes: bool = False
    package: str | None = None
    encrypted_header: bool = False


@dataclass(frozen=True)
class FileType:
    kind: str
    format: str | None = None
    payload: ArchiveSpan | None = None
    detail: str = ''
    limited: bool = False
    media: str | None = None

    @property
    def protects_original(self):
        return self.kind == 'embedded' and self.media is not None

    def label(self, path):
        suffix = os.path.splitext(os.fspath(path))[1].lower()
        if self.kind == 'volume':
            return (f'{_archive_name(self.format)} 分卷' if self.format else '压缩分卷') + (f' · {self.detail}' if self.detail else '')
        if self.kind == 'embedded':
            archive = _archive_name(self.format)
            if self.media:
                return f'{_FILE_LABELS[self.media]} · 附带 {archive}'
            return f'{archive} 压缩包 · 内嵌' + (f'于 {suffix}' if suffix else '')
        if self.kind == 'archive':
            label = f'{_archive_name(self.format)} 压缩包'
        elif self.kind in ('file', 'package'):
            label = (_PACKAGE_LABELS if self.kind == 'package' else _FILE_LABELS)[self.format]
        elif self.kind == 'suspected':
            return f'{_archive_name(self.format)} · 结构待确认'
        elif self.kind == 'damaged':
            return f'{_archive_name(self.format)} · 结构不完整'
        else:
            return {'directory': '文件夹', 'unknown': '未知类型', 'error': '无法读取', 'cancelled': '检测已取消'}[self.kind]
        if self.payload and self.payload.encrypted:
            label += ' · 加密'
        if not suffix:
            return label + ' · 无后缀'
        if self.kind == 'archive' and suffix not in _EXTENSIONS.get(self.format, {f'.{self.format}'}):
            return label + ' · 后缀不符'
        if self.kind == 'file' and suffix in _ARCHIVE_SUFFIXES:
            return label + ' · 后缀不符'
        return label


def _archive_name(format):
    return {'7z': '7z', 'gzip': 'Gzip', 'bzip2': 'Bzip2', 'zstd': 'Zstandard'}.get(format, (format or '').upper())


class ArchiveView(io.RawIOBase):
    """A seekable view of the candidate bytes for Python's ZIP reader."""

    def __init__(self, stream, start, end):
        self.stream = stream
        self.start = start
        self.size = end - start
        self.position = 0

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=0):
        position = (0, self.position, self.size)[whence] + offset
        if position < 0:
            raise OSError('negative ZIP offset')
        self.position = position
        return position

    def read(self, size=-1):
        remaining = max(0, self.size - self.position)
        data = _read(self.stream, self.start + self.position, remaining if size < 0 else min(size, remaining))
        self.position += len(data)
        return data


def _read(stream, offset, length):
    stream.seek(offset)
    return stream.read(length)


def _metadata(archive, names, name):
    if name not in names:
        return b''
    info = names[name]
    if max(info.file_size, info.compress_size) > _HEADER_LIMIT or info.flag_bits & 1:
        return b''
    try:
        return archive.read(info)
    except (OSError, EOFError, RuntimeError, NotImplementedError, zipfile.BadZipFile, zlib.error):
        return b''


def _zip_package(archive, names):
    content_types = _metadata(archive, names, '[Content_Types].xml')
    if content_types and '_rels/.rels' in names:
        macro = b'macroenabled' in content_types.lower()
        for entry, kind, macro_kind in (
            ('word/document.xml', 'docx', 'docm'),
            ('xl/workbook.xml', 'xlsx', 'xlsm'),
            ('ppt/presentation.xml', 'pptx', 'pptm'),
        ):
            if entry in names:
                return macro_kind if macro else kind
    if 'AndroidManifest.xml' in names and ('resources.arsc' in names
            or any(re.fullmatch(r'classes(?:\d+)?\.dex', name) for name in names)):
        return 'apk'
    if 'BundleConfig.pb' in names and 'base/manifest/AndroidManifest.xml' in names:
        return 'aab'
    if 'AppxManifest.xml' in names and {'AppxBlockMap.xml', '[Content_Types].xml'} <= names.keys():
        return 'msix'
    for name in names:
        if re.fullmatch(r'Payload/[^/]+\.app/Info\.plist', name):
            try:
                info = plistlib.loads(_metadata(archive, names, name))
                executable = info.get('CFBundleExecutable') if isinstance(info, dict) else None
            except (ValueError, TypeError, OverflowError, RecursionError, ExpatError, plistlib.InvalidFileException):
                continue
            if isinstance(executable, str) and executable and '/' not in executable:
                if name.rpartition('/')[0] + '/' + executable in names:
                    return 'ipa'
    mimetype = _metadata(archive, names, 'mimetype')
    if mimetype == b'application/epub+zip' and 'META-INF/container.xml' in names:
        return 'epub'
    if mimetype.startswith(b'application/vnd.oasis.opendocument.') and 'content.xml' in names:
        return 'odf'
    if 'META-INF/MANIFEST.MF' in names and any(name.endswith('.class') for name in names):
        return 'jar'
    return None


def _zip_at_end(stream, position, limit, *, expected_start=None):
    footer = _read(stream, position, 22)
    if len(footer) != 22 or not footer.startswith(_ZIP_END):
        return None
    disk, central_disk, disk_count, count, cd_size, cd_offset, comment = struct.unpack('<4H2IH', footer[4:])
    end = position + 22 + comment
    if disk or central_disk or disk_count != count or end > limit:
        return None
    directory_end = position
    if count == 0xffff or cd_size == 0xffffffff or cd_offset == 0xffffffff:
        if position < 76:
            return None
        records = _read(stream, position - 76, 76)
        if (records[:4] != b'PK\x06\x06' or records[56:60] != b'PK\x06\x07'
                or int.from_bytes(records[4:12], 'little') != 44
                or records[16:24] != b'\0' * 8
                or records[60:64] != b'\0' * 4 or records[72:76] != b'\x01\0\0\0'):
            return None
        disk_count, count, cd_size, cd_offset = struct.unpack_from('<4Q', records, 24)
        if disk_count != count:
            return None
        directory_end -= 76
    start = directory_end - cd_size - cd_offset
    if expected_start is not None and start != expected_start:
        return None
    if start < 0 or cd_size > _DIRECTORY_LIMIT or count > cd_size // 46:
        return None
    if not count:
        # An empty EOCD-like blob outside an archive is weak evidence.
        return ArchiveSpan('zip', 0, end) if start == 0 and cd_offset == cd_size == 0 else None
    if _read(stream, start, 4) != b'PK\x03\x04':
        return None
    try:
        with zipfile.ZipFile(ArchiveView(stream, start, end)) as archive:
            entries = archive.infolist()
            if len(entries) != count or any(not 0 <= item.header_offset < cd_offset for item in entries):
                return None
            for item in (entries[0], entries[-1]):
                raw = _read(stream, start + item.header_offset, 30)
                if len(raw) != 30 or raw[:4] != b'PK\x03\x04':
                    return None
                name_size, extra_size = struct.unpack_from('<2H', raw, 26)
                if item.header_offset + 30 + name_size + extra_size + item.compress_size > cd_offset:
                    return None
            encrypted = any(item.flag_bits & 1 for item in entries)
            aes = any(item.compress_type == 99 for item in entries)
            package = _zip_package(archive, {item.filename: item for item in entries})
            return ArchiveSpan('zip', start, end, encrypted, aes, package)
    except (OSError, zipfile.BadZipFile, UnicodeError, ValueError, struct.error):
        return None


def _seven_header_encrypted(data):
    """Recognize the standard single-stream encrypted 7z directory wrapper only."""
    if not data.startswith(b'\x17\x06'):  # EncodedHeader, PackInfo
        return False
    # Skip PackPos and first PackSize (7z variable-width unsigned integers).
    i = 2
    for boundary in (b'\x01\x09', b'\x00\x07\x0b\x01\x00'):
        if i >= len(data):
            return False
        i += 9 - (data[i] ^ 255).bit_length()
        if not data.startswith(boundary, i):
            return False
        i += len(boundary)
    # One folder, one AES coder. Other layouts take the normal listing probe.
    return data.startswith(b'\x01\x24\x06\xf1\x07\x01', i)


def _seven_at(stream, offset, limit):
    header = _read(stream, offset, 32)
    if len(header) != 32 or not header.startswith(_SEVEN) or header[6] != 0:
        return None
    crc, relative, length, next_crc = struct.unpack_from('<IQQI', header, 8)
    start = offset + 32 + relative
    end = start + length
    if zlib.crc32(header[12:]) != crc or end > limit:
        return None
    if length == 0:
        return ArchiveSpan('7z', offset, end) if not relative and offset == 0 else None
    if length > _DIRECTORY_LIMIT:
        return None
    directory = _read(stream, start, length)
    if len(directory) != length or zlib.crc32(directory) != next_crc:
        return None
    return ArchiveSpan('7z', offset, end, encrypted_header=_seven_header_encrypted(directory))


def _vint(data, index):
    value = 0
    for shift in range(0, 64, 7):
        byte = data[index]
        index += 1
        value |= (byte & 127) << shift
        if byte < 128:
            return value, index
    raise ValueError('invalid RAR integer')


def _rar_at(stream, offset, limit, version):
    cursor = offset + (8 if version == 5 else 7)
    encrypted = False
    header_budget = _DIRECTORY_LIMIT
    for index in range(2048):
        head = _read(stream, cursor, 16)
        try:
            if version == 5:
                length, base = _vint(head, 4)
                header_size = base + length
                if not 2 <= length <= _HEADER_LIMIT:
                    return None
                header_budget -= header_size
                if header_budget < 0:
                    return None
                header = _read(stream, cursor, header_size)
                if len(header) != header_size or zlib.crc32(header[4:]) != int.from_bytes(head[:4], 'little'):
                    return None
                kind, pos = _vint(header, base)
                flags, pos = _vint(header, pos)
                if flags & 1:
                    _, pos = _vint(header, pos)
                body = _vint(header, pos)[0] if flags & 2 else 0
                main, finish, lock = 1, 5, kind == 4
            else:
                crc, kind, flags, header_size = struct.unpack_from('<HBHH', head)
                if not 7 <= header_size <= _HEADER_LIMIT:
                    return None
                header_budget -= header_size
                if header_budget < 0:
                    return None
                header = _read(stream, cursor, header_size)
                if len(header) != header_size or zlib.crc32(header[2:]) & 0xffff != crc:
                    return None
                body = struct.unpack_from('<I', header, 7)[0] if flags & 0x8000 else 0
                if kind == 0x74 and flags & 0x100:
                    body += struct.unpack_from('<I', header, 32)[0] << 32
                encrypted |= kind == 0x74 and bool(flags & 4)
                main, finish, lock = 0x73, 0x7b, kind == 0x73 and bool(flags & 0x80)
        except (IndexError, ValueError, struct.error):
            return None
        cursor += header_size + body
        if cursor > limit or (index == 0 and kind != main and not lock):
            return None
        if lock:
            # Encrypted headers cannot delimit an embedded range without a password.
            return ArchiveSpan('rar', offset, limit, True) if offset == 0 else None
        if kind == finish:
            return ArchiveSpan('rar', offset, cursor, encrypted)
    return None


def _span_at(stream, position, magic, limit):
    if magic == _ZIP_END:
        return _zip_at_end(stream, position, limit)
    if magic == _SEVEN:
        return _seven_at(stream, position, limit)
    if magic == _GZIP:
        data = _read(stream, position, min(limit - position, _WINDOW))
        try:
            reader = zlib.decompressobj(31)
            reader.decompress(data, _CHUNK)
            if reader.eof:
                return ArchiveSpan('gzip', position, position + len(data) - len(reader.unused_data))
        except zlib.error:
            return None
        return None
    return _rar_at(stream, position, limit, 5 if magic == _RAR5 else 4)


def _boxes(stream, start, end, limit=256):
    for _ in range(limit):
        if start + 8 > end:
            return
        head = _read(stream, start, min(16, end - start))
        if len(head) < 8:
            return
        length = int.from_bytes(head[:4], 'big')
        kind = head[4:8]
        header_size = 16 if length == 1 else 8
        if length == 1:
            length = int.from_bytes(head[8:16], 'big') if len(head) == 16 else 0
            if not length:
                return
        elif not length:
            length = end - start
        if length < header_size or start + length > end or not all(32 <= c <= 126 or c == 169 for c in kind):
            return
        yield kind, start + header_size, start + length
        start += length


def _bmff(stream, size):
    end = 0
    tracks = set()
    data = None
    brand = b''
    brands = set()
    for kind, body, end in _boxes(stream, 0, size):
        if kind == b'ftyp':
            info = _read(stream, body, min(256, end - body))
            brand = info[:4]
            brands = {brand, *(info[i:i+4] for i in range(8, len(info) - 3, 4))}
            if brands & {b'avif', b'avis'}:
                return 'avif', end, None
            if brands & {b'heic', b'heix', b'hevc', b'hevx', b'mif1', b'msf1'}:
                return 'heic', end, None
        elif kind == b'mdat' and data is None:
            data = (body, end)
        elif kind == b'moov':
            for child, trak, trak_end in _boxes(stream, body, end, 64):
                if child != b'trak':
                    continue
                for sub, mdia, mdia_end in _boxes(stream, trak, trak_end, 32):
                    if sub != b'mdia':
                        continue
                    for entry, pos, stop in _boxes(stream, mdia, mdia_end, 32):
                        if entry == b'hdlr' and stop - pos >= 12:
                            tracks.add(_read(stream, pos + 8, 4))
    if b'vide' in tracks and data:
        return ('mov' if brand == b'qt  ' else 'mp4'), end, data
    if b'soun' in tracks and data:
        return 'm4a', end, data
    return ('iso-media' if brand else None), end, data


def _pe_end(stream, head, size):
    if len(head) < 64 or not head.startswith(b'MZ'):
        return None
    pos = int.from_bytes(head[60:64], 'little')
    if not 64 <= pos <= size - 24:
        return None
    coff = _read(stream, pos, 24)
    if len(coff) != 24 or coff[:4] != b'PE\0\0':
        return None
    count = int.from_bytes(coff[6:8], 'little')
    optional = int.from_bytes(coff[20:22], 'little')
    start = pos + 24 + optional
    end = start + 40 * count
    if not 0 < count <= 96 or end > size:
        return None
    for i in range(count):
        section = _read(stream, start + 40 * i + 16, 8)
        if len(section) != 8:
            return None
        length, offset = struct.unpack('<II', section)
        if length:
            end = max(end, offset + length)
    # The certificate resides outside the mapped sections.
    if optional >= 136:
        opt = _read(stream, pos + 24, optional)
        base = {b'\x0b\x01': 96, b'\x0b\x02': 112}.get(opt[:2])
        if base and len(opt) >= base + 40:
            cert, length = struct.unpack_from('<II', opt, base + 32)
            if cert and length:
                end = max(end, cert + length)
    return end if end <= size else None


def _media(stream, head, tail, size, tail_start):
    # Returns the carrier, the earliest plausible independent overlay, and a
    # media-data region worth sampling when a BMFF wrapper has no usable tracks.
    if head[4:8] in (b'ftyp', b'moov', b'wide', b'free', b'mdat'):
        kind, end, data = _bmff(stream, size)
        if kind in ('heic', 'avif'):
            return kind, size, None
        if kind == 'iso-media':
            return kind, 0, data
        if kind:
            return kind, end, data
    if head.startswith(b'%PDF-'):
        pos = tail.rfind(b'%%EOF')
        if pos >= 0:
            return 'pdf', tail_start + pos + 5, None
        pos = head.rfind(b'%%EOF')
        return 'pdf', pos + 5 if pos >= 0 else 0, None
    if head.startswith(b'\x89PNG\r\n\x1a\n') and len(head) >= 33 and head[8:16] == b'\0\0\0\rIHDR':
        end_mark = b'\0\0\0\0IEND\xaeB\x60\x82'
        pos = tail.rfind(end_mark)
        if pos >= 0:
            return 'png', tail_start + pos + len(end_mark), None
        pos = head.rfind(end_mark)
        return 'png', pos + len(end_mark) if pos >= 0 else 0, None
    if head.startswith(b'\xff\xd8\xff') and len(head) > 4 and head[3] not in (0, 255):
        pos = tail.rfind(b'\xff\xd9')
        if pos >= 0:
            return 'jpeg', tail_start + pos + 2, None
        pos = head.rfind(b'\xff\xd9')
        return 'jpeg', pos + 2 if pos >= 0 else 0, None
    if head[:6] in (b'GIF87a', b'GIF89a') and len(head) >= 13:
        return 'gif', 13, None
    if head[:4] == b'RIFF' and len(head) >= 12:
        kind = {b'WAVE': 'wav', b'AVI ': 'avi', b'WEBP': 'webp'}.get(head[8:12])
        end = int.from_bytes(head[4:8], 'little') + 8
        if kind and 12 <= end <= size:
            return kind, end, None
    if len(head) >= 42 and head.startswith(b'fLaC') and head[4] & 127 == 0 and head[5:8] == b'\0\0\x22':
        return 'flac', 42, None
    if head.startswith(b'OggS\0') and len(head) >= 27:
        return 'ogg', 27, None
    if head.startswith(b'ID3') and len(head) >= 10 and head[3] in (2, 3, 4) and all(c < 128 for c in head[6:10]):
        tag_end = 10 + sum(value << shift for value, shift in zip(head[6:10], (21, 14, 7, 0)))
        sample = _read(stream, tag_end, 4) if tag_end + 4 <= size else b''
        if _mp3_frame(sample):
            return 'mp3', tag_end + 4, None
    if _mp3_frame(head):
        return 'mp3', 4, None
    if head.startswith(b'\x1a\x45\xdf\xa3') and b'\x42\x82' in head[:4096]:
        return ('webm' if b'webm' in head[:4096] else 'mkv'), 4, None
    if any(all(head[pos:pos+1] == b'G' for pos in range(start, start + step * 5, step))
           for start, step in ((0, 188), (4, 192), (0, 204))):
        return 'ts', 5 * 188, None
    if head.startswith(b'BM') and len(head) >= 26:
        end, pixels = struct.unpack_from('<I4xI', head, 2)
        if 26 <= pixels <= end <= size:
            return 'bmp', end, None
    if (end := _pe_end(stream, head, size)) is not None:
        return 'pe', end, None
    for prefix, kind in ((b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1', 'ole'), (b'\x7fELF', 'elf'),
                         (b'\xcf\xfa\xed\xfe', 'macho'), (b'\xce\xfa\xed\xfe', 'macho'),
                         (b'\xfe\xed\xfa\xcf', 'macho'), (b'\xfe\xed\xfa\xce', 'macho')):
        if head.startswith(prefix):
            return kind, size, None
    return None, 0, None


def _mp3_frame(head):
    return (len(head) >= 4 and head[0] == 255 and head[1] & 0xe0 == 0xe0
            and head[1] & 0x18 != 0x08 and head[1] & 6 and head[2] >> 4 not in (0, 15)
            and head[2] & 0x0c != 0x0c)


def _image_package(head, size, tail):
    if head.startswith(b'xar!') and len(head) >= 28:
        header_size, version, toc_size = struct.unpack_from('>HHQ', head, 4)
        if version == 1 and 28 <= header_size < size and 0 < toc_size <= size - header_size:
            return 'pkg'
    if size >= 512 and tail[-512:-504] == b'koly\0\0\0\x04' and tail[-504:-500] == b'\0\0\x02\0':
        return 'dmg'
    if size < 17 * 2048:
        return None
    udf_start = False
    for sector in range(16, min(32, size // 2048)):
        descriptor = head[sector * 2048:sector * 2048 + 190]
        if len(descriptor) < 190:
            return None
        if descriptor[:7] == b'\x01CD001\x01':
            blocks = int.from_bytes(descriptor[80:84], 'little')
            block_size = int.from_bytes(descriptor[128:130], 'little')
            if (block_size == 2048 and descriptor[130:132] == b'\x08\x00'
                    and 16 < blocks == int.from_bytes(descriptor[84:88], 'big')
                    and blocks * block_size <= size and descriptor[156] >= 34):
                return 'iso'
        if descriptor[1:6] == b'BEA01':
            udf_start = True
        if udf_start and descriptor[1:6] in (b'NSR02', b'NSR03'):
            return 'udf'
    return None


def _plain_archive(stream, head, size):
    if head.startswith(_SEVEN):
        return _seven_at(stream, 0, size), '7z'
    if head.startswith((_RAR4, _RAR5)):
        return _rar_at(stream, 0, size, 5 if head.startswith(_RAR5) else 4), 'rar'
    if head.startswith((b'PK\x03\x04', _ZIP_END, b'PK\x07\x08')):
        return None, 'zip'
    if head.startswith(_GZIP) and size >= 20 and not head[3] & 0xe0:
        try:
            reader = zlib.decompressobj(31)
            if reader.decompress(head, 1) or reader.eof:
                return ArchiveSpan('gzip', 0, size), 'gzip'
        except zlib.error:
            pass
        return None, 'gzip'
    if head[:3] == b'BZh' and len(head) >= 14 and head[3] in b'123456789' and head[4:10] in (b'1AY&SY', b'\x17rE8P\x90'):
        return ArchiveSpan('bzip2', 0, size), 'bzip2'
    if head.startswith(b'\xfd7zXZ\0') and size >= 24 and zlib.crc32(head[6:8]) == int.from_bytes(head[8:12], 'little'):
        return ArchiveSpan('xz', 0, size), 'xz'
    if head.startswith(b'\x28\xb5\x2f\xfd') and size >= 8 and not head[4] & 8:
        return ArchiveSpan('zstd', 0, size), 'zstd'
    if len(head) >= 512 and head[257:262] == b'ustar':
        try:
            checksum = int(head[148:156].strip(b'\0 '), 8)
        except ValueError:
            checksum = -1
        if checksum == sum(head[:148]) + 8 * 32 + sum(head[156:512]):
            return ArchiveSpan('tar', 0, size), 'tar'
        return None, 'tar'
    return None, None


def _candidate_spans(stream, windows, size, cancelled):
    for start, data in windows:
        for match in _SCAN_MAGIC.finditer(data):
            position = start + match.start()
            if cancelled():
                return
            span = _span_at(stream, position, match.group(), size)
            if span:
                yield span


def _regions(stream, size, start, end, cancelled):
    position = start
    while position < end and not cancelled():
        length = min(_CHUNK + 7, end - position, size - position)
        yield position, _read(stream, position, length)
        position += _CHUNK


def _text(head, size):
    if not head:
        return size == 0
    encodings = (
        ('utf-16',) if head.startswith((b'\xff\xfe', b'\xfe\xff')) else ('utf-8-sig',)
    )
    for encoding in encodings:
        try:
            value = codecs.getincrementaldecoder(encoding)().decode(head, final=len(head) >= size)
        except UnicodeError:
            continue
        if value and all(character.isprintable() or character in '\r\n\t\f' for character in value):
            return True
    return False


def _inspect_file(path, size, deep, cancelled):
    with open(path, 'rb') as stream:
        head = stream.read(_WINDOW)
        tail_start = max(0, size - _WINDOW)
        tail = _read(stream, tail_start, size - tail_start) if tail_start else head
        plain, archive_hint = _plain_archive(stream, head, size)
        if plain:
            return FileType('archive', plain.format, plain)
        if archive_hint == 'zip':
            # A stored member can contain its own valid ZIP footer. Verify the
            # directory belonging to byte zero before searching for payloads.
            for match in reversed(list(re.finditer(re.escape(_ZIP_END), tail))):
                span = _zip_at_end(stream, tail_start + match.start(), size, expected_start=0)
                if span and span.start == 0:
                    return _classified_span(span, None, 0, None)
            return FileType('suspected' if size > _DIRECTORY_LIMIT else 'damaged',
                            'zip', detail='压缩目录未验证')
        if not archive_hint and (package := _image_package(head, size, tail)):
            return FileType('package', package)
        carrier, boundary, media_region = _media(stream, head, tail, size, tail_start)
        windows = [(0, head)]
        if tail_start:
            windows.append((tail_start, tail))
        if 0 < boundary < size and not any(offset <= boundary < offset + len(data) - 7 for offset, data in windows):
            windows.append((boundary, _read(stream, boundary, min(_WINDOW, size - boundary))))
        if media_region:
            start, end = media_region
            tail_data = max(start, end - _WINDOW)
            windows.extend((pos, _read(stream, pos, min(_WINDOW, end - pos))) for pos in {start, tail_data})
        for span in _candidate_spans(stream, windows, size, cancelled):
            result = _classified_span(span, carrier, boundary, media_region)
            if result:
                return result
        if deep and size > _WINDOW:
            ranges = [(boundary, size)]
            if media_region and media_region[0] < boundary:
                ranges.insert(0, media_region)
            for start, end in ranges:
                for span in _candidate_spans(stream, _regions(stream, size, start, end, cancelled), size, cancelled):
                    result = _classified_span(span, carrier, boundary, media_region)
                    if result:
                        return result
        if cancelled():
            return FileType('cancelled')
        limited = not deep and (size - boundary > 2 * _WINDOW or
                                bool(media_region and media_region[1] - media_region[0] > 2 * _WINDOW))
        if archive_hint:
            if size > _DIRECTORY_LIMIT and archive_hint in ('zip', '7z', 'rar'):
                return FileType('suspected', archive_hint,
                                detail='压缩目录未验证', limited=limited)
            return FileType('damaged', archive_hint, limited=limited)
        if carrier:
            return FileType('file', carrier, limited=limited or (carrier == 'iso-media' and not deep))
        from lyric_formats import identify_head
        if lyric := identify_head(Path(path), head):
            return FileType('file', lyric, limited=limited)
        if _text(head, size):
            return FileType('file', 'text', limited=limited)
        return FileType('unknown', limited=limited)


def _classified_span(span, carrier, boundary, media_region):
    if span.start == 0:
        return FileType('package' if span.package else 'archive', span.package or span.format, span)
    inside_media = media_region and media_region[0] <= span.start < span.end <= media_region[1]
    if span.start < boundary and not inside_media:
        return None
    return FileType('embedded', span.format, span, media=carrier if boundary and carrier != 'iso-media' else None)


def _directory_type(path):
    for root in (os.path.join(path, 'Contents'), path):
        try:
            with open(os.path.join(root, 'Info.plist'), 'rb') as handle:
                raw = handle.read(_HEADER_LIMIT + 1)
            if len(raw) > _HEADER_LIMIT:
                continue
            data = plistlib.loads(raw)
            executable = data.get('CFBundleExecutable') if isinstance(data, dict) else None
            if isinstance(executable, str) and executable and os.path.basename(executable) == executable:
                binary = os.path.join(root, 'MacOS' if root != path else '', executable)
                if os.path.isfile(binary):
                    return FileType('package', 'app')
        except (OSError, ValueError, TypeError, OverflowError, RecursionError, ExpatError, plistlib.InvalidFileException):
            continue
    return FileType('directory')


def volume_candidate(path):
    name = os.path.basename(path)
    return bool(stem_index.extract_part_info(name) or volume_parse.fuzzy_zip_split_prefix(name)
                or re.search(r'\.zip[^.]*$', name, re.I))


def volume_group_type(members, format_hint=None):
    fmt = None
    for member in members[:2]:
        header = volume_magic.read_header(member)
        fmt = next((kind for signatures, kind in (
            ((_SEVEN,), '7z'), ((_RAR4, _RAR5), 'rar'),
            ((b'PK\x03\x04', b'PK\x05\x06', b'PK\x07\x08'), 'zip'),
        ) if header.startswith(signatures)), None)
        if fmt:
            break
    if not fmt:
        fmt = format_hint if format_hint in ('zip', 'rar', '7z') else None
    detail = f'已确认 {len(members)} 卷'
    missing = missing_rar_part(members)
    if missing is not None:
        detail += f'，缺少第 {missing} 卷'
    elif not is_complete_volume_group(members):
        detail += '，缺少首卷'
    return FileType('volume', fmt, detail=detail)


def _volume_type(path, result):
    if result.kind == 'package' or not volume_candidate(path):
        return result
    name = os.path.basename(path)
    stem, suffix = os.path.splitext(path)
    # Avoid enumerating the directory for every standalone ZIP or RAR.
    if suffix in ('.zip', '.rar') and not volume_parse.parse_rar_part(name):
        sibling_suffixes = ('.z01', '.002') if suffix == '.zip' else ('.r00',)
        if not any(os.path.isfile(stem + ext) for ext in sibling_suffixes):
            return result
    parts = VolumeResolver.peek_volumes(path)
    if parts:
        return volume_group_type(parts, result.format)
    if result.kind not in ('file', 'embedded') and (
        volume_parse.parse_7z_split(name) or volume_parse.parse_rar_part(name)
        or re.search(r'\.(?:zip\.\d+|z\d{2}|r\d{2})$', name, re.I)
    ):
        return FileType('volume', result.format, detail='同组卷未确认')
    return result


def inspect_path(path, *, deep=False, cancelled=lambda: False, volumes=False):
    path = os.path.normcase(os.path.abspath(path))
    if cancelled():
        return FileType('cancelled')
    try:
        info = os.stat(path)
        if stat.S_ISDIR(info.st_mode):
            return _directory_type(path)
        if not stat.S_ISREG(info.st_mode):
            return FileType('unknown')
        key = (path, info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        with _CACHE_LOCK:
            entry = _CACHE.get(key)
            if entry and (entry[0] or not deep or not entry[1].limited):
                _CACHE.move_to_end(key)
                found = entry[1]
            else:
                found = None
        if found is None:
            found = _inspect_file(path, info.st_size, deep, cancelled)
            if not cancelled() and found.kind != 'cancelled':
                current = os.stat(path)
                if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns, current.st_ctime_ns) != key[1:]:
                    return FileType('unknown', detail='文件已变化，请重新检测', limited=True)
                with _CACHE_LOCK:
                    if deep or key not in _CACHE:
                        _CACHE[key] = (deep, found)
                        _CACHE.move_to_end(key)
                        while len(_CACHE) > _CACHE_LIMIT:
                            _CACHE.popitem(last=False)
        return _volume_type(path, found) if volumes and not cancelled() else found
    except OSError:
        return FileType('error')
