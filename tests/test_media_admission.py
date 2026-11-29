import threading
import time
import unittest
from contextlib import ExitStack

from app.media_worker import Admission


class MediaAdmissionTests(unittest.TestCase):
    def test_four_metadata_jobs_leave_capacity_for_viewer(self):
        gate = Admission(8, 8, 4)
        with ExitStack() as stack:
            for _ in range(4):
                stack.enter_context(gate.slot("info", background=True))
            self.assertEqual(gate.active["metadata"], 4)
            with gate.slot("image", timeout=0):
                self.assertEqual(gate.active["image"], 1)
            with self.assertRaises(ConnectionError):
                with gate.slot("taken", background=True, timeout=0):
                    self.fail("background exceeded cap")
        self.assertEqual(sum(gate.active.values()), 0)

    def test_video_limit_is_global_and_background_leaves_one_video_slot(self):
        gate = Admission(8, 8, 4)
        with gate.slot("frame", background=True):
            with self.assertRaises(ConnectionError):
                with gate.slot("frame", background=True, timeout=0):
                    self.fail("background consumed the interactive video slot")
            with gate.slot("segment", timeout=0):
                with self.assertRaises(ConnectionError):
                    with gate.slot("duration", timeout=0):
                        self.fail("third ffmpeg job admitted")
                with gate.slot("image", timeout=0):
                    pass
        self.assertEqual(sum(gate.active.values()), 0)

    def test_waiting_foreground_is_preferred_and_release_on_error(self):
        gate = Admission(2, 4, 4)
        got = threading.Event()
        release = threading.Event()

        def viewer():
            with gate.slot("image", timeout=5):
                got.set()
                release.wait(5)

        with gate.slot("image"):
            with gate.slot("info"):
                t = threading.Thread(target=viewer)
                t.start()
                try:
                    deadline = time.monotonic() + 2
                    while time.monotonic() < deadline:
                        with gate.cv:
                            if gate.waiting["image"]:
                                break
                        time.sleep(.005)
                    with gate.cv:
                        self.assertEqual(gate.waiting["image"], 1)
                except BaseException:
                    release.set()
                    raise
            try:
                with self.assertRaises(ConnectionError):
                    with gate.slot("info", background=True, timeout=0):
                        self.fail("background jumped ahead of viewer")
                self.assertTrue(got.wait(2))
            finally:
                release.set()
                t.join(5)
        with self.assertRaises(RuntimeError):
            with gate.slot("image"):
                raise RuntimeError("decoder failed")
        self.assertEqual(sum(gate.active.values()), 0)
