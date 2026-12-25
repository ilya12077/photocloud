"""Decode TIFF-based DNG in a bounded subprocess. Originals never leave memory."""
import io
import os
import subprocess
import sys
import threading

_slot = threading.Semaphore(1)


def preview(data: bytes, box: int) -> bytes:
    # Some phone exports are already JPEGs, despite the .dng extension.
    if data.startswith(b"\xff\xd8"):
        return data
    if data[:4] not in (b"II*\0", b"MM\0*"):
        raise ValueError("Неизвестный заголовок DNG")
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "SystemRoot", "SYSTEMROOT", "LANG", "LC_ALL", "TEMP", "TMP")}
    env.update(OMP_NUM_THREADS="1", OPENBLAS_NUM_THREADS="1")
    with _slot:
        try:
            result = subprocess.run([sys.executable, os.path.abspath(__file__), str(min(box, 4096))],
                                    input=data, capture_output=True, timeout=40, env=env)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("Истекло время обработки DNG") from exc
    if result.returncode or not result.stdout.startswith(b"P6"):
        error = result.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ValueError("DNG: " + (error[-1][:160] if error else f"код {result.returncode}"))
    return result.stdout


def _decode(box):
    if sys.platform.startswith("linux"):
        import resource
        for kind, requested in ((resource.RLIMIT_AS, 1536 * 1024**2),
                                (resource.RLIMIT_CPU, 35), (resource.RLIMIT_CORE, 0)):
            hard = resource.getrlimit(kind)[1]
            limit = requested if hard == resource.RLIM_INFINITY else min(requested, hard)
            resource.setrlimit(kind, (limit, limit))
    import rawpy
    from PIL import Image

    # Inspect sizes before unpacking the sensor mosaic. Let LibRaw apply
    # camera orientation and white balance, even for files without thumbnails.
    with rawpy.RawPy() as raw:
        raw.open_buffer(io.BytesIO(sys.stdin.buffer.read()))
        sizes = raw.sizes
        if not 0 < sizes.raw_width * sizes.raw_height <= 200_000_000:
            raise ValueError("Недопустимый размер матрицы DNG")
        half = max(sizes.width, sizes.height) >= 2 * box
        raw.unpack()
        pixels = raw.postprocess(half_size=half, use_camera_wb=True, output_bps=8)
    image = Image.fromarray(pixels)
    image.thumbnail((box, box), Image.Resampling.LANCZOS)
    image.save(sys.stdout.buffer, "PPM")


if __name__ == "__main__":
    _decode(int(sys.argv[1]))
