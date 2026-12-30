"""Headless host for the existing ChitoseExtract workflow."""

from concurrent.futures import ThreadPoolExecutor
import json
import logging
import multiprocessing
import os
from pathlib import Path
import queue
import re
import stat
import sys
import threading
import time
from weakref import WeakKeyDictionary

from workflow_status import row_status
from workflow_pause import WorkflowPause, pause_checkpoint


output_lock = threading.Lock()


def emit(kind, **data):
    with output_lock:
        print(json.dumps({"kind": kind, **data}, ensure_ascii=True, allow_nan=False), flush=True)


class FileInspections:
    def __init__(self):
        self.pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='file-type')
        self.active = {}
        self.lock = threading.Lock()

    def submit(self, items, deep):
        for item in items:
            stop = threading.Event()
            with self.lock:
                self.active[item['token']] = stop
            self.pool.submit(self.inspect, item, deep, stop)

    def inspect(self, item, deep, stop):
        from file_type_detection import FileType, inspect_path, volume_candidate

        try:
            result = inspect_path(item['path'], deep=deep, cancelled=stop.is_set, volumes=True)
        except Exception:
            result = FileType('error')
        with self.lock:
            self.active.pop(item['token'], None)
            if stop.is_set():
                result = FileType('cancelled')
            detail = '' if result.kind == 'volume' else result.detail
            if result.payload and result.payload.start:
                detail = f"内嵌数据位置 {result.payload.start:,}–{result.payload.end:,} 字节"
            elif result.limited and not detail:
                detail = '已完成快速检测，可深度检测'
            emit('file_type', id=item['id'], token=item['token'], label=result.label(item['path']),
                 detail=detail, cancelled=result.kind == 'cancelled',
                 volume_watch=result.kind != 'package' and volume_candidate(item['path']))

    def cancel(self, token=None):
        with self.lock:
            if token is None:
                for stop in self.active.values():
                    stop.set()
            elif token in self.active:
                self.active[token].set()

    def close(self):
        self.cancel()
        self.pool.shutdown(wait=True, cancel_futures=True)


class EventLog(logging.Handler):
    def emit(self, record):
        message = record.getMessage()
        message = re.sub(r"(?i)([a-z0-9+.-]+://)[^\s/@]+:[^\s/@]+@", r"\1<隐藏>@", message)
        if "密码" in message:
            message = re.sub(r"(?<=密码：).*", "已省略", message)
            if "候选密码" in message or "密码组合" in message:
                return
        emit("log", text=message, error=record.levelno >= logging.ERROR
             and not getattr(record, "status_summary", False))


class Workflow:
    def __init__(self):
        self.entries = {}
        self.completed = {}
        self.timeline_ids = WeakKeyDictionary()
        self.auto = None
        self.step = ""
        self.stage_lock = threading.Lock()
        self.stage_text = ""
        self.stage_started = 0.0
        self.stage_seconds = 0
        self.root = (Path(os.environ.get("CHITOSE_GPUI_PROFILE") or
                          Path(os.environ["LOCALAPPDATA"]) / "ChitoseExtract-GPUI" / "Profile")
                     .resolve())
        self.root.mkdir(parents=True, exist_ok=True)
        os.chdir(self.root)
        from archive_recognition import ArchiveRecognitionCache
        self.recognitions = ArchiveRecognitionCache()
        import config
        import task_runner
        from scraper.db import db
        from workflow_orchestrator import WorkflowOrchestrator

        self.runner = task_runner
        self.config = config
        self.orchestrator = WorkflowOrchestrator(task_runner, self.build_pipeline)
        cache_dir = self.root / "dlrenamer"
        cache_dir.mkdir(exist_ok=True)
        db.init(str(cache_dir / "cache.db"))
        # Runtime state lives in the profile. Bundled tools stay read-only.
        paths = {key: self.root / label for key, label in (
            ("output", "音声库"), ("resource", "资源库"), ("recycle", "回收站"),
        )}
        try:
            with open("config.yaml", "x", encoding="utf-8") as handle:
                for path in paths.values():
                    path.mkdir(exist_ok=True)
                handle.write("path:\n" + "".join(
                    f"  {key}: {json.dumps(path.as_posix(), ensure_ascii=False)}\n"
                    for key, path in paths.items()
                ) + "del_after_unzip: false\ndel_after_reunzip: false\nlogical_deletion: true\n")
        except FileExistsError:
            pass
        self.logger = logging.getLogger("chitose_gpui")
        self.logger.setLevel(logging.INFO)
        self.logger.addHandler(EventLog())
        renamer_events = EventLog()
        renamer_events.setLevel(logging.WARNING)
        logging.getLogger("Renamer").addHandler(renamer_events)
        self.runner.bind_runtime_services(logger_service=self.logger, progress_service=self)
        import library_groups
        library_groups.PROFILE = self.root
        self.migrated_library = None
        self.migration_error = None
        self.category_rows = set()

    def build_pipeline(self, start, *, auto_next, workflow_steps):
        return self.config.build_run_pipeline(
            start, auto_next=auto_next if self.auto is None else self.auto,
            workflow_steps=workflow_steps,
        )

    def inspect(self):
        conf = self.config.Config()
        if self.migrated_library != conf.output_path:
            import library_groups
            self.migrated_library = None
            self.migration_error = None
            try:
                if Path(conf.output_path).is_dir():
                    library_groups.migrate(conf.output_path, self.logger)
                    self.migrated_library = conf.output_path
            except Exception as exc:
                self.migration_error = str(exc)
                self.logger.error("分类索引迁移未完成，请检查数据库：%s", exc)
        emit("profile", path=str(self.root), output=conf.output_path,
             resource=conf.resource_path, recycle=conf.recycle_path, auto=conf.auto_next,
             archive_group=conf.archive_group, archive_multi_cv=conf.archive_multi_cv,
             lyrics_target=conf.lyrics_target, subtitle_format_enabled=conf.subtitle_format_enabled,
             subtitle_script=conf.subtitle_script if conf.subtitle_script_enabled else "off",
             embed_lyrics=conf.audio_tag_config["embed_lyrics"])

    def set_auto(self, auto):
        ok, error = self.config.save_settings({"auto_next": auto})
        if not ok:
            raise ValueError(error)
        self.inspect()

    def open_password_file(self):
        Path("password.txt").touch(exist_ok=True)
        os.startfile("password.txt")

    def add2lis(self, timelines, link_results=None):
        groups = {}
        for timeline in timelines:
            key = self.timeline_ids.get(timeline)
            if key is None and hasattr(timeline, 'parent_timeline'):
                key = self.timeline_ids.get(timeline.parent_timeline)
                if key is not None:
                    self.timeline_ids[timeline] = key
            if key is None:
                source = Path(timeline.records[0].input_file.path)
                matches = [(len(path.parts), key) for key, (path, _) in self.entries.items()
                           if source == path or source.is_relative_to(path)]
                if not matches:
                    continue
                key = max(matches)[1]
                self.timeline_ids[timeline] = key
            groups.setdefault(key, []).append(timeline)
        pending = self.runner.pending_library_links()
        for key, group in groups.items():
            state, detail, failed = row_status(self.runner, group)
            if key in self.category_rows:
                state += f"（{len(group)} 部）"
            if pending and not failed and any(t.get_current_path() and Path(t.get_current_path()) in pending
                                              for t in group):
                state = "待建立 CV 联接"
            if link_results:
                errors, renamed = [], []
                for work, (issues, alternatives) in link_results.items():
                    if any(t.get_current_path() and Path(t.get_current_path()).is_relative_to(work)
                           for t in group):
                        errors.extend(issues)
                        renamed.extend(alternatives)
                if renamed:
                    state += "（联接已改名）"
                    detail += " | 同名入口已保留，联接：" + "、".join(renamed)
                if errors:
                    state += "（CV 联接失败）"
                    detail = "；".join(errors) + " | 实体已保留，解决冲突后重新添加归档 | " + detail
                    failed = True
            emit("row", id=key, state=state, detail=detail, failed=failed)

    def report_file_recognition(self, timeline, source, findings):
        from archive_recognition import ExtractBackend
        from file_type_detection import inspect_path

        key = self.timeline_ids.get(timeline)
        if key is None:
            return
        volume_watch = False
        if Path(source).is_dir() and inspect_path(source).kind == "directory":
            counts = {"archive": 0, "embedded": 0, "volume": 0, "suspected": 0, "other": 0, "error": 0}
            for _, archive, detected in findings:
                kind = detected.kind if detected else "unknown"
                if kind in ("archive", "embedded", "volume", "error"):
                    counts[kind] += 1
                elif archive and archive.is_candidate:
                    counts["suspected"] += 1
                else:
                    counts["other"] += 1
            label = "文件夹"
            detail = " · ".join(f"{name} {counts[kind]}" for kind, name in (
                ("archive", "压缩包"), ("embedded", "内嵌"), ("volume", "分卷文件"),
                ("suspected", "待探测"), ("other", "其他文件"), ("error", "读取失败"),
            ) if counts[kind]) or "空目录"
            state = "识别部分失败" if counts["error"] else "已识别"
        else:
            finding = next(findings, None)
            if finding is None:
                return
            path, archive, detected = finding
            if detected is None:
                return
            label = detected.label(path)
            state = "已识别"
            if detected.kind == "error":
                detail = detected.detail or f"无法读取文件：{path}"
                state = "识别失败"
            elif detected.kind == "volume":
                volume_watch = "未确认" in detected.detail or "缺少" in detected.detail
                detail = "等待分卷补齐" if volume_watch else "按分卷组从首卷解压"
            elif detected.kind == "embedded":
                detail = "按识别到的载荷解压"
                if archive and archive.skips_password_probes:
                    detail += "，无需试密"
            elif archive and archive.skips_password_probes:
                detail = "无需试密，直接解压"
            elif archive and archive.backend is ExtractBackend.WZ_AES:
                detail = "AES 快速验密后解压"
            elif archive and archive.is_candidate:
                detail = "读取目录，仅在加密时验证密码"
            elif detected.kind in ("file", "package"):
                detail = "保留原文件，跳过解压"
            else:
                detail = detected.detail or "类型待确认"
            if detected.payload and detected.payload.start:
                detail += f" · 载荷偏移 {detected.payload.start:,} 字节"
        emit("recognition", id=key, label=label, detail=detail, state=state, volume_watch=volume_watch,
             failed=state != "已识别")

    def confirm_volume_group(self, members, format_hint):
        from file_type_detection import volume_group_type
        from volume.rename import current_path_for_drag

        accepted = {os.path.normcase(os.path.abspath(member)) for member in members}
        file_type = volume_group_type(members, format_hint)
        for key, (path, _) in self.entries.items():
            current = current_path_for_drag(str(path)) or path
            if os.path.normcase(os.path.abspath(current)) in accepted:
                emit('volume_group', id=key, label=file_type.label(path))

    def setup_disk_speed_panel(self, drives):
        emit("disk", drives={key: None for key in drives})

    def update_disk_speed_stats(self, stats):
        emit("disk", drives=stats)

    def clear_disk_speed_panel(self):
        emit("disk", drives={})

    def report_stage(self, text=None):
        with self.stage_lock:
            now = time.monotonic()
            if text is not None and text != self.stage_text:
                self.stage_text = text
                self.stage_started = now
                self.stage_seconds = 0
                if text:
                    emit("run_progress", text=text)
            elif self.stage_text:
                seconds = int(now - self.stage_started)
                if seconds > self.stage_seconds:
                    self.stage_seconds = seconds
                    emit("run_progress", text=f"{self.stage_text} · {seconds}秒")

    def start_step(self, step, index, pipeline):
        pause_checkpoint()
        self.report_stage("")
        self.step = step
        emit("phase", step=step)
        if step in ("unzip", "recognize"):
            self.report_stage("正在识别文件类型")

    def complete_step(self, step, next_step):
        self.report_stage("")
        if step != "recognize":
            # The orchestrator prunes completed timelines immediately after this callback.
            results = self.runner.flush_library_links() if next_step is None else None
            self.add2lis(self.runner.timelines, results)
        if next_step is None and step != 'recognize':
            self._remember_outputs(step)

    def _remember_outputs(self, step):
        """Keep lightweight continuations when the runner prunes finished rows."""
        from timeline import Archive, Timeline, extend
        groups = {}
        for task in self.runner.timelines:
            key = self.timeline_ids.get(task)
            if key is None or self.runner._timeline_step_failed(task):
                continue
            path = task.get_current_path()
            if not path:
                continue
            outputs = groups.setdefault(key, {})
            if path in outputs:
                continue
            try:
                info = os.lstat(path)
            except OSError:
                continue
            record = task.get_current_record()
            current = Archive(path)
            extend(current, record.output_file or record.input_file)
            continuation = Timeline(current, record.ops, current)
            for flag in ('cleanup_pending', 'move_cleanup_pending', 'retained_audio', 'skipped_flac',
                         'converted_sidecars'):
                if hasattr(task, flag):
                    setattr(continuation, flag, getattr(task, flag))
            outputs[path] = (info, continuation)
        for key, outputs in groups.items():
            if outputs:
                self.completed[key] = step, outputs
            else:
                # A filter can intentionally remove a selected loose file.
                self.completed.pop(key, None)

    def _continue_row(self, key, step):
        if key not in self.completed:
            return
        previous, outputs = self.completed[key]
        order = self.config.WORKFLOW_STEP_IDS
        # The GUI resubmits every row when adding inputs. Never replay earlier
        # stages, especially unzip, on a previous row's original source.
        if order.index(step) <= order.index(previous) and step not in ('convert_lyrics', 'tag_audio'):
            return
        ready = []
        for path, (before, task) in outputs.items():
            try:
                if os.path.samestat(before, os.lstat(path)):
                    ready.append(task)
            except OSError:
                pass
        if not ready or len(ready) != len(outputs):
            emit("row", id=key, state="上一步产物已移动或更换，请重新添加", detail=" | ".join(outputs), failed=True)
            return
        for task in ready:
            self.timeline_ids[task] = key
            self.runner.timelines.append(task)
        del self.completed[key]

    def run(self, request, pause):
        from unzip_process_pool import ProcessResourceManager
        from unzipper import Unzipper
        from seven_z_driver import clear_staged_payload
        from volume.rename import current_path_for_drag

        step = request["step"]
        if step not in self.config.WORKFLOW_STEP_IDS:
            raise ValueError(f"未知步骤 {step}")
        self.report_stage("")
        if step in ("unzip", "recognize"):
            self.report_stage("正在准备任务")
        conf = self.config.Config()
        if conf.auto_next != request["auto"]:
            ok, error = self.config.save_settings({"auto_next": request["auto"]})
            if not ok:
                raise ValueError(error)
        self.auto = request["auto"]
        self.inspect()
        if self.migration_error:
            raise OSError(f'分类索引未就绪，已停止处理：{self.migration_error}')
        self.runner.reload()
        active_ids = {self.timeline_ids.get(timeline) for timeline in self.runner.timelines}
        for item in request["items"]:
            pause_checkpoint()
            path, note = Path(item["path"]), item["note"]
            key = item["id"]
            previous_note = self.entries.get(key, (None, ""))[1]
            if key not in self.entries:
                current = current_path_for_drag(str(path)) if path.is_absolute() else None
                if not current:
                    emit("row", id=key, state="失败", detail=f"找不到输入：{path}", failed=True)
                    continue
                self.entries[key] = (path, note)
                try:
                    import library_groups
                    works = library_groups.selected_works(conf.output_path, path)
                    if works is None:
                        added = self.runner.create_timeline([str(path)])
                    else:
                        self.category_rows.add(key)
                        added = self.runner.create_timeline(works)
                    if not added:
                        reason = "未找到可识别的实体作品，已排除联接" if works == [] else "作品已在任务队列中"
                        emit("row", id=key, state="已跳过", detail=reason, failed=False)
                        continue
                except OSError as exc:
                    self.entries.pop(key, None)
                    emit("row", id=key, state="已跳过", detail=str(exc), failed=True)
                    continue
            else:
                if key not in active_ids:
                    self._continue_row(key, step)
                if previous_note == note and key in active_ids:
                    continue
            self.entries[key] = (path, note)
            # Never apply a container's RJ override to all its children.
            if (note or previous_note) and key not in self.category_rows:
                for timeline in self.runner.timelines:
                    src = Path(timeline.records[0].input_file.path)
                    owner = self.timeline_ids.get(timeline)
                    if owner != key and (owner is not None or not (src == path or src.is_relative_to(path))):
                        continue
                    current = timeline.get_current_record()
                    pending = self.runner._timeline_pending_zip(timeline)
                    for archive in {pending, current.output_file, current.input_file,
                                    timeline.records[0].input_file}:
                        if archive is not None and (note or archive.note == previous_note):
                            archive.set_note(note)
                    if note:
                        self.runner.requeue_unzip_failure(timeline)
        if not self.entries:
            return
        pipeline = self.build_pipeline(step, auto_next=self.auto, workflow_steps=conf.workflow_steps)
        resource = None if pipeline == ["recognize"] else ProcessResourceManager(
            conf.max_thread, conf.parallel_unzip_formats,
            native_aes_single_entry=conf.native_aes_single_entry,
        )
        finished = threading.Event()

        def relay():
            while not finished.is_set():
                pause.observe_native_pause()
                self.report_stage()
                try:
                    event = resource.log_queue.get(timeout=0.15)
                except queue.Empty:
                    continue
                except (EOFError, OSError):
                    return
                if event:
                    emit("log", text=event[1])

        thread = threading.Thread(target=relay, daemon=True)
        start = time.monotonic()
        try:
            unzipper = Unzipper(self.logger, resource,
                                on_stage=self.report_stage,
                                on_volume_group=self.confirm_volume_group,
                                recognitions=self.recognitions)
            if "unzip" in pipeline and os.path.isfile(unzipper.driver.pause_exe):
                unzipper.driver.native_pause_name = pause.enable_native_pause()
            self.runner.bind_runtime_services(unzip_service=unzipper)
            if resource is not None:
                thread.start()
            with self.runner.defer_library_links():
                self.orchestrator.run(step, on_step_start=self.start_step,
                                      on_step_complete=self.complete_step)
        finally:
            finished.set()
            if thread.is_alive():
                resource.log_queue.put(None)
                thread.join()
            self.runner.bind_runtime_services(unzip_service=None)
            clear_staged_payload()
            self.clear_disk_speed_panel()
            emit("elapsed", seconds=time.monotonic() - start)

    def clear(self):
        self.runner.clear()
        self.entries.clear()
        self.category_rows.clear()
        self.completed.clear()
        self.timeline_ids.clear()
        self.recognitions.clear()


def windows_pipe_reader(fd):
    from ctypes import WinDLL, WinError, byref, get_last_error
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPDWORD, LPVOID
    from msvcrt import get_osfhandle

    peek = WinDLL("kernel32", use_last_error=True).PeekNamedPipe
    peek.argtypes = (HANDLE, LPVOID, DWORD, LPDWORD, LPDWORD, LPDWORD)
    peek.restype = BOOL
    handle = get_osfhandle(fd)
    available = DWORD()

    def read():
        if not peek(handle, None, 0, None, byref(available), None):
            error = get_last_error()
            if error in (109, 232, 233):  # The writer has closed its pipe.
                return b""
            raise WinError(error)
        if not available.value:
            raise BlockingIOError
        return os.read(fd, min(available.value, 65536))

    return read


def command_lines():
    fd = sys.stdin.fileno()
    if not stat.S_ISFIFO(os.fstat(fd).st_mode):
        yield from sys.stdin
        return

    # A pending blocking read on Windows can stall multiprocessing worker startup.
    if os.name == "nt":
        read = windows_pipe_reader(fd)
    else:
        os.set_blocking(fd, False)

        def read():
            return os.read(fd, 65536)

    buffer = bytearray()
    while True:
        try:
            block = read()
        except BlockingIOError:
            time.sleep(0.02)
            continue
        if not block:
            if buffer:
                yield bytes(buffer)
            return
        lines = block.split(b'\n')
        buffer.extend(lines[0])
        if len(lines) > 1:
            yield bytes(buffer)
            yield from lines[1:-1]
            buffer = bytearray(lines[-1])


def read_commands(pending):
    controls = []
    try:
        for line in command_lines():
            try:
                request = json.loads(line)
                command = request.get("command")
            except (ValueError, AttributeError) as error:
                pending.put((None, None, str(error)))
                continue
            if command in ("pause", "resume"):
                if controls:
                    controls[-1].set_paused(command == "pause")
                emit("done", command=command, error=None, request_id=request.get("request_id"))
            else:
                control = None
                if command == "run":
                    controls = [control for control in controls if not control.finished]
                    control = WorkflowPause(lambda state: emit("pause_state", state=state))
                    controls.append(control)
                pending.put((request, control, None))
    except OSError as error:
        emit("error", text=f"读取后台命令失败：{error}")
    finally:
        # Closing the frontend drains the live workflow before the engine exits.
        for control in controls:
            control.set_paused(False)
        pending.put(None)


def main():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")
    service = Workflow()
    import desktop_settings
    inspections = FileInspections()
    emit("profile_root", path=str(service.root), protocol=1)
    pending = queue.Queue()
    reader = threading.Thread(target=read_commands, args=(pending,), daemon=True)
    reader.start()
    try:
        for request, control, read_error in iter(pending.get, None):
            if read_error is not None:
                emit("done", command=None, error=read_error)
                continue
            command = request.get("command")
            failure = None
            try:
                if command == "run":
                    with control.bind():
                        pause_checkpoint()
                        service.run(request, control)
                elif command == "inspect":
                    service.inspect()
                elif command == "inspect_files":
                    inspections.submit(request["items"], request["deep"])
                elif command == "cancel_file_inspection":
                    inspections.cancel(request["token"])
                elif command == "clear":
                    inspections.cancel()
                    service.clear()
                elif command == "set_auto":
                    service.set_auto(request["auto"])
                elif command == "set_archive_option":
                    key = request["key"]
                    if key not in ("archive_group", "archive_multi_cv"):
                        raise ValueError("归档选项无效")
                    desktop_settings.save({key: request["value"]}, None)
                    service.inspect()
                elif command == "set_lyrics_target":
                    target = request["target"]
                    if target not in ("lrc", "srt", "vtt"):
                        raise ValueError("歌词目标格式无效")
                    ok, error = service.config.save_settings({"lyrics_target": target})
                    if not ok:
                        raise ValueError(error)
                    service.inspect()
                elif command == "set_embed_lyrics":
                    enabled = request["enabled"]
                    if type(enabled) is not bool:
                        raise ValueError("内嵌歌词选项无效")
                    ok, error = service.config.save_settings({"tag_embed_lyrics": enabled})
                    if not ok:
                        raise ValueError(error)
                    service.inspect()
                elif command == "load_settings":
                    emit("settings", data=desktop_settings.load())
                elif command == "save_settings":
                    desktop_settings.save(request["values"], request["template"], request.get("filter_extensions"))
                    service.inspect()
                elif command == "import_legacy":
                    backup = desktop_settings.import_legacy(request["path"], service.root)
                    service.runner.reload_passwords()
                    service.inspect()
                    emit("log", text=f"已导入旧版配置。导入前的备份位于 {backup}")
                elif command == "preview":
                    try:
                        text = desktop_settings.preview(request["template"])
                    except ValueError as error:
                        text = str(error)
                    emit("preview", revision=request["revision"], text=text)
                elif command == "load_passwords":
                    try:
                        desktop_settings.password.check_library()
                    except desktop_settings.password.PasswordEncodingError as error:
                        emit("log", text=str(error))
                    emit("passwords", rows=desktop_settings.load_passwords())
                elif command == "save_passwords":
                    service.runner.reload_passwords(desktop_settings.save_passwords(request["rows"]))
                elif command == "open_password_file":
                    service.open_password_file()
                else:
                    raise ValueError(f"未知操作 {command}")
            except Exception as error:
                failure = str(error)
            emit("done", command=command, error=failure, request_id=request.get("request_id"))
    finally:
        inspections.close()
        service.clear()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    try:
        main()
    except Exception as error:
        emit("error", text=str(error))
        raise
