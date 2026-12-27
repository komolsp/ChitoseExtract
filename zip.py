from __future__ import annotations

import os

from archive_recognition import ArchiveRecognition
from timeline import Archive


class Zip(Archive):

    def __init__(self, file, password_list: list | None = None, del_after_unzip: bool = False, jap: bool = False
                 , covered: bool = False, format_type: str | None = None,
                 volumes: list = None, recognition: ArchiveRecognition | None = None):
        super(Zip, self).__init__(file)
        self.recognition = recognition
        # Assigned at discovery. A path inside a library is not proof of nesting.
        self.queued_root: bool | None = None  # True for intake, False for discovered children
        self.published_root = None
        self.partial_error = None
        if recognition is not None:
            covered = recognition.covered
            format_type = recognition.format_type
            if recognition.volumes:
                volumes = list(recognition.volumes)
        self.pw_list = []
        # None means unfiltered. Keep the complete directory for password checks.
        self.selected_members: frozenset[str] | None = None
        self.compression_ratio_info = {}
        self.del_after_unzip = del_after_unzip and not (recognition and recognition.preserve_source)
        self.jap = jap
        self.covered = covered
        self.format_type = format_type
        self.set_password([] if password_list is None else password_list)
        self.volumes = volumes
        self.namelist_scanned = False
        self.scan_fingerprint = None
        self.scan_password = None
        self.preferred_passwords: tuple[str, ...] = ()
        self.scan_preferred_passwords: tuple[str, ...] = ()
        self.extract_password_verified = False
        self.extract_verified_password = None
        self.extract_verification_fingerprint = None
        self.password_probe_info = {}
        self.manual_password_only = False

    def _scan_fingerprint(self):
        paths = tuple(sorted(self.volumes or [self.path]))
        stats = []
        for path in paths:
            try:
                stat = os.stat(path)
                stats.append((stat.st_dev, stat.st_ino, stat.st_mtime_ns, stat.st_size))
            except OSError:
                stats.append((0, 0))
        return (paths, tuple(stats))

    def mark_namelist_scanned(self, password=None):
        self.namelist_scanned = True
        self.scan_fingerprint = self._scan_fingerprint()
        self.scan_preferred_passwords = self.preferred_passwords
        if password is not None:
            self.scan_password = password

    def invalidate_namelist_scan(self):
        self.namelist_scanned = False
        self.scan_fingerprint = None
        self.scan_password = None
        self.password_probe_info = {}

    def namelist_password(self):
        """返回取得当前目录列表时使用的密码候选，不代表已通过解压验证。"""
        if not self.is_namelist_current():
            return ''
        return self.scan_password if self.scan_password is not None else ''

    def mark_extract_password_verified(self, password):
        self.extract_password_verified = True
        self.extract_verified_password = '' if password is None else password
        self.extract_verification_fingerprint = self._scan_fingerprint()

    def invalidate_extract_password_verification(self):
        self.extract_password_verified = False
        self.extract_verified_password = None
        self.extract_verification_fingerprint = None

    def is_extract_password_verified(self) -> bool:
        return bool(
            self.extract_password_verified
            and self.extract_verification_fingerprint == self._scan_fingerprint()
        )

    def is_encrypted(self) -> bool:
        if self.compression_ratio_info.get('encrypted'):
            return True
        recognition = self.current_recognition()
        return bool(recognition and recognition.password_required)

    def current_recognition(self) -> ArchiveRecognition | None:
        recognition = self.recognition
        if recognition is None or not recognition.matches_current_file(self.path):
            return None
        return recognition

    def apply_open_result(
        self,
        format_type: str | None,
        covered: bool,
        *,
        encrypted: bool | None = None,
    ):
        """同步成功的打开策略；旧字段保留给现有调用方。"""
        self.format_type = format_type
        self.covered = covered
        recognition = self.current_recognition()
        if recognition is not None:
            self.recognition = recognition.with_open_result(
                format_type=format_type,
                covered=covered,
                encrypted=encrypted,
            )

    def is_format(self, format_type: str) -> bool:
        recognition = self.current_recognition()
        if recognition is not None and recognition.is_format(format_type):
            return True
        wanted = (format_type or '').lower()
        if (self.format_type or '').lower() == wanted:
            return True
        extension = (self.extension or os.path.splitext(self.path)[1]).lower()
        extension_formats = {
            'zip': ('.zip', '.cbz', '.jar'),
            '7z': ('.7z', '.cb7'),
            'rar': ('.rar', '.cbr'),
        }
        return extension in extension_formats.get(wanted, ())

    def container_requires_password(self) -> bool:
        """压缩包标记为加密时，须先通过 7z l 验证密码。"""
        return self.is_encrypted()

    def requires_manual_password(self) -> bool:
        return bool(
            self.manual_password_only
            or self.compression_ratio_info.get('manual_password_only')
        )

    def manual_7z_probe_info(self) -> dict:
        probe = self.compression_ratio_info.get('manual_7z_probe')
        return probe if isinstance(probe, dict) else {}

    @staticmethod
    def format_manual_7z_status_detail(path: str, probe: dict | None = None) -> str:
        """运行状态栏补充说明：特殊 7z 特征 + 操作提示。"""
        name = os.path.basename(path or '')
        probe = probe or {}
        traits: list[str] = []
        if probe.get('listable_without_password'):
            traits.append('仅内容加密')
        if probe.get('blocks') == 1:
            traits.append('单Block')
        if probe.get('store_encrypted'):
            traits.append('Copy存储')
        file_size = probe.get('file_size')
        if isinstance(file_size, int) and file_size > 0:
            if file_size >= 1024 ** 3:
                traits.append(f'{file_size / (1024 ** 3):.1f}GB')
            else:
                traits.append(f'{file_size // (1024 * 1024)}MB')
        tail = '双击任务填密码'
        if traits:
            return f'{name} · {" · ".join(traits)} · {tail}'
        return f'{name} · {tail}'

    def manual_password_candidates(self) -> list[str]:
        """用户侧密码：特殊 7z 仅认备注；其它场景含 RJ / 文件名。"""
        if self.requires_manual_password():
            return [self.note] if self.note else []
        ordered: list[str] = []
        for pw in (self.note, self.RJ_code, self.filename):
            if pw and pw not in ordered:
                ordered.append(pw)
        return ordered

    def is_namelist_current(self) -> bool:
        if not (
            self.namelist_scanned
            and bool(self.file_list)
            and self.scan_fingerprint == self._scan_fingerprint()
        ):
            return False
        if self.scan_password is not None and self.pw_list:
            if self.scan_password == '':
                return not self.is_encrypted()
            return self.scan_password in self.pw_list
        return True

    def verified_password(self):
        """仅返回已通过真实文件探测或正式解压验证的密码。"""
        if not self.is_extract_password_verified():
            return ''
        return self.extract_verified_password

    def set_password(self, password_list):
        self.pw_list = [pw for pw in password_list if pw]
        if self.RJ_code and self.RJ_code not in self.pw_list:
            self.pw_list.insert(0, self.RJ_code)
        if self.filename and self.filename not in self.pw_list:
            self.pw_list.append(self.filename)

    def prioritize_passwords(self, latest: tuple[str, ...]):
        self.preferred_passwords = tuple(dict.fromkeys(
            pw for pw in (self.note, *latest) if pw
        ))
        self.pw_list = list(dict.fromkeys((*self.preferred_passwords, *self.pw_list)))

    def set_note(self, note):
        stale = {self.note}
        if self.note and self.RJ_code != self._base_rj:
            stale.add(self.RJ_code)
        super().set_note(note)
        self.invalidate_namelist_scan()
        self.invalidate_extract_password_verification()
        self.preferred_passwords = tuple(p for p in self.preferred_passwords if p not in stale)
        self.scan_preferred_passwords = ()
        self.pw_list = list(dict.fromkeys(p for p in (
            self.note, self.RJ_code, *(p for p in self.pw_list if p not in stale), self.filename
        ) if p))

    def extend(self, old: Archive):
        recognition = self.recognition
        candidate = (self.namelist_password() if recognition and len(self.file_list) == 1
                     and recognition.is_format('7z') else '')
        fingerprint = self.scan_fingerprint

        if isinstance(old, Zip) and old.pw_list:
            for pw in reversed(old.pw_list[:3]):
                if pw and pw not in self.pw_list:
                    self.pw_list.insert(0, pw)
            self.invalidate_namelist_scan()
        inherited = getattr(old, '_base_rj', old.RJ_code) if old.note else old.RJ_code
        if self.RJ_code is None and inherited:
            self.RJ_code = inherited
            if self.RJ_code not in self.pw_list:
                self.pw_list.insert(0, self.RJ_code)
        if old.note:
            self.set_note(old.note)
        # Reuse only the directory, never promote a candidate to a verified password.
        if (candidate and candidate == self.note and self.pw_list[:1] == [candidate]
                and len(self.file_list) == 1 and recognition and self.is_format('7z') and not recognition.is_volume
                and not self.requires_manual_password() and self.current_recognition() is recognition
                and fingerprint == self._scan_fingerprint()):
            self.prioritize_passwords(())
            self.mark_namelist_scanned(candidate)
