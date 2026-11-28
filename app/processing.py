"""One coalescing worker for background media and integrity jobs.

The lightweight directory index and interactive requests are independent.
A job is queued once, even if several triggers request it concurrently.
"""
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
