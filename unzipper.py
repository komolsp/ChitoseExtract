from __future__ import annotations

import os
import file_safety
import re
import stat
from contextlib import contextmanager

from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory

import file_ops
import archive_registry
import zip_wz_aes
from workflow_pause import pause_checkpoint
from file_type_detection import FileType, inspect_path, volume_candidate
from archive_recognition import (
    ArchiveRecognition,
    RecognitionContext,
    recognize_archive,
    ArchiveRecognitionCache,
    ExtractBackend,
    ArchiveEncryption,
)
from seven_z_driver import (
    SevenZDriver,
    JapDecodeError,
    GetNamelistError,
    NoFile2ProcessError,
    UnzipError,
    is_password_error_message,
)
from unzip_process_pool import ProcessResourceManager, run_archive_batches

from zip import Zip


# 套娃内层加密包扫描时，先用 7z l 快速试探的密码数量上限（RJ/备注/文件名优先）
NESTED_PASSWORD_PROBE_LIMIT = 16


class Unzipper():

    def __init__(self, logger, resource_manager: ProcessResourceManager, seven_z_path=None,
                 on_volume_group=None, recognitions=None, on_stage=None):
        self.on_stage = on_stage
        self.logger = logger
        self.driver = SevenZDriver(seven_z_path)

        self.resource = resource_manager
        self._staged_siblings = {}
        self.on_volume_group = on_volume_group
        self.recognitions = recognitions if recognitions is not None else ArchiveRecognitionCache()

    def recognize_path(self, path, context=RecognitionContext.TOP_LEVEL):
        cache = getattr(self, 'recognitions', None)
        if cache is None:
            return recognize_archive(path, context=context)
        return cache.get(path, context)

    def inspect_input_tree(self, path, *, depth=0, max_depth=8):
        """Read file facts for the queue without writing, extracting or testing keys."""
        from volume.rename import current_path_for_drag

        pause_checkpoint()
        path = current_path_for_drag(path) or path
        context = RecognitionContext.NESTED if depth else RecognitionContext.TOP_LEVEL
        if not os.path.isdir(path):
            result = self.recognize_path(path, context)
            detected = result.file_type
            if result.is_volume or (detected and detected.kind != 'package' and volume_candidate(path)):
                detected = inspect_path(path, volumes=True)
            yield path, result, detected
            return

        detected = inspect_path(path)
        if detected.kind != 'directory':
            yield path, None, detected
            return
        if depth > max_depth:
            return
        try:
            with os.scandir(path) as entries:
                for entry in entries:
                    if file_safety.is_link(entry.path):
                        continue
                    is_dir = entry.is_dir(follow_symlinks=False)
                    if not is_dir and entry.is_dir():
                        continue
                    yield from self.inspect_input_tree(
                        entry.path, depth=depth + int(is_dir), max_depth=max_depth,
                    )
        except OSError:
            yield path, None, FileType('error')

    def _namelist_strategies(self, zip: Zip, is_volume: bool):
        from volume.resolver import is_standard_volume_group
        if is_volume and zip.volumes and is_standard_volume_group(zip.volumes):
            return [(None, False)]
        recognition = zip.current_recognition()
        if recognition is not None and recognition.is_volume == is_volume:
            strategies = recognition.strategy_pairs()
            if strategies:
                return strategies
        return file_ops.build_archive_open_strategies(
            file_ops.ArchiveProbe(True, covered=zip.covered, format_type=zip.format_type),
            zip.extension,
            zip.path,
            is_volume=is_volume,
        )

    def _reject_covered_namelist(self, zip: Zip, covered: bool) -> bool:
        """标准压缩包禁止接受 covered 策略的伪列目录结果。"""
        recognition = zip.current_recognition()
        if recognition and recognition.payload:
            return False
        return covered and not file_ops.should_allow_covered_open_strategy(
            zip.path, zip.extension or '',
        )

    @staticmethod
    def _is_nested_encrypted_item_error(message: str) -> bool:
        """外层密码正确但内层加密项解压失败（如 CRC Failed in encrypted file: inner.zip）。"""
        if not message:
            return False
        lowered = message.lower()
        return 'encrypted file' in lowered and ':' in message

    def _extracted_archive_is_genuine(self, archive_path: str) -> bool:
        """解出的内层压缩包须结构有效，防止外层错误密码产生的损坏碎片。"""
        if not os.path.isfile(archive_path):
            return False
        try:
            if os.path.getsize(archive_path) < 22:
                return False
        except OSError:
            return False

        ext = os.path.splitext(archive_path)[1].lower()
        if ext in ('.zip', '.7z', '.rar') and not file_ops.has_leading_archive_magic(archive_path):
            return False

        for format_type, covered in ((None, False),):
            try:
                namelist, info = self.driver.get_namelist(
                    compress_file=archive_path,
                    password='',
                    jap=False,
                    covered=covered,
                    format_type=format_type,
                )
            except (GetNamelistError, JapDecodeError):
                continue
            if not namelist:
                continue
            if info.get('encrypted'):
                return True
            ok, _msg = self.driver.test_archive(
                compress_file=archive_path,
                password='',
                jap=False,
                covered=covered,
                format_type=format_type,
            )
            if ok:
                return True
        if not file_ops.is_standard_archive_file(archive_path):
            return recognize_archive(
                archive_path,
                context=RecognitionContext.NESTED,
            ).is_candidate
        return False

    def _output_has_usable_partial_extract(self, output_path: str) -> bool:
        """外层因内层加密项报错时，是否已解出可继续处理的真实内层压缩包。"""
        if not output_path or not os.path.isdir(output_path):
            return False
        try:
            names = os.listdir(output_path)
        except OSError:
            return False
        for name in names:
            full = os.path.join(output_path, name)
            if not os.path.isfile(full):
                continue
            ext = os.path.splitext(name)[1].lower()
            if ext not in ('.zip', '.7z', '.rar', '.001', '.ha'):
                continue
            if self._extracted_archive_is_genuine(full):
                return True
        return False

    def work_root_has_valid_inner_archive(self, work_root: str | None) -> bool:
        return self._output_has_usable_partial_extract(work_root or '')

    def _can_accept_partial_inner_extract(self, zip: Zip, msg: str, *, verified: bool) -> bool:
        """外层密码已被可靠验证，仅内层加密项解压报错。"""
        if zip.compression_ratio_info.get('verify_during_extract'):
            return False
        if self._namelist_password_needs_extract_confirmation(zip):
            # ZIP 使用错误密码通常也能列出目录，不能把目录扫描状态当作验密成功。
            return False
        if not verified or not self._is_nested_encrypted_item_error(msg or ''):
            return False
        password = zip.namelist_password()
        return bool(password)

    @staticmethod
    def _needs_fragment_check(zip):
        recognition = zip.current_recognition()
        # A validated byte range is extracted as a real archive, not with -t#.
        return zip.covered and not (recognition and recognition.payload)

    def _extract_is_wrong_password_garbage(self, output_path: str) -> bool:
        """加密包在错误密码/隐写模式下解出的纯碎片垃圾。"""
        if not output_path or not os.path.isdir(output_path):
            return False
        try:
            names = os.listdir(output_path)
        except OSError:
            return False
        if not names:
            return False
        for name in names:
            full = os.path.join(output_path, name)
            if os.path.isdir(full):
                return False
            if not file_ops.is_covered_extract_junk_basename(name):
                return False
        return True

    def _resolve_password_with_namelist(self, zip: Zip) -> bool:
        """用 7z l 试密码，避免整包 7z x 逐个试错。"""
        if zip.is_namelist_current():
            return True

        compress = zip.path
        # 探测阶段必须只读：非只读的分卷判定会触发 normalize 改名，
        # 此处仅用于选择策略，不该在真正解压前改动磁盘上的分卷文件名。
        is_volume = len(zip.volumes or []) > 1 or file_ops.is_volume_zip(compress, readonly=True)
        strategies = self._namelist_strategies(zip, is_volume)
        original_passwords = list(zip.pw_list)

        def get_namelist(password, format_type, covered):
            options = dict(
                compress_file=compress, password=password, covered=covered,
                format_type=format_type, recognition=zip.current_recognition(),
            )
            try:
                return self.driver.get_namelist(jap=zip.jap, **options)
            except JapDecodeError:
                zip.jap = True
                return self.driver.get_namelist(jap=True, **options)

        if zip.file_list and zip.pw_list:
            password = zip.pw_list[0]
            for format_type, covered in strategies:
                try:
                    namelist, info = get_namelist(password, format_type, covered)
                except GetNamelistError as err:
                    if is_password_error_message(err.error_info):
                        break
                    continue
                if namelist:
                    if self._reject_covered_namelist(zip, covered):
                        continue
                    zip.file_list = list(dict.fromkeys(namelist))
                    zip.compression_ratio_info = info
                    zip.apply_open_result(
                        format_type,
                        covered,
                        encrypted=bool(info.get('encrypted')),
                    )
                    if self._namelist_password_needs_extract_confirmation(zip):
                        zip.pw_list = original_passwords
                    else:
                        zip.pw_list = [password]
                    zip.mark_namelist_scanned(password)
                    return True
            zip.invalidate_namelist_scan()

        for password in zip.pw_list:
            for format_type, covered in strategies:
                try:
                    namelist, info = get_namelist(password, format_type, covered)
                except GetNamelistError as err:
                    if 'Wrong password' in err.error_info:
                        break
                    continue
                if namelist:
                    if self._reject_covered_namelist(zip, covered):
                        continue
                    zip.file_list = list(dict.fromkeys(namelist))
                    zip.compression_ratio_info = info
                    zip.apply_open_result(
                        format_type,
                        covered,
                        encrypted=bool(info.get('encrypted')),
                    )
                    if self._namelist_password_needs_extract_confirmation(zip):
                        zip.pw_list = original_passwords
                    else:
                        zip.pw_list = [password]
                    zip.mark_namelist_scanned(password)
                    return True
        return False

    def _stage(self, text):
        if getattr(self, 'on_stage', None):
            self.on_stage(text)

    def _emit_unzip_progress(self, current: int, total: int):
        if total <= 0:
            total = 1
        current = min(max(current, 0), total)
        self._stage(f'解压中 {current}/{total}')
        self.resource.log_queue.put(('unzip', f'解压中 {current}/{total}'))

    def _confirm_standard_encrypted_password(
        self,
        zip: Zip,
        compress_file: str,
        password: str,
        *,
        covered: bool,
        format_type: str | None,
        encrypted: bool,
        member: str | None = None,
    ) -> bool:
        """不能隔离验证的加密包保留独立测试。"""
        if not encrypted:
            return True
        if not password and zip.is_format('rar'):
            return False
        recognition = zip.current_recognition()
        ext = (zip.extension or os.path.splitext(compress_file)[1]).lower()
        is_zip = zip.is_format('zip') or file_ops.zip_has_encrypted_entries(
            compress_file,
        )
        if is_zip:
            if not password or member is None or covered:
                return bool(password)
            ok, _message = self.driver.test_archive(
                compress_file, password, zip.jap, covered, format_type,
                recognition, member=member,
            )
            return ok
        if (
            zip.is_format('7z')
            and zip.password_probe_info.get('content_only_encryption') is False
        ):
            # 已识别加密目录头，或已通过独立目录探针确认需要密码。
            # 此处只保留非空候选，最终正确性仍由随后的完整 7z x + CRC 决定，
            # 避免先 7z t、再 7z x 对大包做两次全量读取。
            return bool(password)
        is_direct_known_archive = bool(
            recognition
            and recognition.is_direct_archive
            and (zip.is_format('7z') or zip.is_format('rar'))
        )
        if not (
            file_ops.is_standard_archive_file(compress_file)
            or is_direct_known_archive
        ):
            return True
        if ext in ('.7z', '.rar', '.zip') or is_direct_known_archive:
            self._stage('正在整包校验')
            ok, _msg = self.driver.test_archive(
                compress_file=compress_file,
                password=password,
                jap=zip.jap,
                covered=covered,
                format_type=format_type,
                recognition=recognition,
            )
            return ok
        return True

    _MANUAL_7Z_LOG = (
        '特殊 7z 压缩包（仅内容加密 + 单 Block 大包），已跳过密码库试密；'
        '请双击任务在备注中填写密码后重试：{}'
    )

    def _mark_manual_password_7z(self, zip: Zip, probe: dict | None = None):
        zip.manual_password_only = True
        zip.compression_ratio_info['manual_password_only'] = True
        if probe:
            zip.compression_ratio_info['manual_7z_probe'] = probe

    def _passwords_for_load_namelist(
        self,
        zip: Zip,
        *,
        scan_path: str,
    ) -> list[str] | None:
        """
        返回试密列表；None 表示沿用常规 pw_list；
        空列表表示已识别为特殊 7z 且无用户侧密码，应中止。
        """
        recognition = zip.current_recognition()
        is_direct_7z = bool(
            recognition and recognition.is_direct_archive and zip.is_format('7z')
        )
        ext = (zip.extension or os.path.splitext(scan_path)[1]).lower()
        if not (
            (ext == '.7z' and file_ops.is_standard_archive_file(scan_path))
            or is_direct_7z
        ):
            return None

        if zip.requires_manual_password():
            manual = zip.manual_password_candidates()
            if not manual:
                self.logger.warning(self._MANUAL_7Z_LOG.format(os.path.normpath(scan_path)))
            return manual

        # The recognizer already checked the directory range and CRC. Only skip
        # the empty-password probe; listing and full extraction still run.
        span = recognition.file_type.payload if recognition and recognition.file_type else None
        if (is_direct_7z and span and span.encrypted_header and not recognition.is_volume
                and not zip.covered and not zip.jap and len(zip.volumes or ()) <= 1):
            zip.password_probe_info = {'header_password_required': True,
                                       'content_only_encryption': False}
            return None

        probe = self.driver.probe_content_encrypted_single_block(
            scan_path,
            jap=zip.jap,
            covered=zip.covered,
            format_type=zip.format_type,
        )
        zip.password_probe_info = dict(probe)
        if not probe.get('content_encrypted_solid'):
            return None

        self._mark_manual_password_7z(zip, probe)
        manual = zip.manual_password_candidates()
        self.logger.warning(self._MANUAL_7Z_LOG.format(os.path.normpath(scan_path)))
        return manual

    @staticmethod
    def _independent_7z_files(archive, recognition, info, names):
        # Defer only when we can verify every file after a single full extraction.
        probe = archive.password_probe_info
        if not (recognition and recognition.context is RecognitionContext.TOP_LEVEL
                and recognition.actual_format == '7z' and recognition.is_direct_archive
                and not recognition.payload and not recognition.is_volume
                and len(archive.volumes or ()) <= 1 and not archive.covered
                and probe.get('content_only_encryption') and probe.get('solid') is False
                and info.get('selective') and info.get('all_files_encrypted')
                and len(names) > 1 and probe.get('blocks') == len(names)):
            return False
        blocks = [block for _, size, block in info['batch_entries'] if size is not None]
        return len(blocks) == len(names) == len(set(blocks)) and all(blocks)

    def load_namelist(self, zip: Zip, *, password_probe_limit: int | None = None):
        from volume.probe import try_expand_volumes

        if zip.is_namelist_current():
            return True

        scan_path = zip.path
        self._stage('正在读取目录')
        manual_passwords = self._passwords_for_load_namelist(
            zip, scan_path=scan_path,
        )
        plain_listing = zip.password_probe_info.pop('plain_listing', None)
        if manual_passwords is not None:
            if not manual_passwords:
                return False
            passwords = manual_passwords
        else:
            passwords = self._ordered_password_candidates(zip, password_probe_limit)
        recognition = zip.current_recognition()
        is_direct_known_archive = bool(
            recognition
            and recognition.is_direct_archive
            and any(zip.is_format(fmt) for fmt in ('zip', '7z', 'rar'))
        )
        # Reuse only the identical, successful empty-password 7z listing.
        # Consume it once so encoding retries and alternate strategies run normally.
        reuse_listing = (
            plain_listing and is_direct_known_archive and zip.is_format('7z')
            and not recognition.password_required and not recognition.payload
            and not recognition.is_volume and len(zip.volumes or ()) <= 1
            and not zip.covered and self._namelist_strategies(zip, False)[:1] == [(zip.format_type, False)]
        )
        content_listing = zip.password_probe_info.pop('content_listing', None)
        if content_listing:
            self._stage('正在检查加密信息')
        elif zip.password_probe_info.get('header_password_required') or zip.container_requires_password():
            self._stage('正在验证密码')
        aes_match = None
        if reuse_listing:
            passwords.insert(0, '')
        elif recognition and recognition.backend is ExtractBackend.WZ_AES:
            if not passwords:
                return False
            try:
                aes_match = zip_wz_aes.match_password(scan_path, passwords)
            except zip_wz_aes.WzAesZipError:
                return False
            if aes_match is None:
                return False
            passwords = [aes_match] + [password for password in passwords if password != aes_match]
        elif (recognition and recognition.encryption is ArchiveEncryption.ZIP_CRYPTO
              and recognition.is_direct_archive and not recognition.is_volume):
            passwords = [pw for pw in passwords if pw]
        elif recognition and recognition.skips_password_probes:
            passwords = ['']
        elif file_ops.is_standard_archive_file(zip.path) or is_direct_known_archive:
            if zip.is_format('7z') or (zip.is_format('rar') and zip.container_requires_password()):
                passwords = [pw for pw in passwords if pw]
            elif '' not in passwords:
                passwords.insert(0, '')
        elif '' not in passwords:
            passwords.insert(0, '')
        if not zip.volumes:
            zip.volumes = [zip.path]

        namelist = []
        compression_ratio_info = {}
        matched_password = None
        scan_anchor = zip.path
        list_error = None
        for _expand_retry in range(3):
            namelist = []
            compression_ratio_info = {}
            is_volume = len(zip.volumes) > 1 or file_ops.is_volume_zip(zip.path, readonly=True)
            strategies = self._namelist_strategies(zip, is_volume)
            scan_volumes = zip.volumes[:1] if is_volume else zip.volumes
            expanded = False
            for volume in scan_volumes:
                for password in (aes_match,) if aes_match else passwords:
                    wrong_password = False
                    volume_namelist = []
                    strategy_ratio_info = {}
                    for format_type, covered in strategies:
                        retry = True
                        while retry:
                            try:
                                options = {'listing_output': plain_listing} if reuse_listing else {}
                                if (content_listing and not covered and not is_volume
                                        and format_type == zip.format_type and not zip.jap):
                                    options['listing_output'] = content_listing
                                reuse_listing = False
                                volume_namelist, strategy_ratio_info = self.driver.get_namelist(
                                    compress_file=volume,
                                    password=password,
                                    jap=zip.jap,
                                    covered=covered,
                                    format_type=format_type,
                                    recognition=zip.current_recognition(), **options,
                                )
                            except GetNamelistError as err:
                                if 'Wrong password' in err.error_info:
                                    wrong_password = True
                                    break
                                elif not zip.jap and file_ops.encode_detect(
                                    err.error_info.split(':', 1)[-1] if ':' in err.error_info else err.error_info
                                ):
                                    zip.jap = True
                                    continue
                                from volume.probe import anchor_relates_to_volumes
                                current = list(zip.volumes) if zip.volumes else [volume]
                                new_volumes = try_expand_volumes(current, err.error_info)
                                if (new_volumes and new_volumes != current
                                        and anchor_relates_to_volumes(scan_anchor, new_volumes)):
                                    zip.volumes = new_volumes
                                    zip.path = new_volumes[0]
                                    self.logger.info(
                                        '  7-Zip 提示缺少分卷，已补全： [{}]'.format(
                                            '],['.join(new_volumes),
                                        )
                                    )
                                    expanded = True
                                if list_error is None:
                                    list_error = err.error_info
                                retry = False
                                break
                            except JapDecodeError:
                                zip.jap = True
                            else:
                                if volume_namelist and self._reject_covered_namelist(zip, covered):
                                    volume_namelist = []
                                    retry = False
                                    continue
                                # For a single encrypted member, 7z t would decode the
                                # entire payload. Verify once in a private extraction directory.
                                defer = (
                                    password and not covered and not is_volume and not zip.jap
                                    and recognition and recognition.is_direct_archive
                                    and len(volume_namelist) == 1
                                    and strategy_ratio_info.get('encrypted_member')
                                    and (recognition.encryption is ArchiveEncryption.ZIP_CRYPTO
                                         or (zip.is_format('7z') and bool(content_listing)))
                                )
                                if (password and content_listing and not is_volume and not covered
                                        and not zip.jap and self._independent_7z_files(
                                            zip, recognition, strategy_ratio_info, volume_namelist)):
                                    defer = True
                                    strategy_ratio_info['require_full_manifest'] = True
                                if defer:
                                    strategy_ratio_info['verify_during_extract'] = True
                                elif volume_namelist and not self._confirm_standard_encrypted_password(
                                    zip, volume, password, covered=covered, format_type=format_type,
                                    encrypted=bool(strategy_ratio_info.get('encrypted')),
                                    member=strategy_ratio_info.get('encrypted_member'),
                                ):
                                    volume_namelist = []
                                    retry = False
                                    if (recognition and recognition.is_direct_archive and not is_volume
                                            and not covered and format_type == recognition.actual_format):
                                        wrong_password = True
                                        break
                                    continue
                                zip.apply_open_result(
                                    format_type,
                                    covered,
                                    encrypted=bool(strategy_ratio_info.get('encrypted')),
                                )
                                compression_ratio_info = strategy_ratio_info
                                if covered or format_type:
                                    self.logger.debug(
                                        '压缩包打开策略成功："{}" format={} covered={}'.format(
                                            os.path.normpath(volume), format_type, covered,
                                        )
                                    )
                                retry = False
                                break
                        if wrong_password:
                            break
                        if volume_namelist:
                            break
                    if wrong_password:
                        continue
                    if volume_namelist:
                        namelist.extend(volume_namelist)
                        matched_password = password
                        if not self._namelist_password_needs_extract_confirmation(zip):
                            start_at = passwords.index(password)
                            passwords = passwords[start_at:]
                        break
                else:
                    break
                if namelist:
                    break

            if expanded and not namelist:
                continue
            break
        if len(namelist) > 0:
            if compression_ratio_info.get('encrypted') and matched_password is None:
                return False
            if (
                compression_ratio_info.get('encrypted')
                and matched_password == ''
                and (
                    file_ops.is_standard_archive_file(zip.path)
                    or bool(
                        zip.current_recognition()
                        and zip.current_recognition().is_direct_archive
                    )
                )
                and any(zip.is_format(fmt) for fmt in ('7z', 'rar', 'zip'))
            ):
                return False
            namelist = list(dict.fromkeys(namelist))
            if len(namelist) == 1:
                rj = re.compile(r'[RBV]J(\d{6}|\d{8})(?!\d+)').search(namelist[0].upper())
                if rj and rj.group() not in passwords:
                    passwords.insert(0, rj.group())
            if compression_ratio_info.get('verify_during_extract'):
                passwords = list(dict.fromkeys([*passwords, *self._ordered_password_candidates(zip)]))
            zip.pw_list = passwords
            zip.file_list = namelist
            zip.compression_ratio_info = compression_ratio_info
            zip.mark_namelist_scanned(matched_password)
            if compression_ratio_info.get('verify_during_extract'):
                self.logger.info('目录已读取，密码将在完整解压时验证 [%s]', zip.path)
            elif compression_ratio_info.get('encrypted') and matched_password:
                self.logger.info(
                    '密码候选已匹配，等待完整解压校验： [{}]'.format(zip.path),
                )
            return True
        if list_error:
            if recognition and recognition.payload:
                self.logger.warning('隐写压缩包目录读取失败 [%s]：%s', zip.path, list_error)
            else:
                self.logger.debug('档案目录读取失败 [{}]：{}'.format(zip.path, list_error))
        return False

    @staticmethod
    def _ordered_password_candidates(zip: Zip, limit: int | None = None) -> list[str]:
        if zip.requires_manual_password():
            ordered = zip.manual_password_candidates()
        else:
            ordered = list(dict.fromkeys(pw for pw in zip.pw_list if pw))
        if limit is not None and limit > 0:
            return ordered[:limit]
        return ordered

    def _resolve_encrypted_password(self, zip: Zip) -> bool:
        """取得可用的非空密码候选；最终正确性由正式解压退出码确认。"""
        if zip.is_extract_password_verified():
            return bool(zip.verified_password())
        if zip.is_namelist_current():
            return bool(zip.namelist_password())
        return self.load_namelist(zip)

    def unzip(self, zip: Zip, output_path, thread_threshold_mb, thread_compression_ratio):
        zip.partial_error = None
        if zip.recognition and zip.recognition.payload and not zip.current_recognition():
            self.logger.error('压缩载体已变更，请重新检测：%s', zip.path)
            return None
        if zip.volumes and len(zip.volumes) > 1:
            from volume.rename import resolve_volume_paths_on_disk
            from volume.resolver import missing_rar_part
            synced = resolve_volume_paths_on_disk(list(zip.volumes))
            if synced != zip.volumes:
                zip.volumes = synced
                zip.path = synced[0]
                zip.invalidate_namelist_scan()
            missing = missing_rar_part(zip.volumes)
            if missing is not None:
                self.logger.error('RAR 分卷缺少第 %s 卷，补齐后重试：[%s]', missing, zip.path)
                return None
        size = 0
        if zip.volumes:
            for volume in zip.volumes:
                if not os.path.isfile(volume):
                    self.logger.error(
                        '  分卷文件不存在，跳过解压 [{}]'.format(volume),
                    )
                    return None
                size += os.path.getsize(volume) / (1024 * 1024)
        self.logger.debug('尝试解压[{}]'.format(zip.path))
        self._emit_unzip_progress(0, 1)
        staged = self._staged_siblings.pop(zip.path, None)
        if staged and staged[1].matches_current_file(zip.path) and not os.path.lexists(output_path):
            pause_checkpoint()
            try:
                staged[0].rename(output_path)
            except OSError as err:
                self.logger.warning('无法提交同层内包的产物，将单独解压 [%s]：%s', zip.path, err)
            else:
                zip.pw_list = ['']
                self._emit_unzip_progress(1, 1)
                return output_path
        if (
            len(zip.volumes or ()) > 1 and zip.is_format('rar')
            and zip.is_namelist_current() and not zip.container_requires_password()
        ):
            if self.single_threaded_unzip(zip, output_path, known_password=True):
                return output_path
            return None

        if (
            not zip.is_namelist_current() and zip.container_requires_password()
            and self._encrypted_7z_opted_in(zip, zip.current_recognition())
            and not self.load_namelist(zip)
        ):
            self.logger.error('内层 7z 目录读取或密码验证失败 [%s]', zip.path)
            return None

        if zip.is_namelist_current() and zip.pw_list:
            batches = self._plan_archive_batches(zip, size, thread_threshold_mb, thread_compression_ratio)
            if batches and not os.path.lexists(output_path):
                if self._extract_archive_batches(zip, output_path, batches):
                    return output_path
                if not zip.is_namelist_current():
                    return None
                self.logger.info('分批解压已停止，改用整包解压 [%s]', zip.path)
                self._emit_unzip_progress(0, 1)
            if self.single_threaded_unzip(zip, output_path, known_password=True):
                return output_path
            deferred = zip.compression_ratio_info.get('verify_during_extract')
            zip.invalidate_namelist_scan()
            if deferred:
                # All candidates, including those beyond the nested scan limit,
                # have already been tried in isolated directories.
                return None

        # 加密包：7z l + 7z t 找密码，禁止 password_collision 逐文件试探（极慢）
        if zip.container_requires_password():
            if not self._resolve_encrypted_password(zip):
                self.logger.error(
                    " 文件[' {} ']解压失败,无匹配的解压码".format(zip.path)
                )
                return None
            if self.single_threaded_unzip(zip, output_path):
                return output_path
            self.logger.info(
                " 文件[' {} ']解压失败,密码验证未通过".format(zip.path)
            )
            return None

        if zip.covered:
            # 隐写载体以前先局部解出探测文件，再整包解压，导致探测文件被重复
            # 读取和写入。这里仅对已由 probe 标记为 covered 的载体改为一次
            # 整包解压；标准 ZIP/7z/RAR、分卷仍走原有分支。
            if self.single_threaded_unzip(zip, output_path):
                return output_path
            return None

        if zip.volumes and len(zip.volumes) > 1:
            self.logger.info(
                '  分卷组解压 [' + '],['.join(zip.volumes) + ']',
            )
            if not self._resolve_password_with_namelist(zip):
                self.logger.error(f" 文件[' {zip.path} ']解压失败,无匹配的解压码")
                return None
            if not self.single_threaded_unzip(zip, output_path, known_password=True):
                return None
            return output_path

        if not zip.file_list and not zip.covered:
            # 之前从未用现有密码取得过文件列表（例如刚拖入时密码库里没有匹配项，
            # 被放入任务队列等待手动补充密码），没有具体文件名可做局部密码试探，
            # 直接对整个压缩包逐个尝试密码。
            self.logger.debug(f'文件[{zip.path}]文件列表未知，改用整包解压逐个尝试密码')
            if not self.single_threaded_unzip(zip, output_path):
                return None
            return output_path

        try:
            password = self.password_collision(zip, output_path)
        except NoFile2ProcessError:
            self.logger.debug('文件[{}]中含有特殊字符无法逐个解压，使用单进程完整解压'.format(zip.path))
            if not self.single_threaded_unzip(zip, output_path):
                return None
        else:
            if password is None:
                self.logger.error(f" 文件[' {zip.path} ']解压失败,无匹配的解压码")
                return None
            elif len(zip.file_list) == 1 and not zip.covered:
                # 单文件普通压缩包：password_collision 已解压该文件，无需再跑完整解压。
                self._emit_unzip_progress(1, 1)
                self.logger.info(f" 文件[' {zip.path} ']解压完成")
            else:
                self.logger.info(f"{size}MB/{len(zip.file_list)} Files "
                                 f"压缩率： {zip.compression_ratio_info.get('compression_ratio')} "
                                 f"加密： {zip.compression_ratio_info.get('encrypted')} ,"
                                 f"使用单线程解压 [' {zip.path} ']")
                if not self.single_threaded_unzip(zip, output_path):
                    return None
        return output_path

    def password_collision(self, zip: Zip, output_path):
        from volume.probe import try_expand_volumes

        if zip.container_requires_password():
            if not self._resolve_encrypted_password(zip):
                return None
            # 目录扫描只提供候选密码；继续探测真实文件后才登记为已验证密码。

        if zip.is_namelist_current():
            verified = zip.namelist_password()
            if self._namelist_password_needs_extract_confirmation(zip):
                password_candidates = self._unzip_password_candidates(zip)
                if verified in password_candidates:
                    password_candidates = [verified] + [
                        password for password in password_candidates
                        if password != verified
                    ]
            else:
                password_candidates = [verified]
        else:
            password_candidates = list(zip.pw_list)

        if not zip.compression_ratio_info.get('selective', True):
            raise NoFile2ProcessError("目录条目无法精确选择，改用整包解压")
        first_file = self._password_probe_member(zip)
        for password in password_candidates:
            args = [
                zip.path,
                output_path,
                password,
                first_file,
                zip.jap,
                zip.covered,
                zip.format_type,
                zip.current_recognition(),
            ]
            try:
                returncode, msg = self.driver.unzip(*args)
            except UnzipError as err:
                self.logger.debug('密码试探解压失败 [{}]: {}'.format(zip.path, err))
                current = list(zip.volumes) if zip.volumes else [zip.path]
                new_volumes = try_expand_volumes(current, str(err))
                if new_volumes and new_volumes != current:
                    zip.volumes = new_volumes
                    zip.path = new_volumes[0]
                    self.logger.info(
                        '  7-Zip 提示缺少分卷，已补全： [{}]'.format(
                            '],['.join(new_volumes),
                        )
                    )
                    return self.password_collision(zip, output_path)
                continue
            if returncode == 0:
                if self._needs_fragment_check(zip) and self._extract_is_wrong_password_garbage(output_path):
                    self.logger.debug(
                        '密码试探产出碎片垃圾，已跳过：{} [{}]'.format(
                            os.path.normpath(zip.path), password,
                        )
                    )
                    continue
                zip.pw_list = [password]
                if zip.container_requires_password():
                    zip.mark_extract_password_verified(password)
                return password
            current = list(zip.volumes) if zip.volumes else [zip.path]
            new_volumes = try_expand_volumes(current, msg or '')
            if new_volumes and new_volumes != current:
                zip.volumes = new_volumes
                zip.path = new_volumes[0]
                self.logger.info(
                    '  7-Zip 提示缺少分卷，已补全： [{}]'.format(
                        '],['.join(new_volumes),
                    )
                )
                return self.password_collision(zip, output_path)

    @staticmethod
    def _password_probe_member(zip: Zip) -> str:
        recognition = zip.current_recognition()
        if zip.covered and not (recognition and recognition.payload):
            return '2.zip'
        first_file = zip.file_list[0]
        if not zip.is_format('zip') or len(zip.volumes or []) > 1:
            return first_file
        selected = file_ops.zip_smallest_probe_member(zip.path, zip.file_list)
        if selected and selected != first_file:
            zip.file_list = [selected] + [
                name for name in zip.file_list if name != selected
            ]
            return selected
        return first_file

    @staticmethod
    def _namelist_password_needs_extract_confirmation(zip: Zip) -> bool:
        """ZIP 的目录通常无需密码即可读取，不能据此锁死密码候选。"""
        if zip.is_format('zip'):
            return True
        return any(
            re.search(r'\.zip\.\d{3}$', os.path.basename(path), re.IGNORECASE)
            for path in (zip.volumes or [zip.path])
            if path
        )

    @contextmanager
    def stage_nested_siblings(self, work_root, archives):
        max_workers = min(self.resource.max_workers, 4)
        if max_workers < 2 or 'nested_zip' not in self.resource.parallel_formats:
            yield
            return
        eligible = []
        targets = set()
        for archive in archives:
            recognition = archive.current_recognition()
            if not (
                recognition and recognition.skips_password_probes
                and recognition.is_direct_archive and not archive.jap
                and archive.is_namelist_current() and not archive.container_requires_password()
                and archive.compression_ratio_info.get('batch_entries')
            ):
                continue
            try:
                size = os.path.getsize(archive.path)
            except OSError:
                continue
            if size < 24 * 1024**2:
                continue
            roots = {
                os.path.normcase(os.path.normpath(os.path.join(
                    archive.father, name.replace('\\', '/').split('/')[0],
                )))
                for name, _, _ in archive.compression_ratio_info.get('batch_entries', ())
            }
            if targets & roots or any(os.path.lexists(path) for path in roots):
                continue
            targets.update(roots)
            eligible.append((archive, recognition, size))
        if (len(eligible) < 2
                or sum(size for _, _, size in eligible) < 384 * 1024**2):
            yield
            return

        try:
            directory = TemporaryDirectory(prefix='.pk_siblings_', dir=Path(work_root).absolute().parent)
        except OSError as err:
            self.logger.warning('无法创建同层内包暂存目录，将逐个处理 [%s]：%s', work_root, err)
            yield
            return

        with directory as temporary:
            prepared = {}
            groups = [[] for _ in range(min(max_workers, len(eligible)))]
            for index, item in enumerate(eligible):
                groups[index % len(groups)].append((index, *item))

            def stage_group(_, group):
                for index, archive, recognition, _size in group:
                    pause_checkpoint()
                    destination = Path(temporary) / str(index)
                    destination.mkdir()
                    code, message = self.driver.unzip(
                        archive.path, str(destination), recognition=recognition,
                        format_type=archive.format_type,
                    )
                    if code:
                        raise UnzipError(message)
                    prepared[archive.path] = (destination, recognition)

            try:
                self.logger.info('同层内包并行解压，%d 路，%d 个内包', len(groups), len(eligible))
                run_archive_batches(groups, stage_group, lambda _: None)
            except (EOFError, OSError, UnzipError) as err:
                self.logger.warning('同层内包并行解压失败，恢复逐个处理：%s', err)
                prepared.clear()
            self._staged_siblings.update(prepared)
            try:
                yield
            finally:
                for path in prepared:
                    self._staged_siblings.pop(path, None)

    def _encrypted_7z_opted_in(self, zip, recognition):
        return (
            self.resource is not None and 'encrypted_7z' in self.resource.parallel_formats
            and recognition and recognition.context is RecognitionContext.NESTED
            and recognition.is_direct_archive and not recognition.is_volume
            and len(zip.volumes or ()) <= 1 and zip.is_format('7z')
        )

    def _encrypted_7z_thread_budget(self, zip, recognition):
        if not (
            self._encrypted_7z_opted_in(zip, recognition)
            and zip.compression_ratio_info.get('encrypted')
            and zip.password_probe_info.get('header_password_required') is True
            and zip.is_namelist_current() and zip.namelist_password()
        ):
            return 0
        cpu_count = getattr(os, 'process_cpu_count', os.cpu_count)
        return min(32, cpu_count() or 1)

    def _plan_archive_batches(self, zip, size, threshold, ratio_threshold):
        recognition = zip.current_recognition()
        if zip.covered or zip.jap or recognition is None or recognition.payload:
            return ()
        is_zip = zip.is_format('zip')
        is_aes = recognition.backend is ExtractBackend.WZ_AES and not recognition.is_volume
        info = zip.compression_ratio_info
        if not (is_zip or zip.is_format('7z')):
            return ()
        budget = self._encrypted_7z_thread_budget(zip, recognition)
        if info.get('encrypted') and not (is_aes or budget >= 8):
            return ()
        if budget >= 8:
            kind = 'encrypted_7z'
        elif is_aes:
            kind = 'aes_zip'
        elif is_zip:
            kind = 'split_zip' if len(zip.volumes or ()) > 1 else 'zip'
        else:
            kind = '7z'
        if kind not in self.resource.parallel_formats:
            return ()
        entries = info.get('batch_entries') or ()
        if zip.selected_members is not None:
            entries = [entry for entry in entries if entry[0] in zip.selected_members]
        if len(entries) < 2 or size < 384 or self.resource.max_workers < 2:
            return ()
        if size / len(entries) <= 200 and (
            size / len(entries) < threshold or info.get('compression_ratio', 0) <= ratio_threshold
        ):
            return ()

        units = {}
        paths = set()
        for name, unpacked, block in entries:
            if unpacked is None or (not is_zip and not block):
                # Whole-archive extraction preserves explicit directory and link metadata.
                return ()
            parts = name.replace('\\', '/').split('/')
            if any(
                not part or part != part.strip() or part.endswith('.') or '"' in part
                or any(ord(char) < 32 or char in ':*?<>|' for char in part)
                or PureWindowsPath(part).is_reserved()
                for part in parts
            ):
                return ()
            relative = '/'.join(parts)
            key = relative.casefold()
            if key in paths:
                return ()
            paths.add(key)
            units.setdefault(key if is_zip else block, []).append((name, relative, unpacked))
        for path in paths:
            while '/' in path:
                path = path.rsplit('/', 1)[0]
                if path in paths:
                    return ()
        max_batches = min(4, budget // 4) if budget >= 8 else (4 if is_zip else 2)
        batch_count = min(len(units), self.resource.max_workers, max_batches)
        if batch_count < 2:
            return ()
        batches = [[] for _ in range(batch_count)]
        weights = [0] * batch_count
        weighted_units = [(sum(item[2] for item in unit), unit) for unit in units.values()]
        for weight, unit in sorted(weighted_units, key=lambda pair: pair[0], reverse=True):
            slot = min(range(batch_count), key=lambda index: (weights[index], len(batches[index])))
            batches[slot].extend(unit)
            weights[slot] += weight
        return batches

    @staticmethod
    def _staged_sizes(root, identities=None):
        """Validate a selective extraction before publishing any of its files."""
        file_safety.require_plain(root)
        actual = {}

        def fail(error):
            raise error

        for folder, dirs, files in os.walk(root, onerror=fail):
            pause_checkpoint()
            for name in dirs + files:
                item = Path(folder, name)
                attrs = item.lstat()
                if (stat.S_ISLNK(attrs.st_mode) or
                        getattr(attrs, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                    raise OSError('暂存产物包含链接')
                if stat.S_ISREG(attrs.st_mode):
                    key = item.relative_to(root).as_posix()
                    actual[key] = attrs.st_size
                    if identities is not None:
                        identities[key] = (attrs.st_dev, attrs.st_ino, attrs.st_size, attrs.st_mtime_ns)
        return actual

    def _extract_archive_batches(self, zip, output_path, batches):
        password = zip.namelist_password()
        recognition = zip.current_recognition()
        output = Path(output_path).absolute()
        budget = self._encrypted_7z_thread_budget(zip, recognition)
        threads = {'batch_threads': budget // len(batches)} if budget >= 8 else {}
        if threads:
            self.logger.info('分批解压 [%s]，%d 批，每批 %d 个原生线程',
                             zip.path, len(batches), threads['batch_threads'])
        else:
            self.logger.info('分批解压 [%s]，%d 批', zip.path, len(batches))
        self._emit_unzip_progress(0, len(batches))

        try:
            with TemporaryDirectory(prefix='.pk_batches_', dir=output.parent) as temporary:
                staging = Path(temporary)

                def extract_batch(index, batch):
                    target = staging / str(index)
                    names = tuple(name for name, _, _ in batch)
                    code, message = self.driver.unzip(
                        zip.path, str(target), password, None, zip.jap, False,
                        zip.format_type, recognition, members=names, **threads,
                    )
                    if code:
                        raise UnzipError(message)
                    expected = {relative: length for _, relative, length in batch}
                    actual = self._staged_sizes(target)
                    if actual != expected:
                        raise UnzipError('分批产物与档案目录不一致')

                run_archive_batches(
                    batches, extract_batch,
                    lambda completed: self._emit_unzip_progress(
                        min(completed, len(batches) - 1), len(batches),
                    ),
                )
                pause_checkpoint()
                if not zip.is_namelist_current():
                    raise UnzipError('解压期间源压缩包或分卷已变更')
                combined = staging / 'complete'
                combined.mkdir()
                for index, batch in enumerate(batches):
                    for _, relative, _ in batch:
                        pause_checkpoint()
                        destination = combined / relative
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        (staging / str(index) / relative).rename(destination)
                if os.path.lexists(output):
                    raise UnzipError('解压目标已存在')
                combined.rename(output)
        except (OSError, EOFError, UnzipError) as err:
            self.logger.warning('分批解压失败 [%s]：%s', zip.path, err)
            return False

        zip.pw_list = [password]
        if zip.container_requires_password():
            zip.mark_extract_password_verified(password)
        self._emit_unzip_progress(len(batches), len(batches))
        self.logger.info('[%s]解压完成', zip.path)
        return True

    def _run_single_unzip(self, zip: Zip, output_path, password: str):
        output = Path(output_path).absolute()
        recognition = zip.current_recognition()

        selected = zip.selected_members
        info = zip.compression_ratio_info
        if (selected and not info.get('require_full_manifest') and info.get('selective')
                and not zip.covered and not zip.jap
                and zip.is_namelist_current() and recognition and not recognition.payload
                and not recognition.is_volume and recognition.actual_format in ('zip', '7z', 'rar')
                and (not zip.container_requires_password() or info.get('encrypted_member') in selected)):
            expected = {name.replace('\\', '/'): size for name, size, _ in info.get('batch_entries', ())
                        if name in selected and size is not None}
        else:
            expected = {}

        def extract(destination, **backend):
            if info.get('encrypted'):
                self._stage('解压并校验中')
            try:
                return self.driver.unzip(
                    zip.path, str(destination), password, None, zip.jap, zip.covered,
                    zip.format_type, recognition, **backend,
                )
            except (UnzipError, NoFile2ProcessError) as err:
                return 1, str(err)

        if os.path.lexists(output):
            if zip.compression_ratio_info.get('verify_during_extract'):
                self._stage('正在整包校验')
                ok, message = self.driver.test_archive(
                    zip.path, password, zip.jap, zip.covered, zip.format_type, recognition,
                )
                if not ok:
                    return 1, message
            return extract(output)
        try:
            with TemporaryDirectory(prefix='.pk_attempt_', dir=output.parent) as temporary:
                attempt = Path(temporary) / 'output'
                attempt.mkdir()
                if expected and len(expected) == len(selected):
                    names = tuple(name for name in zip.file_list if name in selected)
                    code, message = extract(attempt, members=names)
                    if code and is_password_error_message(message):
                        return code, message
                    if not code:
                        actual = self._staged_sizes(attempt)
                        if actual == expected and zip.is_namelist_current() and not os.path.lexists(output):
                            attempt.rename(output)
                            return 0, message
                    self.logger.info('无法精确解压保留项，将在暂存目录过滤 [%s]', zip.path)
                    attempt = Path(temporary) / 'compatible-filter'
                    attempt.mkdir()
                member = None
                if (
                    self.resource is not None and self.resource.native_aes_single_entry
                    and recognition and recognition.backend is ExtractBackend.WZ_AES
                    and not recognition.is_volume and not zip.covered and not zip.jap
                    and len(zip.volumes or ()) <= 1 and password and len(zip.file_list) == 1
                    and zip.is_namelist_current() and zip.namelist_password() == password
                ):
                    member = zip_wz_aes.native_single_member(zip.path)
                if member is not None:
                    self.logger.info('原生 7-Zip 解密单条目 AES ZIP [%s]', zip.path)
                    code, message = extract(attempt, native_aes=True)
                    pause_checkpoint()
                    if not recognition.matches_current_file(zip.path):
                        return 1, '解压期间源压缩包已变更'
                    if not code:
                        name, size = member
                        entries = list(attempt.iterdir())
                        if len(entries) == 1 and entries[0].name == name:
                            attributes = entries[0].lstat()
                            if (stat.S_ISREG(attributes.st_mode) and attributes.st_size == size
                                    and not getattr(attributes, 'st_file_attributes', 0)
                                    & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                                if os.path.lexists(output):
                                    return 1, '解压目标已存在'
                                attempt.rename(output)
                                return code, message
                    elif not any(marker in message.casefold() for marker in (
                        'unsupported method', 'unsupported feature', 'no files to process',
                    )):
                        return code, message
                    self.logger.info('原生 AES ZIP 路径不兼容，改用兼容后端 [%s]', zip.path)
                    attempt = Path(temporary) / 'compatible'
                    attempt.mkdir()
                code, message = extract(attempt)
                pause_checkpoint()
                if code:
                    verified = zip.is_namelist_current() and zip.namelist_password() == password
                    if not (
                        self._can_accept_partial_inner_extract(zip, message, verified=verified)
                        and self._output_has_usable_partial_extract(str(attempt))
                    ):
                        return code, message
                elif recognition and not recognition.matches_current_file(zip.path):
                    return 1, '解压期间源压缩包已变更'
                elif info.get('require_full_manifest'):
                    self._stage('正在核对解压文件')
                    manifest = {name.replace('\\', '/'): size
                                for name, size, _ in info['batch_entries'] if size is not None}
                    if (not recognition or not zip.is_namelist_current()
                            or len(manifest) != len(zip.file_list)
                            or self._staged_sizes(attempt) != manifest):
                        return 1, '解压产物与原始目录不符，已保留源包'
                elif (
                    self._needs_fragment_check(zip)
                    and self._extract_is_wrong_password_garbage(str(attempt))
                ):
                    return 1, 'Wrong password: 解压产物只包含碎片'
                if os.path.lexists(output):
                    return 1, '解压目标已存在'
                attempt.rename(output)
                return code, message
        except OSError as err:
            return 1, str(err)

    @staticmethod
    def _unzip_password_candidates(zip: Zip) -> list[str]:
        recognition = zip.current_recognition()
        if recognition and recognition.skips_password_probes:
            return ['']
        candidates = Unzipper._ordered_password_candidates(zip)
        if '' not in candidates:
            candidates.insert(0, '')
        return candidates

    def single_threaded_unzip(self, zip: Zip, output_path, *, known_password=False):
        from volume.probe import try_expand_volumes

        if zip.container_requires_password():
            if known_password and zip.is_namelist_current() and zip.namelist_password():
                verified = zip.namelist_password()
                password_candidates = [verified] + [
                    pw for pw in self._ordered_password_candidates(zip) if pw != verified
                ]
            elif not self._resolve_encrypted_password(zip):
                self.logger.info(f" 文件[' {zip.path} ']密码匹配失败")
                return False
            else:
                password_candidates = self._ordered_password_candidates(zip)
                verified_pw = zip.verified_password()
                if not verified_pw:
                    verified_pw = zip.namelist_password()
                if verified_pw and verified_pw in password_candidates:
                    password_candidates = [verified_pw] + [
                        pw for pw in password_candidates if pw != verified_pw
                    ]

            if password_candidates and not zip.compression_ratio_info.get('verify_during_extract'):
                self.logger.info(
                    " 密码候选已匹配，开始完整解压校验 [' {} ']".format(zip.path),
                )

            for _expand_retry in range(3):
                retry_outer = False
                verified = (
                    zip.is_namelist_current()
                    and not self._namelist_password_needs_extract_confirmation(zip)
                )
                for password in password_candidates:
                    returncode, msg = self._run_single_unzip(zip, output_path, password)
                    if returncode == 0:
                        if self._needs_fragment_check(zip) and self._extract_is_wrong_password_garbage(output_path):
                            self.logger.info(
                                " 文件[' {} ']解压产出为碎片垃圾，密码未通过".format(zip.path),
                            )
                            continue
                        zip.pw_list = [password]
                        zip.mark_namelist_scanned(password)
                        zip.mark_extract_password_verified(password)
                        self._emit_unzip_progress(1, 1)
                        self.logger.info(f'[{zip.path}]解压完成')
                        return True
                    if is_password_error_message(msg or ''):
                        if self._can_accept_partial_inner_extract(zip, msg or '', verified=verified) and (
                            self._output_has_usable_partial_extract(output_path)
                        ):
                            # Salvage is never proof of a clean extraction.
                            zip.partial_error = msg or '解压未完成'
                            self.logger.warning('压缩包部分解出，保留源包：%s', zip.path)
                            return True
                        self.logger.debug(
                            '候选密码解压校验失败，继续尝试：{} [{}]'.format(
                                os.path.normpath(zip.path), password,
                            )
                        )
                        continue
                    current = list(zip.volumes) if zip.volumes else [zip.path]
                    new_volumes = try_expand_volumes(current, msg or '')
                    if new_volumes and new_volumes != current:
                        zip.volumes = new_volumes
                        zip.path = new_volumes[0]
                        zip.invalidate_namelist_scan()
                        if not self._resolve_encrypted_password(zip):
                            retry_outer = True
                            break
                        password_candidates = self._ordered_password_candidates(zip)
                        retry_outer = True
                        break
                    self.logger.error('档案解压失败：%s [%s]', msg, zip.path)
                    return False
                else:
                    self.logger.error(f" 文件[' {zip.path} ']密码匹配失败")
                    return False
                if retry_outer:
                    continue
                break
            self.logger.error(f" 文件[' {zip.path} ']密码匹配失败")
            return False

        if known_password and not self._resolve_password_with_namelist(zip):
            known_password = False

        confirmed_plain_rar = (
            known_password and len(zip.volumes or ()) > 1 and zip.is_format('rar')
            and not zip.container_requires_password()
        )
        if confirmed_plain_rar:
            password_candidates = ['']
        elif known_password:
            password_candidates = [zip.namelist_password()]
        else:
            password_candidates = self._unzip_password_candidates(zip)

        if known_password and zip.is_format('7z') and password_candidates == ['']:
            self.logger.info('7z 未加密，开始解压 [%s]', zip.path)

        for _expand_retry in range(3):
            expanded = False
            for password in password_candidates:
                returncode, msg = self._run_single_unzip(zip, output_path, password)
                if returncode == 0:
                    if self._needs_fragment_check(zip) and self._extract_is_wrong_password_garbage(output_path):
                        self.logger.warning(
                            '隐写载体解压结果仅包含编号/zst 碎片，已拒绝假成功：{}'.format(
                                os.path.normpath(zip.path),
                            )
                        )
                        return False
                    zip.pw_list = [password]
                    zip.mark_namelist_scanned(password)
                    self._emit_unzip_progress(1, 1)
                    self.logger.info(f'[{zip.path}]解压完成')
                    return True
                if not confirmed_plain_rar and is_password_error_message(msg or ''):
                    self.logger.debug(
                        '密码错误，已跳过：{} [{}]'.format(
                            os.path.normpath(zip.path), password,
                        )
                    )
                    if known_password:
                        zip.invalidate_namelist_scan()
                        known_password = False
                        password_candidates = self._unzip_password_candidates(zip)
                        expanded = True
                        break
                    continue
                current = list(zip.volumes) if zip.volumes else [zip.path]
                new_volumes = try_expand_volumes(current, msg or '')
                if new_volumes and new_volumes != current:
                    zip.volumes = new_volumes
                    zip.path = new_volumes[0]
                    zip.invalidate_namelist_scan()
                    self.logger.info(
                        '  7-Zip 提示缺少分卷，已补全： [{}]'.format(
                            '],['.join(new_volumes),
                        )
                    )
                    expanded = True
                    break
                if confirmed_plain_rar:
                    self.logger.warning(f'档案解压失败：{msg} [{zip.path}]')
                else:
                    self.logger.error('档案解压失败：%s [%s]', msg, zip.path)
                return False
            if expanded:
                continue
            break
        self.logger.error(f" 文件[' {zip.path} ']密码匹配失败")
        return False

    @staticmethod
    def _reached_unresolved_limit(unresolved_list, unresolved_limit) -> bool:
        return (unresolved_limit is not None
                and unresolved_list is not None
                and len(unresolved_list) >= unresolved_limit)

    @staticmethod
    def _volume_group_already_represented(path, volumes, already_add) -> bool:
        """分卷组已由首卷或其它分卷代表入队/已解压时，非首卷勿再入失败队列。"""
        if not volumes or len(volumes) < 2:
            return False
        if archive_registry.is_unzipped(volumes[0], volumes):
            return True
        if archive_registry.is_volume_part_unzipped(path):
            return True
        already_norm = {os.path.normcase(item) for item in already_add}
        if all(os.path.normcase(item) in already_norm for item in volumes):
            return True
        head_norm = os.path.normcase(volumes[0])
        path_norm = os.path.normcase(path)
        if path_norm != head_norm and archive_registry.is_discovered(volumes[0], volumes):
            return True
        return False

    @staticmethod
    def _note_unresolved_probe(path, zip_entity, unresolved_list, collect_unresolved,
                               unresolved_limit, already_add, logger, *, missing_volume=None):
        """记录一次「疑似压缩包但打不开」的探测；内层扫描仅计数，顶层扫描才入失败队列。"""
        if unresolved_list is None:
            return
        volumes = zip_entity.volumes if zip_entity.volumes else None
        if not volumes or volumes == [zip_entity.path]:
            volumes = file_ops.resolve_volume_archives(path)
        if Unzipper._volume_group_already_represented(path, volumes, already_add):
            logger.debug(
                '跳过分卷失败项（整组已由首卷代表）："{}"'.format(os.path.normpath(path)),
            )
            return
        if collect_unresolved:
            if missing_volume is not None:
                logger.warning('RAR 分卷缺少第 %s 卷，补齐后重试：[%s]', missing_volume, zip_entity.path)
            elif (
                isinstance(zip_entity, Zip)
                and zip_entity.requires_manual_password()
                and not (zip_entity.note or '').strip()
            ):
                logger.info(
                    '  已加入任务队列（特殊 7z，请双击填写密码）：{}'.format(path),
                )
            else:
                logger.info(
                    f'  已加入任务队列（状态：解压失败），可双击补充密码后重试：{path}'
                )
            unresolved_list.append(zip_entity)
            if zip_entity.volumes and len(zip_entity.volumes) > 1:
                archive_registry.note_discovered(zip_entity.path, zip_entity.volumes)
                for volume in zip_entity.volumes:
                    if volume not in already_add:
                        already_add.append(volume)
            else:
                if zip_entity.path not in already_add:
                    already_add.append(zip_entity.path)
            return
        if unresolved_limit is not None:
            unresolved_list.append(path)

    @staticmethod
    def _is_probable_nested_archive(
        zip_entity: Zip,
        recognition: ArchiveRecognition,
    ) -> bool:
        """内层扫描：区分真实压缩包与素材文件误判。"""
        if zip_entity.file_list:
            return True
        if zip_entity.is_encrypted() or zip_entity.compression_ratio_info.get('encrypted'):
            return True
        ext = (zip_entity.extension or '').lower()
        if recognition.is_candidate and ext in ('.zip', '.7z', '.rar'):
            return True
        if recognition.actual_format in (
            '7z', 'zip', 'rar', 'gzip', 'bzip2', 'xz', 'tar',
        ):
            return True
        return False

    def find_zip(self, path, passwords, delete_after_unzip, already_add: list, zip_list: list,
                 depth: int = 0, max_depth: int = 8, unresolved_list: list | None = None,
                 collect_unresolved: bool = False,
                 unresolved_limit: int | None = None, *, note: str | None = None,
                 latest_passwords: tuple[str, ...] = ()):
        pause_checkpoint()
        self.logger.debug('检查:' + path)
        on_volume_group = getattr(self, 'on_volume_group', None)
        from volume.rename import current_path_for_drag
        redirected = current_path_for_drag(path)
        if redirected:
            path = redirected
        already_norm = {os.path.normcase(p) for p in already_add}
        context = RecognitionContext.NESTED if depth > 0 else RecognitionContext.TOP_LEVEL
        if depth == 0:
            self._stage('识别文件与分卷')
        recognition = self.recognize_path(path, context) if os.path.isfile(path) else None
        if recognition and recognition.file_type and recognition.file_type.kind == 'package':
            return False
        volumes_probe = (
            file_ops.resolve_volume_archives(path) if os.path.isfile(path) else None
        )
        # resolve_volume_archives 可能会把经典 .zip/.z01/.z02 原地规范化为
        # .zip.001/.002/.003。解析完成后必须立即同步当前路径，否则本轮仍拿
        # 已不存在的 .z01 继续 probe，最终静默跳过整组分卷。
        if volumes_probe:
            redirected = current_path_for_drag(path)
            if redirected:
                path = redirected
            elif not os.path.exists(path):
                path = volumes_probe[0]
        # 路径是文件夹，递归扫描其中的压缩文件
        # 分卷只添加一次避免被反复添加解压
        # 路径不存在或无法识别，尝试相似路径
        if not os.path.exists(path):
            similar = file_ops.get_similar_path(path)
            if similar:
                self.logger.debug(' 尝试相似路径 [{}]'.format(similar))
                return self.find_zip(similar, passwords, delete_after_unzip, already_add, zip_list,
                                     depth, max_depth, unresolved_list, collect_unresolved,
                                     unresolved_limit, note=note, latest_passwords=latest_passwords)

        if path in already_add:
            if depth == 0 or archive_registry.is_unzipped(path, volumes_probe):
                return False
        elif os.path.normcase(path) in already_norm:
            if depth == 0 or archive_registry.is_unzipped(path, volumes_probe):
                return False

        if (archive_registry.is_unzipped(path, volumes_probe)
                or archive_registry.is_volume_part_unzipped(path)):
            self.logger.debug('跳过已解压压缩包："{}"'.format(os.path.normpath(path)))
            return False
        if archive_registry.is_discovered(path, volumes_probe) and depth == 0:
            self.logger.debug('跳过已入队压缩包："{}"'.format(os.path.normpath(path)))
            return False
        if archive_registry.is_discovered(path, volumes_probe) and depth > 0:
            self.logger.debug(
                '内层压缩包待解压，重新扫描："{}"'.format(os.path.normpath(path)),
            )

        if os.path.isdir(path):
            if depth > max_depth or inspect_path(path).kind == 'package':
                return False
            find = False
            try:
                entries = os.listdir(path)
            except OSError as err:
                self.logger.error(f'无法读取目录 [{path}]: {err}')
                return False
            for name in entries:
                if self._reached_unresolved_limit(unresolved_list, unresolved_limit):
                    # 已累计过多“疑似压缩包但打不开”的文件：内层大概率是解压出的正常素材
                    # 被误判成压缩包，继续逐个用 7-Zip 探测非常慢，直接停止扫描本目录剩余项。
                    self.logger.info(
                        ' 内层无法识别的文件已达 {} 个，停止继续探测以提升性能：{}'.format(
                            unresolved_limit, path,
                        )
                    )
                    break
                entry = os.path.join(path, name)
                if file_safety.is_link(entry):
                    continue
                if os.path.isdir(entry):
                    find = self.find_zip(entry, passwords, delete_after_unzip, already_add, zip_list,
                                         depth + 1, max_depth, unresolved_list, collect_unresolved,
                                         unresolved_limit, note=note, latest_passwords=latest_passwords) or find
                else:
                    find = self.find_zip(entry, passwords, delete_after_unzip, already_add, zip_list,
                                         depth, max_depth, unresolved_list, collect_unresolved,
                                         unresolved_limit, note=note, latest_passwords=latest_passwords) or find
            return find

        if self._reached_unresolved_limit(unresolved_list, unresolved_limit):
            # 已达无法识别上限，不再对后续文件做昂贵的 7-Zip 探测。
            return False

        # 改后缀分卷常在首卷带 PK 魔数、后续卷无魔数；须先于 probe 解析整组分卷。
        # 复用入口处已经解析并规范化的结果；再次用重命名后的中间卷解析，
        # 可能因重命名登记/目录遍历仍持有旧路径而暂时得不到同组文件。
        volumes = volumes_probe or file_ops.resolve_volume_archives(path)
        if not volumes:
            from volume.resolver import VolumeResolver
            volumes = VolumeResolver.peek_volumes(path)
        if volumes:
            from volume.resolver import is_complete_volume_group, missing_rar_part
            from volume.rename import restore_renames_in_directory
            vol_dir = os.path.dirname(os.path.abspath(path))
            missing = missing_rar_part(volumes)
            if missing is None and not is_complete_volume_group(volumes):
                restore_renames_in_directory(vol_dir)
                self.logger.debug(
                    '分卷组缺少首卷，暂不加入队列："{}" -> [{}]'.format(
                        os.path.normpath(path),
                        '],['.join(volumes),
                    ),
                )
                return False
            if all(os.path.normcase(v) in already_norm for v in volumes):
                return False
            recognition = recognize_archive(
                volumes[0],
                context=context,
                volumes=volumes,
            )
            if on_volume_group and missing is None:
                on_volume_group(volumes, recognition.actual_format)
            zip_entity = Zip(
                volumes[0],
                passwords,
                delete_after_unzip,
                recognition=recognition,
            )
            if note:
                zip_entity.set_note(note)
            zip_entity.prioritize_passwords(latest_passwords)
            zip_entity.path = volumes[0]
            zip_entity.volumes = volumes
            if missing is not None:
                if collect_unresolved:
                    self._note_unresolved_probe(
                        path, zip_entity, unresolved_list, collect_unresolved,
                        unresolved_limit, already_add, self.logger, missing_volume=missing,
                    )
                else:
                    self.logger.warning('RAR 分卷缺少第 %s 卷，补齐后重试：[%s]', missing, zip_entity.path)
                return False
            log = ' 发现分卷压缩文件： [{}]'.format('],['.join(volumes))
            probe_limit = NESTED_PASSWORD_PROBE_LIMIT if depth > 0 else None
            if self.load_namelist(zip_entity, password_probe_limit=probe_limit):
                zip_list.append(zip_entity)
                archive_registry.note_discovered(zip_entity.path, volumes)
                already_add.extend(volumes)
                self.logger.info(log)
                return True
            if depth > 0 and not collect_unresolved:
                zip_entity.invalidate_namelist_scan()
                zip_list.append(zip_entity)
                archive_registry.note_discovered(zip_entity.path, volumes)
                already_add.extend(volumes)
                self.logger.info(
                    '  发现内层分卷压缩文件（解压时再试完整密码库）： [{}]'.format(
                        '],['.join(volumes),
                    ),
                )
                return True
            if not collect_unresolved or unresolved_list is None:
                restore_renames_in_directory(vol_dir)
            self.logger.info(' 文件 [{}] 无法识别,请检查文件是否可解压及密码是否匹配'.format(path))
            self._note_unresolved_probe(
                path, zip_entity, unresolved_list, collect_unresolved,
                unresolved_limit, already_add, self.logger,
            )
            return False

        if recognition is None or not recognition.matches_current_file(path):
            recognition = self.recognize_path(path, context)
        if not recognition.is_candidate:
            if depth and recognition.file_type and recognition.file_type.kind in ('suspected', 'damaged'):
                self.logger.warning('内层疑似压缩包待检查，目录未能验证：%s', path)
            self.logger.debug('跳过非压缩文件："{}"'.format(os.path.normpath(path)))
            return False

        covered = recognition.covered
        if not recognition.payload and file_ops.is_standard_archive_file(path):
            covered = False
        zip_entity = Zip(
            path,
            passwords,
            delete_after_unzip,
            covered=covered,
            format_type=recognition.format_type,
            recognition=recognition,
        )
        if note:
            zip_entity.set_note(note)
        zip_entity.prioritize_passwords(latest_passwords)
        # 路径是压缩文件，分卷只把头卷加入队列
        log = None
        if file_ops.is_volume_zip(path, readonly=True):
            volumes = file_ops.volume_zip_list(path)
            if not volumes:
                self.logger.debug(
                    '分卷命名但未找到同组文件，跳过："{}"'.format(os.path.normpath(path)),
                )
                return False
            from volume.resolver import is_complete_volume_group
            if not is_complete_volume_group(volumes):
                self.logger.debug(
                    '分卷组缺少首卷，暂不加入队列："{}"'.format(os.path.normpath(path)),
                )
                return False
            if on_volume_group:
                on_volume_group(volumes, recognition.actual_format)
            zip_entity.path = volumes[0]
            zip_entity.volumes = volumes
            zip_entity.apply_open_result(
                None,
                False,
            )  # 分卷由 7-Zip 按首卷自动识别，避免 -t7z 误判
            log = ' 发现分卷压缩文件： [{}]'.format('],['.join(volumes))

        probe_limit = NESTED_PASSWORD_PROBE_LIMIT if depth > 0 else None
        if self.load_namelist(zip_entity, password_probe_limit=probe_limit):
            if recognition.covered and file_ops.is_disguised_archive_extension(
                zip_entity.extension or '',
            ):
                zip_entity.apply_open_result(
                    zip_entity.format_type,
                    True,
                    encrypted=zip_entity.is_encrypted(),
                )
            if not log:
                log = ' 发现压缩文件： [{}]'.format(path)

            zip_list.append(zip_entity)
            if zip_entity.volumes and len(zip_entity.volumes) > 1:
                archive_registry.note_discovered(zip_entity.path, zip_entity.volumes)
                already_add.extend(zip_entity.volumes)
            elif zip_entity.path not in already_add:
                archive_registry.note_discovered(zip_entity.path)
                already_add.append(zip_entity.path)
            self.logger.info(log)
            return True

        if depth > 0 and not collect_unresolved:
            if self._is_probable_nested_archive(zip_entity, recognition) or (
                archive_registry.is_discovered(path, volumes_probe)
                and not archive_registry.is_unzipped(path, volumes_probe)
            ):
                zip_entity.invalidate_namelist_scan()
                zip_list.append(zip_entity)
                if zip_entity.volumes and len(zip_entity.volumes) > 1:
                    archive_registry.note_discovered(zip_entity.path, zip_entity.volumes)
                    already_add.extend(zip_entity.volumes)
                elif zip_entity.path not in already_add:
                    archive_registry.note_discovered(zip_entity.path)
                    already_add.append(zip_entity.path)
                self.logger.info(
                    '  发现内层压缩文件（解压时再试完整密码库）： [{}]'.format(path),
                )
                return True
            self._note_unresolved_probe(
                path, zip_entity, unresolved_list, collect_unresolved,
                unresolved_limit, already_add, self.logger,
            )
            self.logger.debug(
                '内层文件无法作为压缩包打开，已跳过：{}'.format(os.path.normpath(path)),
            )
            return False

        if (
            zip_entity.requires_manual_password()
            and not (zip_entity.note or '').strip()
        ):
            self.logger.info(
                ' 特殊 7z 已识别，等待手动密码： [{}]'.format(path),
            )
        else:
            self.logger.info(' 文件 [{}] 无法识别,请检查文件是否可解压及密码是否匹配'.format(path))
            if file_ops.is_disguised_archive_extension(os.path.splitext(path)[1]):
                self.logger.info(
                    '  提示：该文件使用改后缀/隐写压缩（{}），已尝试多种 7-Zip 打开方式仍失败'.format(
                        os.path.splitext(path)[1] or '(无后缀)',
                    )
                )
        self._note_unresolved_probe(
            path, zip_entity, unresolved_list, collect_unresolved,
            unresolved_limit, already_add, self.logger,
        )
        if not collect_unresolved:
            self.logger.debug(
                '内层文件无法作为压缩包打开，已跳过：{}'.format(os.path.normpath(path)),
            )
        return False
