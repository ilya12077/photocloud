"""Isolated media decoder. The peer can read only the already opened source.
No pickle, shell, filenames, URLs, credentials or filesystem commands cross IPC.
"""
from __future__ import annotations

import contextlib
import io
import json
import math
import os
import re
import socket
import socketserver
import signal
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

CHUNK = 256 * 1024
MAX_RESULT = 32 * 1024 * 1024
SOCKET = "/run/photocloud-media/worker.sock"


def enabled():
    return bool(os.environ.get("MEDIA_WORKER_SOCKET"))


def _exact(sock, n):
    out = bytearray()
    while len(out) < n:
        part = sock.recv(n - len(out))
        if not part:
            raise ConnectionError("media worker disconnected")
        out.extend(part)
    return bytes(out)


def _send(sock, data):
    sock.sendall(struct.pack("!I", len(data)) + data)


def _recv(sock, maximum):
    n = struct.unpack("!I", _exact(sock, 4))[0]
    if n > maximum:
        raise ValueError("oversized media IPC message")
    return _exact(sock, n)


def _json(sock, obj):
    _send(sock, json.dumps(obj, allow_nan=False).encode("utf-8"))


def _slot_count():
    # Same setting on both sides of the socket. Independent of SMB credentials.
    return max(2, min(32, int(os.environ.get("MEDIA_WORKER_SLOTS", "8"))))


class Admission:
    """Main-process admission before opening a file or connecting to the worker.

    Keep the existing foreground image scheduler and metadata thread count,
    but prevent independent queues from overwhelming the isolated decoder.
    FFmpeg's in-process semaphore is per fork, so enforce its global cap here.
    """
    def __init__(self, total, workers, meta_threads):
        self.total = total
        self.limits = {"image": min(total, workers + 1),
                       "metadata": min(total, meta_threads + 1),
                       "video": 2}
        self.bg_limit = min(meta_threads, 4, max(1, total - 2))
        self.cv = threading.Condition()
        self.active = {k: 0 for k in self.limits}
        self.background = {k: 0 for k in self.limits}
        self.waiting = {k: 0 for k in self.limits}

    @staticmethod
    def lane(op):
        if op in ("frame", "duration", "segment", "live"):
            return "video"
        if op in ("taken", "info"):
            return "metadata"
        return "image"

    def _fits(self, lane):
        return sum(self.active.values()) < self.total and self.active[lane] < self.limits[lane]

    def _can_enter(self, lane, background):
        if not self._fits(lane):
            return False
        if not background:
            return True
        return (sum(self.background.values()) < self.bg_limit
                and self.background[lane] < max(1, self.limits[lane] - 1)
                and not any(self.waiting[k] and self._fits(k) for k in self.waiting))

    @contextlib.contextmanager
    def slot(self, op, background=False, timeout=240):
        lane = self.lane(op)
        end = time.monotonic() + timeout
        with self.cv:
            if not background:
                self.waiting[lane] += 1
            try:
                while not self._can_enter(lane, background):
                    left = end - time.monotonic()
                    if left <= 0:
                        raise ConnectionError("media worker queue timeout")
                    self.cv.wait(left)
                self.active[lane] += 1
                if background:
                    self.background[lane] += 1
            finally:
                if not background:
                    self.waiting[lane] -= 1
                self.cv.notify_all()
        try:
            yield
        finally:
            with self.cv:
                self.active[lane] -= 1
                if background:
                    self.background[lane] -= 1
                self.cv.notify_all()


_admission = None


def configure(workers, meta_threads):
    """Call once at main server startup; the standalone decoder never uses it."""
    global _admission
    _admission = Admission(_slot_count(), workers, meta_threads)


def request(op, opener, **args):
    """Keep waiting work outside the worker socket and outside SMB."""
    global _admission
    if _admission is None:
        # Standalone tests/tools that do not load the web server configuration.
        configure(max(2, min(8, (os.cpu_count() or 2) + 1)), 4)
    background = threading.current_thread().name.startswith(("index", "meta"))
    with _admission.slot(op, background=background):
        return _request(op, opener, **args)


def _request(op, opener, **args):
    """Server side. No decoding here; read requests are bounded and path-free."""
    from . import video
    from .images import TooLarge
    with opener() as source, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        size = source.seek(0, 2)
        source.seek(0)
        sock.settimeout(240)
        try:
            sock.connect(os.environ["MEDIA_WORKER_SOCKET"])
        except OSError as exc:
            raise ConnectionError("media worker unavailable") from exc
        _json(sock, {"op": op, "size": size, **args})
        deadline = time.monotonic() + 240
        budget = min(8 * 1024**3, size * 4 + 64 * 1024**2)
        position = 0
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("media worker deadline")
            sock.settimeout(remaining)
            msg = json.loads(_recv(sock, 8192))
            if not isinstance(msg, dict):
                raise ValueError("invalid media IPC")
            if "read" in msg:
                pos, count = msg["read"]
                if (type(pos) is not int or type(count) is not int or
                        not 0 <= pos <= size or not 0 <= count <= min(CHUNK, size-pos, budget)):
                    raise ValueError("invalid media range")
                budget -= count
                if pos != position:
                    source.seek(pos)
                data = source.read(count)
                position = pos + len(data)
                if len(data) > count:
                    raise ValueError("invalid read size")
                _send(sock, data)
                continue
            if msg.get("ok") is True:
                data = _recv(sock, MAX_RESULT if op not in ("info", "duration", "taken") else 8192)
                if op == "info":
                    value = json.loads(data)
                    if not isinstance(value, dict):
                        raise ValueError("invalid metadata")
                    clean = {}
                    for key in ("width", "height"):
                        n = value.get(key)
                        if type(n) is int and 0 < n <= 200000:
                            clean[key] = n
                    camera = value.get("camera")
                    if isinstance(camera, str):
                        clean["camera"] = camera[:512]
                    lat, lon = value.get("lat"), value.get("lon")
                    if (type(lat) in (int, float) and type(lon) in (int, float)
                            and math.isfinite(lat) and math.isfinite(lon)
                            and -90 <= lat <= 90 and -180 <= lon <= 180):
                        clean.update(lat=lat, lon=lon)
                    return clean
                if op == "taken":
                    value = json.loads(data)
                    from . import meta
                    if value is not None and (type(value) not in (int,float) or not math.isfinite(value)
                            or meta._plausible(value) is None):
                        raise ValueError("invalid capture time")
                    return value
                if op == "duration":
                    value = json.loads(data)
                    if value is not None and (type(value) not in (int, float)
                            or not math.isfinite(value) or value <= 0):
                        raise ValueError("invalid duration")
                    return value
                if op in ("image", "frame"):
                    if args.get("fmt") == "webp":
                        valid = data[:4] == b"RIFF" and data[8:12] == b"WEBP"
                    else:
                        valid = data[:2] == b"\xff\xd8"
                    if not valid:
                        raise ValueError("invalid image result")
                return data
            if msg.get("error") == "audio":
                raise video.NoVideo("audio only")
            if msg.get("error") == "too_large":
                raise TooLarge()
            if msg.get("error") == "unavailable":
                raise ConnectionError("media source unavailable")
            raise ValueError("media decoder failed")


class RemoteFile:
    def __init__(self, sock, size):
        self.sock, self.size, self.pos = sock, size, 0
        self.lock = threading.Lock()

    def _at_unlocked(self, pos, count):
        _json(self.sock, {"read": [pos, count]})
        return _recv(self.sock, count)

    def at(self, pos, count):
        with self.lock:
            return self._at_unlocked(pos, count)

    def seek(self, pos, whence=0):
        self.pos = (0 if whence == 0 else self.pos if whence == 1 else self.size) + pos
        if self.pos < 0:
            raise ValueError("negative position")
        return self.pos

    def tell(self):
        return self.pos

    def read(self, n=-1):
        left = max(0, self.size-self.pos)
        n = left if n < 0 else min(n, left)
        parts = bytearray()
        while n:
            data = self.at(self.pos, min(n, CHUNK))
            if not data:
                break
            self.pos += len(data)
            n -= len(data)
            parts.extend(data)
        return bytes(parts)


@contextlib.contextmanager
def video_source(source):
    """FFmpeg gets a loopback-only HTTP Range endpoint in the worker namespace."""
    stopped = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_HEAD(self):
            self.serve(False)

        def do_GET(self):
            self.serve(True)

        def serve(self, body):
            if self.path != "/source":
                self.send_error(404)
                return
            size = source.size
            start, end, status = 0, size-1, 200
            header = self.headers.get("Range")
            if header:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
                if not match or not any(match.groups()):
                    self.send_error(416)
                    return
                a, b = match.groups()
                start = int(a) if a else max(0, size-int(b))
                end = min(int(b), size-1) if a and b else size-1
                status = 206
            if start > end or start >= size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            self.send_response(status)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(end-start+1))
            self.send_header("Connection", "close")
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            self.end_headers()
            if body:
                try:
                    while start <= end and not stopped.is_set():
                        with source.lock:
                            if stopped.is_set():
                                break
                            data = source._at_unlocked(start, min(CHUNK, end-start+1))
                        if not data:
                            break
                        self.wfile.write(data)
                        start += len(data)
                except (OSError, ValueError):
                    pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, kwargs={"poll_interval": .05}, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{http.server_port}/source"
    finally:
        stopped.set()
        http.shutdown()
        http.server_close()
        thread.join()
        # Drain the last Range read before the final IPC result is sent.
        with source.lock:
            pass



def local_video_info(f, ext):
    """Use the same seekable Range source in standalone/development mode."""
    from . import video

    class Source:
        def __init__(self):
            self.size = f.seek(0, 2)
            self.lock = threading.Lock()
            self.error = None

        def _at_unlocked(self, pos, count):
            try:
                f.seek(pos)
                return f.read(count)
            except Exception as exc:
                self.error = exc
                raise

    source = Source()
    with video_source(source) as src:
        result = video.probe_metadata(src, "http,tcp", ext)
    if source.error is not None:
        raise source.error
    return result


def process(source, msg):
    from . import geo, images, transcode, video, meta
    op = msg["op"]
    ext = msg.get("ext", "")
    if op == "taken":
        from zoneinfo import ZoneInfo
        return json.dumps(meta.taken_at(source, ext, source.size, ZoneInfo(msg["tz"])), allow_nan=False).encode()
    if op in ("image", "info"):
        limit = int(msg["limit"])
        if not 0 < limit <= 1024**3:
            raise ValueError("invalid decode limit")
        limit = min(limit, 256 * 1024**2)
        if op == "info":
            if ext in video.DEMUXER:
                with video_source(source) as src:
                    info = video.probe_metadata(src, "http,tcp", ext)
                return json.dumps(info, allow_nan=False).encode()
            head = source.read(512*1024) if ext in (".heic", ".heif") else images.read_head(source)
            info = geo.exif_info(head)
            if ext in (".heic", ".heif") and "lat" not in info and source.size > len(head):
                try:
                    info = geo.exif_info(head + images.read_limited(source, max(0, limit-len(head))))
                except images.TooLarge:
                    pass
            return json.dumps(info, allow_nan=False).encode()
        box, quality, fmt = int(msg["box"]), int(msg["quality"]), msg["fmt"]
        if not 1 <= box <= 8192 or not 1 <= quality <= 100 or fmt not in ("jpeg", "webp"):
            raise ValueError("invalid image options")
        if msg.get("embedded") and ext in (".jpg", ".jpeg"):
            head = images.read_head(source)
            im = images.embedded_jpeg(head, box)
            if im is not None:
                return images.finish(im, box, quality, fmt, None, time.perf_counter())
            # Reuse the prefix exactly as the in-process image path does.
            if len(head) > limit:
                raise images.TooLarge()
            data = head + images.read_limited(source, limit - len(head))
        else:
            data = images.read_limited(source, limit)
        if msg.get("embedded") and ext in (".heic", ".heif"):
            im = images.embedded_heic(data, box)
            if im is not None:
                return images.finish(im, box, quality, fmt, None, time.perf_counter())
        return images.render(data, box, quality, fmt)
    if op not in ("frame", "duration", "segment", "live") or ext not in video.DEMUXER:
        raise ValueError("unsupported operation")
    ffmpeg = video.find_ffmpeg("")
    if not ffmpeg:
        raise ValueError("missing ffmpeg")
    dem = video.DEMUXER[ext]
    with video_source(source) as src:
        prot = "http,tcp"
        if op == "duration":
            return json.dumps(transcode.probe_duration(ffmpeg, src, prot, dem), allow_nan=False).encode()
        if op == "segment":
            index, duration, profile = int(msg["index"]), float(msg["duration"]), msg["profile"]
            if not 0 <= index <= 100000 or not math.isfinite(duration) or duration <= 0 or profile not in transcode.PROFILES:
                raise ValueError("invalid segment")
            return transcode.segment(ffmpeg, src, prot, dem, index, duration, profile)
        if op == "live":
            return transcode.live_clip(ffmpeg, src, prot, dem, msg["profile"])
        box, quality, fmt = int(msg["box"]), int(msg["quality"]), msg["fmt"]
        if not 1 <= box <= 8192 or not 1 <= quality <= 100 or fmt not in ("jpeg", "webp"):
            raise ValueError("invalid frame options")
        return images.render(video.frame(ffmpeg, src, prot, ext, box, 90), box, quality, fmt)


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        from . import images, video
        sock = self.request
        sock.settimeout(240)
        # One request per child: even a decoder stuck in native code is
        # terminated by the kernel alarm, not just by an IPC read timeout.
        import resource
        limit = 1024 * 1024**2
        _, hard = resource.getrlimit(resource.RLIMIT_AS)
        if hard != resource.RLIM_INFINITY:
            limit = min(limit, hard)
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.alarm(240)
        try:
            msg = json.loads(_recv(sock, 8192))
            size = msg["size"]
            if type(size) is not int or size < 0:
                raise ValueError("invalid file size")
            result = process(RemoteFile(sock, size), msg)
            if len(result) > MAX_RESULT:
                raise ValueError("oversized result")
            _json(sock, {"ok": True})
            _send(sock, result)
        except Exception as exc:
            code = ("audio" if isinstance(exc, video.NoVideo) else "too_large" if isinstance(exc, images.TooLarge)
                    else "unavailable" if isinstance(exc, (ConnectionError, TimeoutError)) else "invalid")
            with contextlib.suppress(OSError):
                _json(sock, {"error": code})


class Server(socketserver.ForkingMixIn, socketserver.UnixStreamServer):
    # The parent has no decoder threads. Forked request processes have their
    # own address-space limits and hard wall-clock deadline, and are reaped.
    max_children = 8
    request_queue_size = 32
    block_on_close = False


def preload_decoders():
    """Import trusted code before fork, never decode an input in the parent.

    Each request still gets a fresh child and its own resource/time limits.
    The read-only module pages are shared by copy-on-write.
    """
    from . import geo, images, meta, transcode, video
    from PIL import Image, WebPImagePlugin
    Image.preinit()  # JPEG/PNG/BMP/GIF/PPM plugins; no external input
    # images already registers the optional HEIF opener at import time.


def main():
    preload_decoders()
    path = os.environ.get("MEDIA_WORKER_SOCKET", SOCKET)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    with Server(path, Handler) as server:
        server.max_children = _slot_count()
        os.chmod(path, 0o600)
        server.serve_forever()


if __name__ == "__main__":
    main()
