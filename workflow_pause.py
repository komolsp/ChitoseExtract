"""Cooperative pause for a live GPUI workflow."""

from contextlib import contextmanager
from contextvars import ContextVar
import os
import struct
from uuid import uuid4
from threading import Condition


_active_pause = ContextVar("workflow_pause", default=None)
_batch_stop = ContextVar("extraction_batch_stop", default=None)


class NativePauseChannel:
    """A shared pause flag and counters, plus a Windows resume event."""

    def __init__(self):
        from ctypes import WinDLL, WinError
        from ctypes.wintypes import BOOL, HANDLE, LPCWSTR, LPVOID
        from mmap import mmap

        self.name = f"Local\\ChitoseExtract.Pause.{uuid4().hex}"
        self._state = mmap(-1, 12, tagname=f"{self.name}-state")
        kernel = WinDLL("kernel32", use_last_error=True)
        kernel.CreateEventW.argtypes = (LPVOID, BOOL, BOOL, LPCWSTR)
        kernel.CreateEventW.restype = HANDLE
        for name in ("SetEvent", "ResetEvent", "CloseHandle"):
            function = getattr(kernel, name)
            function.argtypes = (HANDLE,)
            function.restype = BOOL
        self._kernel = kernel
        self._ready = kernel.CreateEventW(None, True, True, f"{self.name}-run")
        if not self._ready:
            self._state.close()
            raise WinError()

    def set_paused(self, paused):
        if paused:
            self._kernel.ResetEvent(self._ready)
            struct.pack_into("<i", self._state, 0, 1)
        else:
            struct.pack_into("<i", self._state, 0, 0)
            self._kernel.SetEvent(self._ready)

    def waiting_count(self):
        # Native slots only acknowledge after they reach a progress callback.
        active, waiting = struct.unpack_from("<ii", self._state, 4)
        return waiting if waiting == active else 0

    def close(self):
        self.set_paused(False)
        self._kernel.CloseHandle(self._ready)
        self._state.close()


class WorkflowPause:
    def __init__(self, on_state):
        self._on_state = on_state
        self._condition = Condition()
        self._state = "running"
        self.finished = False
        self._native = None
        self._native_depth = 0
        self._batch_workers = 0
        self._batch_waiting = 0

    def enable_native_pause(self):
        if os.name != "nt":
            return None
        with self._condition:
            if self._native is None:
                self._native = NativePauseChannel()
                self._native.set_paused(self._state != "running")
            return self._native.name

    def observe_native_pause(self):
        if self._state != "pausing":
            return
        with self._condition:
            self._acknowledge_pause()

    def _acknowledge_pause(self):
        if self._state != "pausing":
            return
        native_waiting = self._native.waiting_count() if self._native is not None else 0
        if self._batch_workers:
            acknowledged = native_waiting + self._batch_waiting == self._batch_workers
        else:
            acknowledged = self._native_depth and native_waiting
        if acknowledged:
            self._change_state("paused")

    def set_paused(self, paused):
        with self._condition:
            if self.finished:
                return
            if paused:
                if self._state == "running":
                    if self._native is not None:
                        self._native.set_paused(True)
                    self._change_state("pausing")
            else:
                if self._native is not None:
                    self._native.set_paused(False)
                if self._state != "running":
                    self._change_state("running")
                self._condition.notify_all()

    def _change_state(self, state):
        self._state = state
        self._on_state(state)

    @property
    def pause_requested(self):
        return self._state != "running"

    def wait(self, stop=None):
        if self._state == "running":
            return
        with self._condition:
            if stop is None:
                if self._state == "pausing" and not self._batch_workers:
                    self._change_state("paused")
                while self._state != "running":
                    self._condition.wait()
                return
            self._batch_waiting += 1
            try:
                self._acknowledge_pause()
                while self._state != "running" and not stop.is_set():
                    self._condition.wait(timeout=0.1)
            finally:
                self._batch_waiting -= 1

    def finish(self):
        with self._condition:
            self.finished = True
            if self._native is not None:
                self._native.close()
                self._native = None
            self._state = "running"
            self._condition.notify_all()

    @contextmanager
    def bind(self):
        token = _active_pause.set(self)
        try:
            yield
        finally:
            self.finish()
            _active_pause.reset(token)


@contextmanager
def native_pause_scope():
    control = _active_pause.get()
    if control is None or control._native is None:
        yield
        return
    with control._condition:
        control._native_depth += 1
    try:
        yield
    finally:
        with control._condition:
            control._native_depth -= 1


class ExtractionBatchStopped(Exception):
    pass


@contextmanager
def extraction_batch_workers(count):
    control = _active_pause.get()
    if control is not None:
        with control._condition:
            control._batch_workers = count
    try:
        yield
    finally:
        if control is not None:
            with control._condition:
                control._batch_workers = 0


@contextmanager
def extraction_batch_worker(stop):
    token = _batch_stop.set(stop)
    control = _active_pause.get()
    try:
        yield
    finally:
        if control is not None:
            with control._condition:
                control._batch_workers -= 1
                control._acknowledge_pause()
        _batch_stop.reset(token)


def extraction_batch_stop():
    return _batch_stop.get()


def pause_checkpoint():
    stop = _batch_stop.get()
    control = _active_pause.get()
    if stop is not None and stop.is_set():
        raise ExtractionBatchStopped()
    if control is not None:
        control.wait(stop)
    if stop is not None and stop.is_set():
        raise ExtractionBatchStopped()


def process_files(files, workers, action, log, label):
    """Only the dispatch thread acknowledges a pause, after all active writes finish."""
    from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

    if workers <= 1:
        for path in files:
            pause_checkpoint()
            yield action(path)
        return

    control = _active_pause.get()
    paths = iter(files)
    pending = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        while True:
            if not pending:
                pause_checkpoint()
            while len(pending) < workers and not (control and control.pause_requested):
                path = next(paths, None)
                if path is None:
                    if not pending:
                        return
                    break
                pending[pool.submit(action, path)] = path
            if not pending:
                continue
            done, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in done:
                path = pending.pop(future)
                try:
                    result = future.result()
                except Exception as err:
                    if log:
                        log(f'{label}失败：{path}：{err}')
                else:
                    yield result
