"""Workflow progress queue and bounded archive batch execution."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from queue import Queue
from threading import Event

from workflow_pause import (
    ExtractionBatchStopped, extraction_batch_worker, extraction_batch_workers,
    pause_checkpoint,
)


class ProcessResourceManager:
    def __init__(self, max_workers: int, parallel_formats=(), *, native_aes_single_entry=True):
        self.max_workers = max(1, max_workers)
        self.parallel_formats = frozenset(parallel_formats)
        self.native_aes_single_entry = native_aes_single_entry
        self.log_queue = Queue()


def run_archive_batches(batches, execute, report_progress):
    stop = Event()

    def work(index, batch):
        with extraction_batch_worker(stop):
            try:
                pause_checkpoint()
                return execute(index, batch)
            except BaseException:
                stop.set()
                raise

    with extraction_batch_workers(len(batches)):
        with ThreadPoolExecutor(max_workers=len(batches)) as executor:
            futures = [
                executor.submit(copy_context().run, work, index, batch)
                for index, batch in enumerate(batches)
            ]
            completed = 0
            failure = None
            for future in as_completed(futures):
                try:
                    future.result()
                except ExtractionBatchStopped:
                    continue
                except Exception as err:
                    if failure is None:
                        failure = err
                else:
                    completed += 1
                    if not stop.is_set():
                        report_progress(completed)
    if failure is not None:
        raise failure
