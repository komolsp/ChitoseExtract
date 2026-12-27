import queue
import threading
import unittest

from unzip_process_pool import run_archive_batches
from workflow_pause import WorkflowPause, pause_checkpoint


class WorkflowPauseTests(unittest.TestCase):
    def test_workflow_stays_at_checkpoint_until_resumed(self):
        states = queue.Queue()
        reached = threading.Event()
        control = WorkflowPause(states.put)

        def run():
            with control.bind():
                pause_checkpoint()
                reached.set()

        worker = threading.Thread(target=run)
        control.set_paused(True)
        self.assertEqual(states.get(timeout=2), 'pausing')
        worker.start()
        try:
            self.assertEqual(states.get(timeout=2), 'paused')
            self.assertFalse(reached.is_set())
            control.set_paused(False)
            self.assertEqual(states.get(timeout=2), 'running')
            self.assertTrue(reached.wait(timeout=2))
        finally:
            control.set_paused(False)
            worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        control.set_paused(True)
        self.assertTrue(states.empty())

    def test_resume_can_cancel_pending_pause(self):
        states = []
        control = WorkflowPause(states.append)
        control.set_paused(True)
        control.set_paused(False)
        with control.bind():
            pause_checkpoint()
        self.assertEqual(states, ['pausing', 'running'])

    def test_parallel_pause_waits_for_every_active_writer(self):
        states = queue.Queue()
        entered = threading.Barrier(3)
        advance = [threading.Event(), threading.Event()]
        reached = [threading.Event(), threading.Event()]
        control = WorkflowPause(states.put)

        def extract(index, _):
            entered.wait(timeout=3)
            advance[index].wait(timeout=3)
            pause_checkpoint()
            reached[index].set()

        def run():
            with control.bind():
                run_archive_batches((0, 1), extract, lambda _: None)

        worker = threading.Thread(target=run)
        worker.start()
        try:
            entered.wait(timeout=3)
            control.set_paused(True)
            self.assertEqual(states.get(timeout=2), 'pausing')
            advance[0].set()
            with self.assertRaises(queue.Empty):
                states.get(timeout=0.15)
            advance[1].set()
            self.assertEqual(states.get(timeout=2), 'paused')
            self.assertFalse(any(event.is_set() for event in reached))
        finally:
            for event in advance:
                event.set()
            control.set_paused(False)
            worker.join(timeout=4)
        self.assertFalse(worker.is_alive())
        self.assertTrue(all(event.is_set() for event in reached))

    def test_failed_batch_joins_other_writer_before_returning(self):
        entered = threading.Barrier(2)
        released = threading.Event()

        def extract(index, _):
            entered.wait(timeout=3)
            if index == 0:
                raise OSError('disk write failed')
            try:
                while True:
                    pause_checkpoint()
                    released.wait(timeout=0.01)
            finally:
                released.set()

        with self.assertRaisesRegex(OSError, 'disk write failed'):
            run_archive_batches((0, 1), extract, lambda _: None)
        self.assertTrue(released.is_set())


if __name__ == '__main__':
    unittest.main()
