"""Кадр из видео для эскиза — через ffmpeg (бинарник из pip-пакета imageio-ffmpeg,
или путь из FFMPEG). Защита: демуксер задаётся явно по расширению и разрешены
только нужные протоколы — иначе файл, замаскированный под .mp4 (например,
HLS-плейлист), мог бы заставить ffmpeg прочитать чужие файлы или URL."""
from __future__ import annotations

import logging
import contextlib
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import re
import os
import time
import shutil
import subprocess
import sys
import threading

log = logging.getLogger("photocloud.video")

DEMUXER = {".mp4": "mov", ".mov": "mov", ".m4v": "mov", ".3gp": "mov", ".webm": "matroska",
           ".mts": "mpegts", ".m2ts": "mpegts", ".avi": "avi",
           ".mpg": "mpeg", ".mpeg": "mpeg", ".vob": "mpeg"}         # MPEG-PS: DVD, старые камеры и ТВ-тюнеры



# QuickTime/MP4 location tags contain signed decimal degrees in ISO 6709.
_LOCATION_RE = re.compile(r"([+-]\d{1,2}(?:\.\d+)?)([+-]\d{1,3}(?:\.\d+)?)(?:[+-]\d+(?:\.\d+)?)?/?")
_LOCATION_TAGS = ("location", "location-eng", "com.apple.quicktime.location.iso6709")


def metadata_from_probe(data: dict) -> dict:
    out = {}
    tags = {str(k).lower(): v for k, v in (data.get("format", {}).get("tags") or {}).items()}
    for key in _LOCATION_TAGS:
        raw = tags.get(key)
        match = _LOCATION_RE.fullmatch(raw.strip()) if isinstance(raw, str) else None
        if match:
            lat, lon = map(float, match.groups())
            if -90 <= lat <= 90 and -180 <= lon <= 180 and (lat or lon):
                out.update(lat=round(lat, 6), lon=round(lon, 6))
                break
    make = next((tags[k].strip() for k in ("com.apple.quicktime.make", "make", "manufacturer")
                 if isinstance(tags.get(k), str) and tags[k].strip()), "")
    model = next((tags[k].strip() for k in ("com.apple.quicktime.model", "model", "device_model")
                  if isinstance(tags.get(k), str) and tags[k].strip()), "")
    if model:
        out["camera"] = (model if make and make.split()[0].lower() in model.lower()
                         else f"{make} {model}".strip())[:512]
    elif make:
        out["camera"] = make[:512]
    for stream in data.get("streams", []):
        if stream.get("codec_type") != "video" or stream.get("disposition", {}).get("attached_pic"):
            continue
        w, h = stream.get("width"), stream.get("height")
        if type(w) is int and type(h) is int and 0 < w <= 200000 and 0 < h <= 200000:
            out.update(width=w, height=h)
            break
    return out


def probe_metadata(src: str, protocols: str, ext: str) -> dict:
    """Read container metadata without decoding frames or copying the original."""
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        raise ConnectionError("ffprobe unavailable")
    dem = DEMUXER.get(ext)
    if not dem:
        return {}
    cmd = [ffprobe, "-v", "error", "-max_alloc", "67108864",
           "-protocol_whitelist", protocols, "-probesize", "5000000",
           "-analyzeduration", "2000000", "-f", dem,
           "-show_entries", "format_tags:stream=codec_type,width,height:stream_disposition=attached_pic",
           "-of", "json", "-i", src]
    try:
        # Use the same bounded, isolated subprocess launch as FFmpeg.
        result = _run(cmd, 20, max_stdout=1024**2, max_stderr=512*1024,
                      child_limits=True)
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("ffprobe metadata deadline") from exc
    if result.returncode:
        # A readable but invalid/unsupported container has no usable metadata.
        return {}
    return metadata_from_probe(json.loads(result.stdout))


def picture_fix(demuxer: str) -> str:
    """Для MPEG-PS (DVD и старые камеры): картинка там чересстрочная и с неквадратными пикселями
    (720×576 — это 4:3 или 16:9) — убираем «гребёнку» и приводим пиксели к квадратным."""
    if demuxer != "mpeg":
        return ""
    return "yadif=deint=interlaced,scale='trunc(iw*sar/2)*2':ih,setsar=1,"


def find_ffmpeg(configured: str) -> str | None:
    """FFMPEG из настроек -> ffmpeg из системы (в Docker поставим пакетом) -> бинарник из pip."""
    if configured:
        return configured if shutil.which(configured) or _exists(configured) else None
    system = shutil.which("ffmpeg")
    if system:
        return system
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:  # noqa: BLE001
        return None


def _exists(p: str) -> bool:
    from pathlib import Path
    return Path(p).is_file()


# Варианты вывода кадра. Формат пикселей задаём ровно тот, что родной для кодировщика:
# ffmpeg 7.1 больше не подменяет его сам и падает с -22 (Invalid argument), если попросить
# «чужой» (например rgb24 для bmp или 10-битный yuv для mjpeg). Сжатие в WebP делает Pillow.
_OUTPUTS = [
    ("bgr24", "bmp", b"BM"),           # без сжатия — быстрее всего
    ("rgb24", "png", b"\x89PNG"),       # запасной вариант
]
_preferred = 0                         # вариант вывода, который сработал последним

# Способы достать кадр, от быстрого к надёжному:
#   fast  — только ключевые кадры, 1-я секунда (на 4K HEVC ~0.2 с вместо ~0.8 с)
#   exact — честный поиск 1-й секунды (декодирует промежуточные кадры)
#   first — самый первый кадр без поиска (короткие ролики, странные таймстемпы)
# У части телефонных роликов (B-кадры + edit list) «только ключевые» не даёт ни одного
# кадра — тогда идём дальше. Если fast подряд не срабатывает, начинаем сразу с exact.
_MODES = {
    "fast": ["-skip_frame", "nokey", "-ss", "1"],
    "exact": ["-ss", "1"],
    "first": [],
}
_fast_fail = 0


def redact_source(text: str) -> str:
    # Loopback URLs include a private per-process media access token.
    return re.sub(r"(?i)([?&]k=)[^&\s\x22\x27]+", r"\1[скрыто]", text)


def _clean_err(b: bytes, limit: int = 700) -> str:
    """Начало ошибки ffmpeg — самое важное (там причина), хвост — следствия."""
    t = b.decode("utf-8", "replace").replace("\r", "").strip()
    lines = [ln for ln in t.splitlines() if ln.strip()]
    t = redact_source(" | ".join(lines))
    return (t[:limit] + " …") if len(t) > limit else (t or "—")


def describe(ffmpeg: str, src: str, protocols: str, demuxer: str) -> str:
    """Какие потоки внутри файла (кодек, размер, пиксели) — для диагностики в логе."""
    try:
        r = bounded_ffmpeg([ffmpeg, "-nostdin", "-hide_banner", "-threads", "1",
                            "-protocol_whitelist", protocols, "-f", demuxer, "-i", src], 30)
        out = r.stderr.decode("utf-8", "replace")
        keep = [ln.strip() for ln in out.splitlines() if "Stream #" in ln or "Duration:" in ln
                or "displaymatrix" in ln.lower() or "rotation" in ln.lower()]
        return redact_source(" | ".join(keep))[:700] or "—"
    except Exception as e:  # noqa: BLE001
        return f"не удалось описать ({type(e).__name__})"


# --- «битые» цветовые метки. Некоторые телефоны пишут в H.264/HEVC цветовую матрицу
# со значением «reserved». ffmpeg 7.1 такие кадры отвергает («Invalid color space»).
# Лечим без перекодирования исходника: битстрим-фильтр на входе переписывает метку
# на обычную smpte170m (как и записано у них в transfer). Делается только для таких файлов.
_colorfix: dict[str, list[str]] = {}
_BAD_COLOR = (b"Invalid color space", b"Invalid color primaries", b"Invalid color trc")


def colorfix_args(ffmpeg: str, src: str, protocols: str, demuxer: str) -> list[str]:
    if src in _colorfix:
        return _colorfix[src]
    info = describe(ffmpeg, src, protocols, demuxer)
    bsf = "hevc_metadata" if "Video: hevc" in info else "h264_metadata" if "Video: h264" in info else ""
    args = ["-bsf:v", f"{bsf}=matrix_coefficients=6:colour_primaries=6:transfer_characteristics=6"] if bsf else []
    if len(_colorfix) > 2000:
        _colorfix.clear()
    _colorfix[src] = args
    return args


# ---- остановка ffmpeg, когда результат больше не нужен (вышли из видео)
# Поток, запускающий ffmpeg, может пометить себя тегом (обычно id файла); stop(tag)
# убивает все процессы с этим тегом, и запрос заканчивается исключением Stopped.
class Stopped(Exception):
    """ffmpeg остановлен: результат больше никому не нужен."""


_tls = threading.local()
_procs: dict[str, set] = {}
_stopped: dict[str, float] = {}
_procs_mu = threading.Lock()


def tagged(tag: str, fn):
    """Выполнить fn, пометив все запущенные им ffmpeg тегом."""
    _tls.tag = tag
    try:
        return fn()
    finally:
        _tls.tag = None


def stop(tag: str) -> int:
    with _procs_mu:
        procs = list(_procs.get(tag, ()))
        if procs:
            _stopped[tag] = len(procs)
    for pr in procs:
        try:
            pr.kill()
        except OSError:
            pass
    return len(procs)


# Bound all decoder output before it accumulates in memory.
# The semaphore is shared by FFmpeg previews, transcodes and FFprobe.
MAX_STDOUT = 32 * 1024 * 1024
MAX_STDERR = 512 * 1024
_FFMPEG_SLOTS = threading.BoundedSemaphore(2)


def _run(cmd: list[str], timeout: int, max_stdout=MAX_STDOUT, max_stderr=MAX_STDERR,
         child_limits=False) -> subprocess.CompletedProcess:
    started = time.monotonic()
    if not _FFMPEG_SLOTS.acquire(timeout=timeout):
        raise subprocess.TimeoutExpired(cmd, timeout)
    pr = None
    tag = getattr(_tls, "tag", None)
    readers = []
    errors = []
    chunks = [bytearray(), bytearray()]
    try:
        actual = cmd
        env = None
        if child_limits:
            # Never pass application credentials even to the resource-limit helper.
            allowed = {"PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ"}
            if sys.platform == "win32":
                allowed |= {"SYSTEMROOT", "WINDIR", "TEMP", "TMP"}
            env = {key: value for key, value in os.environ.items()
                   if key.upper() in allowed}
            if sys.platform.startswith("linux"):
                # No preexec_fn in the threaded server; use the trusted helper
                # by absolute path so it does not depend on PYTHONPATH.
                helper = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ffmpeg_limits.py")
                actual = [sys.executable, helper, str(os.getpid()), str(timeout), *cmd]
        pr = subprocess.Popen(actual, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                              creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)
        if tag:
            with _procs_mu:
                _procs.setdefault(tag, set()).add(pr)

        def drain(pipe, output, maximum):
            try:
                while True:
                    data = os.read(pipe.fileno(), min(65536, maximum-len(output)+1))
                    if not data:
                        return
                    if len(data) > maximum-len(output):
                        raise ValueError("FFmpeg output limit exceeded")
                    output.extend(data)
            except Exception as exc:
                errors.append(exc)
                try:
                    pr.kill()
                except OSError:
                    pass

        for pipe, output, limit in zip((pr.stdout, pr.stderr), chunks, (max_stdout, max_stderr)):
            thread = threading.Thread(target=drain, args=(pipe, output, limit), daemon=True)
            readers.append(thread)
            thread.start()
        remaining = max(0.01, timeout - (time.monotonic()-started))
        pr.wait(timeout=remaining)
        for thread in readers:
            thread.join(timeout=2)
        if any(thread.is_alive() for thread in readers):
            raise subprocess.TimeoutExpired(cmd, timeout)
        if errors:
            raise errors[0]
        if tag and pr.returncode != 0:
            with _procs_mu:
                if _stopped.pop(tag, None) is not None:
                    raise Stopped()
        return subprocess.CompletedProcess(cmd, pr.returncode, bytes(chunks[0]), bytes(chunks[1]))
    finally:
        try:
            if pr is not None:
                if pr.poll() is None:
                    pr.kill()
                    pr.wait()
                for thread in readers:
                    thread.join(timeout=2)
                for pipe in (pr.stdout, pr.stderr):
                    pipe.close()
                if tag:
                    with _procs_mu:
                        ps = _procs.get(tag)
                        if ps is not None:
                            ps.discard(pr)
                            if not ps:
                                del _procs[tag]
                                _stopped.pop(tag, None)
        finally:
            _FFMPEG_SLOTS.release()


def bounded_ffmpeg(cmd, timeout):
    return _run([cmd[0], "-max_alloc", str(128 * 1024 * 1024),
                 "-filter_threads", "1", "-filter_complex_threads", "1", *cmd[1:]],
                timeout, child_limits=True)


def run_ff(cmd: list[str], src: str, protocols: str, demuxer: str, timeout: int):
    """Запуск ffmpeg; при «Invalid color space» — один повтор с исправлением метки цвета."""
    ffmpeg = cmd[0]
    pre = _colorfix.get(src)
    if pre:
        i = cmd.index("-i")
        cmd = cmd[:i] + pre + cmd[i:]
    r = bounded_ffmpeg(cmd, timeout)
    if pre is None and r.returncode != 0 and any(m in r.stderr for m in _BAD_COLOR):
        fix = colorfix_args(ffmpeg, src, protocols, demuxer)
        if fix:
            i = cmd.index("-i")
            r = bounded_ffmpeg(cmd[:i] + fix + cmd[i:], timeout)
    return r


def _signed(code: int) -> int:
    """Windows отдаёт код возврата беззнаковым: 4294967274 == -22."""
    return code - (1 << 32) if code > 0x7FFFFFFF else code


def _source_unavailable(err: bytes) -> bool:
    e = err or b""
    return any(x in e for x in (b"Server returned 5", b"Connection refused", b"Connection reset",
                                b"Connection timed out"))


class NoVideo(ValueError):
    """В файле нет видеодорожки — только звук (диктофонные .3gp и т. п.)."""


def frame(ffmpeg: str, src: str, protocols: str, ext: str, box: int, quality: int) -> bytes:
    """Кадр (BMP/PNG) с длинной стороной <= box. src — 'file:<путь>' или http-URL."""
    global _preferred, _fast_fail
    fmt = DEMUXER.get(ext)
    if not fmt:
        raise ValueError("unsupported video")
    flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
    modes = ["exact", "first"] if _fast_fail >= 5 else ["fast", "exact", "first"]
    order = [_preferred] + [i for i in range(len(_OUTPUTS)) if i != _preferred]
    last = None
    for oi in order:
        pix, codec, magic = _OUTPUTS[oi]
        for mode in modes:
            cmd = [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error",
                   "-protocol_whitelist", protocols, "-threads", "1",
                   "-f", fmt, *_MODES[mode], "-i", src,
                   "-map", "0:v:0", "-an", "-sn", "-dn", "-frames:v", "1",
                   "-vf", picture_fix(fmt) + f"scale={box}:{box}:force_original_aspect_ratio=decrease:flags=bilinear,format={pix}",
                   "-f", "image2pipe", "-c:v", codec, "pipe:1"]
            r = run_ff(cmd, src, protocols, fmt, 25)
            if r.returncode == 0 and r.stdout[:len(magic)] == magic:
                if oi != _preferred:
                    log.info("кадры видео: переключился на вывод %s/%s", codec, pix)
                    _preferred = oi
                if mode == "fast":
                    _fast_fail = max(0, _fast_fail - 1)
                elif "fast" in modes:
                    _fast_fail += 1
                    if _fast_fail == 5:
                        log.info("кадры видео: быстрый способ не подходит этим файлам, использую точный")
                return r.stdout
            last = r
            if r.returncode != 0 and b"matches no streams" in (r.stderr or b""):
                raise NoVideo("audio only")     # перебирать способы бессмысленно
            if r.returncode != 0 and _source_unavailable(r.stderr):
                # исходник не отдался (ПК выключен/не отвечает) — файл тут ни при чём:
                # не перебираем способы и не помечаем видео как «не декодируется»
                raise ConnectionError("video source unavailable")
            if r.returncode != 0:
                break                       # ошибка формата вывода — пробуем следующий вариант вывода
            # код 0, но кадра нет — пробуем следующий способ
    code = _signed(last.returncode)
    info = describe(ffmpeg, src, protocols, fmt)
    if "Stream #" in info and "Video:" not in info:
        raise NoVideo("audio only")             # в файле только звук — это не ошибка
    log.warning("ffmpeg не смог взять кадр из %s (код %s): %s || потоки: %s", ext, code,
                _clean_err(last.stderr), info)
    raise ValueError(f"FFmpeg ({code}): {_clean_err(last.stderr, 420)}")


@contextlib.contextmanager
def video_source(source):
    """A private, temporary loopback HTTP Range endpoint for one opened source."""
    stopped = threading.Event()
    route = '/' + secrets.token_urlsafe(32)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_HEAD(self):
            self.serve(False)

        def do_GET(self):
            self.serve(True)

        def serve(self, body):
            if self.path != route:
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
                            data = source._at_unlocked(start, min(256 * 1024, end-start+1))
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
        yield f"http://127.0.0.1:{http.server_port}{route}"
    finally:
        stopped.set()
        http.shutdown()
        http.server_close()
        thread.join()
        # Drain the last Range read before releasing the opened source.
        with source.lock:
            pass



def local_video_info(f, ext):
    """Probe an already opened file without copying it or exposing its path."""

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
        result = probe_metadata(src, "http,tcp", ext)
    if source.error is not None:
        raise source.error
    return result
