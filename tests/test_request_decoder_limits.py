"""Bounded signed requests and FFmpeg pipe output regressions."""
import asyncio
import os
import sys
import io
from pathlib import Path
import tempfile
import subprocess
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from fastapi import HTTPException
from app import video, images, meta
from test_offline import production_function
from app.public_errors import public_error, PC_ERRORS
from app.pc import PcError


class RequestLimitTests(unittest.TestCase):
    def endpoint(self):
        self.auth = Mock()
        self.auth.check.return_value = {"id":"pc"}
        return production_function("app/main.py", "require_pc", globals_=dict(
            HTTPException=HTTPException, ip_of=lambda r: "test",
            PcError=PcError, public_error=public_error, PC_ERRORS=PC_ERRORS, audit=Mock(),
            limiter=SimpleNamespace(blocked=lambda *a, **k: 0, fail=Mock(return_value=False)), pcauth=self.auth))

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

    def test_signed_auth_error_does_not_disclose_exception(self):
        endpoint = self.endpoint()
        self.auth.check.side_effect = PcError("synthetic-secret /internal/path")
        with self.assertRaises(HTTPException) as exc:
            asyncio.run(endpoint(self.request([])))
        self.assertEqual(exc.exception.status_code, 401)
        self.assertEqual(exc.exception.detail, "pc denied")

    def test_expired_session_keeps_protocol_message(self):
        endpoint = self.endpoint()
        self.auth.check.side_effect = PcError("session")
        with self.assertRaises(HTTPException) as exc:
            asyncio.run(endpoint(self.request([])))
        self.assertEqual(exc.exception.detail, "pc session")


class DecoderLimitTests(unittest.TestCase):
    def test_stdout_and_stderr_limits_kill_child(self):
        for stream, kwargs in (("stdout", {"max_stdout":1024}),("stderr", {"max_stderr":1024})):
            with self.subTest(stream=stream), self.assertRaises(ValueError):
                video._run([sys.executable,"-c",f"import sys; sys.{stream}.buffer.write(b'x'*1000000)"],
                           5, **kwargs)
        self.assertEqual(video._run([sys.executable,"-c","print('ok')"],5).stdout,b"ok\n")

    def test_limited_decoder_does_not_inherit_credentials(self):
        names = ("HA_TOKEN", "SMB_PASSWORD", "GOOGLE_CLIENT_SECRET", "YANDEX_CLIENT_SECRET")
        with patch.dict(os.environ, {key: "synthetic-test-secret" for key in names}):
            code = "import os; print(any(k in os.environ for k in " + repr(names) + "))"
            result = video._run([sys.executable, "-c", code], 5, child_limits=True)
            self.assertEqual(result.returncode, 0)
            self.assertEqual(result.stdout.strip(), b"False")

    def test_timeout_reaps_process_and_releases_slot(self):
        with self.assertRaises(subprocess.TimeoutExpired):
            video._run([sys.executable,"-c","import time; time.sleep(20)"],.2)
        self.assertEqual(video._run([sys.executable,"-c","print('ok')"],5).returncode,0)


    def test_image_encoding_buffer_rejects_before_growth(self):
        with patch.object(images,"MAX_ENCODED_BYTES",4):
            buffer=images.BoundedImageBuffer()
            buffer.write(b"1234")
            with self.assertRaises(images.TooLarge):
                buffer.write(b"5")
            self.assertEqual(buffer.getvalue(),b"1234")

    def test_capture_date_reads_opened_source(self):
        opener = Mock()
        opened = opener.return_value.__enter__ = Mock()
        opener.return_value.__exit__ = Mock(return_value=False)
        with patch.object(meta, "taken_at", return_value=1700000000) as parse:
            self.assertEqual(meta.read_taken(opener, ".mp4", 100, "UTC"), 1700000000)
            parse.assert_called_once_with(opened.return_value, ".mp4", 100, "UTC")
            opener.assert_called_once_with()
        opener.reset_mock()
        self.assertIsNone(meta.read_taken(opener, ".png", 100, "UTC"))
        opener.assert_not_called()

    def test_real_ffmpeg_frame_under_linux_limits(self):
        ffmpeg = video.find_ffmpeg("")
        if not ffmpeg:
            self.skipTest("FFmpeg unavailable")
        from PIL import Image
        from app import transcode
        with tempfile.TemporaryDirectory() as root:
            clip=Path(root)/"test.mp4"
            result=video.bounded_ffmpeg([ffmpeg,"-nostdin","-hide_banner","-loglevel","error",
                "-f","lavfi","-i","color=c=red:s=64x48:d=2","-c:v","mpeg4","-threads","1",
                str(clip)],20)
            self.assertEqual(result.returncode,0,result.stderr.decode("utf-8","replace"))
            frame=video.frame(ffmpeg,"file:"+str(clip),"file",".mp4",48,90)
            with Image.open(io.BytesIO(frame)) as image:
                self.assertEqual(max(image.size),48)
            self.assertGreater(transcode.probe_duration(ffmpeg,"file:"+str(clip),"file","mov"),0)
            if transcode.has_x264(ffmpeg):
                self.assertGreater(len(transcode.segment(ffmpeg,"file:"+str(clip),"file","mov",0,2,"eco")),188)
