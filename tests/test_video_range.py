"""Exercise production Range streaming through the real ASGI response stack."""
import asyncio
import contextlib
import io
import re
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from fastapi.testclient import TestClient

from test_offline import production_function


class VideoRangeTests(unittest.TestCase):
    def setUp(self):
        self.data = bytes(range(256)) * 3000
        self.opened = []

        def opener(_):
            file = io.BytesIO(self.data)
            self.opened.append(file)
            return file

        async def on_pc(fn, *args, timeout=30):
            return await asyncio.to_thread(fn, *args)

        serve = production_function("app/main.py", "serve_file", globals_=dict(
            PC=SimpleNamespace(is_up=AsyncMock(return_value=True)),
            storage=SimpleNamespace(open=opener), on_pc=on_pc,
            _size=production_function("app/main.py", "_size"),
            RANGE_RE=re.compile(r"^bytes=(\d*)-(\d*)$"),
            CONTENT_TYPES={".mp4": "video/mp4"}, contextlib=contextlib,
            HTTPException=HTTPException, Response=Response,
            StreamingResponse=StreamingResponse,
        ))
        app = FastAPI()

        @app.get("/video")
        async def video(request: Request):
            return await serve(request, SimpleNamespace(rel="sample.mp4", ext=".mp4"), {})

        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_full_response_and_multiple_ranges(self):
        for value, expected, status, content_range in (
            (None, self.data, 200, None),
            ("bytes=0-1", self.data[:2], 206, f"bytes 0-1/{len(self.data)}"),
            ("bytes=200-600000", self.data[200:600001], 206,
             f"bytes 200-600000/{len(self.data)}"),
            ("bytes=-16", self.data[-16:], 206,
             f"bytes {len(self.data)-16}-{len(self.data)-1}/{len(self.data)}"),
            ("bytes=500000-", self.data[500000:], 206,
             f"bytes 500000-{len(self.data)-1}/{len(self.data)}"),
        ):
            with self.subTest(range=value):
                response = self.client.get("/video", headers={"Range": value} if value else {})
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.content, expected)
                self.assertEqual(response.headers["content-length"], str(len(expected)))
                self.assertEqual(response.headers["accept-ranges"], "bytes")
                self.assertEqual(response.headers["content-type"], "video/mp4")
                self.assertEqual(response.headers.get("content-range"), content_range)
                self.assertTrue(self.opened[-1].closed)

    def test_invalid_range(self):
        response = self.client.get("/video", headers={"Range": f"bytes={len(self.data)}-"})
        self.assertEqual(response.status_code, 416)
        self.assertEqual(response.headers["content-range"], f"bytes */{len(self.data)}")
        self.assertTrue(self.opened[-1].closed)
