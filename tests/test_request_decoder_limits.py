"""Bounded signed requests and FFmpeg pipe output regressions."""
import asyncio
import sys
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from fastapi import HTTPException
from app import video
from test_offline import production_function


class RequestLimitTests(unittest.TestCase):
    def endpoint(self):
        self.auth = Mock()
        self.auth.check.return_value = {"id":"pc"}
        return production_function("app/main.py", "require_pc", globals_=dict(
            HTTPException=HTTPException, ip_of=lambda r: "test",
            limiter=SimpleNamespace(blocked=lambda *a, **k: 0), pcauth=self.auth))

    def request(self, chunks, headers=None):
        async def stream():
            for chunk in chunks:
                yield chunk
        return SimpleNamespace(headers=headers or {}, stream=stream, scope={},
                               method="POST", url=SimpleNamespace(path="/api/pc/changes"),
                               state=SimpleNamespace())

    def test_chunked_over_limit_is_rejected_before_signature(self):
        endpoint = self.endpoint()
        with self.assertRaises(HTTPException) as exc:
            asyncio.run(endpoint(self.request([b"a"*(512*1024),b"b"])))
        self.assertEqual(exc.exception.status_code,413)
        self.auth.check.assert_not_called()

    def test_exact_limit_is_passed_to_signature(self):
        endpoint = self.endpoint()
        request = self.request([b"a"*(256*1024), b"b"*(256*1024)])
        self.assertEqual(asyncio.run(endpoint(request)), {"id":"pc"})
        self.assertEqual(len(request.state.body),512*1024)
        self.assertEqual(self.auth.check.call_args.args[-1],request.state.body)

    def test_misleading_content_length_does_not_bypass_limit(self):
        endpoint = self.endpoint()
        with self.assertRaises(HTTPException) as exc:
            asyncio.run(endpoint(self.request([b"x"*(512*1024+1)], {"content-length":"1"})))
        self.assertEqual(exc.exception.status_code,413)
        self.auth.check.assert_not_called()


class DecoderLimitTests(unittest.TestCase):
    def test_stdout_and_stderr_limits_kill_child(self):
        for stream, kwargs in (("stdout", {"max_stdout":1024}),("stderr", {"max_stderr":1024})):
            with self.subTest(stream=stream), self.assertRaises(ValueError):
                video._run([sys.executable,"-c",f"import sys; sys.{stream}.buffer.write(b'x'*1000000)"],
                           5, **kwargs)
        self.assertEqual(video._run([sys.executable,"-c","print('ok')"],5).stdout,b"ok\n")

    def test_timeout_reaps_process_and_releases_slot(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            video._run([sys.executable,"-c","import time; time.sleep(20)"],.2)
        self.assertEqual(video._run([sys.executable,"-c","print('ok')"],5).returncode,0)
