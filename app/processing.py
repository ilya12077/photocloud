"""One coalescing worker for background media and integrity jobs.

The lightweight directory index is independent. Heavy jobs yield to interactive requests.
A job is queued once, even if several triggers request it concurrently.
"""
import asyncio
from collections import deque
import logging
import threading
import time

log = logging.getLogger(__name__)


class Job:
    def __init__(self):
        self.finished = threading.Event()

    def is_alive(self):
        return not self.finished.is_set()


class ProcessingQueue:
    upload_grace = 15.0

    def __init__(self):
        self.mu = threading.Condition()
        self.pending = deque()
        self.jobs = {}
        self.active = None
        self.worker = None
        self.foreground = 0
        self.transfers = 0
        self.resume_at = 0.0

    def begin_foreground(self, *, upload=False):
        with self.mu:
            self.foreground += 1
            if upload:
                self.transfers += 1

    def end_foreground(self, *, upload=False):
        with self.mu:
            self.foreground -= 1
            if upload:
                self.transfers -= 1
                # Bridge gaps between chunks/files, but never wait on abandoned upload IDs.
                self.resume_at = time.monotonic() + self.upload_grace
            if upload or not self.foreground:
                self.mu.notify_all()

    def uploading(self):
        with self.mu:
            return bool(self.transfers or time.monotonic() < self.resume_at)

    def checkpoint(self, stop=None, *, index=False):
        """Directory scans yield to uploads. Media jobs also yield to viewers."""
        with self.mu:
            while stop is None or not stop.is_set():
                delay = self.resume_at - time.monotonic()
                busy = self.transfers if index else self.foreground
                if not busy and delay <= 0:
                    return True
                timeout = None if busy else delay
                if stop is not None:
                    timeout = min(timeout or 0.1, 0.1)
                self.mu.wait(timeout)
            return False

    def index_checkpoint(self):
        self.checkpoint(index=True)

    async def async_checkpoint(self):
        while self.foreground or self.uploading():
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
                self.checkpoint()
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
