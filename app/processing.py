"""One coalescing worker for background media and integrity jobs.

The lightweight directory index is independent. Heavy jobs yield to interactive requests.
A job is queued once, even if several triggers request it concurrently.
"""
import asyncio
from collections import deque
import logging
import threading

log = logging.getLogger(__name__)


class Job:
    def __init__(self):
        self.finished = threading.Event()

    def is_alive(self):
        return not self.finished.is_set()


class ProcessingQueue:
    def __init__(self):
        self.mu = threading.Condition()
        self.pending = deque()
        self.jobs = {}
        self.active = None
        self.worker = None
        self.foreground = 0

    def begin_foreground(self):
        with self.mu:
            self.foreground += 1

    def end_foreground(self):
        with self.mu:
            self.foreground -= 1
            if not self.foreground:
                self.mu.notify_all()

    def checkpoint(self, stop=None):
        """Wait between work units. A manual stop still takes effect during a pause."""
        with self.mu:
            while self.foreground and (stop is None or not stop.is_set()):
                self.mu.wait(timeout=0.1 if stop is not None else None)
            return stop is None or not stop.is_set()

    async def async_checkpoint(self):
        while self.foreground:
            await asyncio.sleep(0.1)

    def submit(self, name, fn):
        with self.mu:
            if name in self.jobs:
                return self.jobs[name]
            job = Job()
            self.jobs[name] = job
            self.pending.append((name, fn, job))
            if self.worker is None or not self.worker.is_alive():
                self.worker = threading.Thread(target=self._run, name="meta-processing", daemon=True)
                self.worker.start()
            return job

    def snapshot(self):
        with self.mu:
            return {"active": self.active, "waiting": [name for name,_,_ in self.pending]}

    def _run(self):
        while True:
            with self.mu:
                if not self.pending:
                    self.worker = None
                    return
                while self.foreground:
                    self.mu.wait()
                name, fn, job = self.pending.popleft()
                self.active = name
            try:
                fn()
            except Exception:
                log.exception("background job failed: %s", name)
            finally:
                with self.mu:
                    self.active = None
                    self.jobs.pop(name, None)
                    job.finished.set()
