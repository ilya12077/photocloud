"""Reproducible decoder benchmark; no real user files, Docker or SMB required.

python -m benchmarks.media_worker --baseline /path/to/previous/git/worktree
Run from the root of the new checkout on Linux. All input is synthetic and
in memory. Worker subprocesses use the exact source of the respective checkout.
"""
import argparse
import contextlib
import io
import os
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor

from PIL import Image
from app import geo, images, media_worker


def fixtures():
    out = []
    for i in range(4):
        im = Image.effect_noise((4000, 3000), 25 + i * 5).convert("RGB")
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
        out.append(buf.getvalue())
    return out


def direct(data, kind):
    with io.BytesIO(data) as f:
        if kind == "info":
            return geo.exif_info(images.read_head(f))
        box, q = (400, 60) if kind == "thumb" else (2048, 72)
        if box == 400:
            head = images.read_head(f)
            im = images.embedded_jpeg(head, box)
            if im is not None:
                return images.finish(im, box, q, "webp", None, time.perf_counter())
            raw = head + images.read_limited(f, 150 * 1024**2 - len(head))
        else:
            raw = images.read_limited(f, 150 * 1024**2)
        return images.render(raw, box, q, "webp")


def isolated(data, kind):
    if kind == "info":
        return media_worker.request("info", lambda: io.BytesIO(data),
                                    ext=".jpg", limit=150 * 1024**2)
    box, q = (400, 60) if kind == "thumb" else (2048, 72)
    return media_worker.request("image", lambda: io.BytesIO(data),
                                ext=".jpg", box=box, quality=q, fmt="webp",
                                embedded=(box == 400), limit=150 * 1024**2)


@contextlib.contextmanager
def worker(root):
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / "worker.sock")
        env = dict(os.environ, MEDIA_WORKER_SOCKET=path, MEDIA_WORKER_SLOTS="8")
        env.pop("PYTHONPATH", None)
        child = subprocess.Popen([sys.executable, "-m", "app.media_worker"],
                                 cwd=root, env=env)
        old = os.environ.get("MEDIA_WORKER_SOCKET")
        old_slots = os.environ.get("MEDIA_WORKER_SLOTS")
        os.environ["MEDIA_WORKER_SOCKET"] = path
        os.environ["MEDIA_WORKER_SLOTS"] = "8"
        media_worker.configure(4, 4)
        try:
            deadline = time.monotonic() + 15
            while not Path(path).is_socket():
                if child.poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError("decoder did not start")
                time.sleep(.025)
            yield isolated
        finally:
            child.terminate()
            try:
                child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                child.kill()
                child.wait()
            for key, value in (("MEDIA_WORKER_SOCKET", old), ("MEDIA_WORKER_SLOTS", old_slots)):
                if value is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = value


def measure(fn, data, kind, count, repeats):
    elapsed, latencies = [], []
    def task(i):
        start = time.perf_counter()
        fn(data[i % len(data)], kind)
        return (time.perf_counter() - start) * 1000
    with ThreadPoolExecutor(4, thread_name_prefix="meta-bench" if kind == "info" else "bench") as pool:
        # Warm up both implementations, but never cache a result.
        list(pool.map(task, range(4)))
        for _ in range(repeats):
            start = time.perf_counter()
            latencies.extend(pool.map(task, range(count)))
            elapsed.append(time.perf_counter() - start)
    ordered = sorted(latencies)
    p95 = ordered[max(0, (95 * len(ordered) + 99) // 100 - 1)]
    return count / statistics.median(elapsed), statistics.median(latencies), p95


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--baseline", type=Path)
    p.add_argument("--repeats", type=int, default=3)
    args = p.parse_args()
    data = fixtures()
    print("## Media decoder benchmark", flush=True)
    print(f"CPU affinity: {len(os.sched_getaffinity(0))}; Python {sys.version.split()[0]}; "
          f"Pillow {Image.__version__}; 4 concurrent requests; "
          f"{args.repeats} repetitions; JPEG 4000x3000, "
          f"{sum(map(len,data))/len(data)/1e6:.2f} MB mean; RAM input, no SMB.", flush=True)
    print("| Mode | Task | files/s | p50 ms | p95 ms |", flush=True)
    print("|---|---|---:|---:|---:|", flush=True)
    modes = [("direct", contextlib.nullcontext(direct))]
    if args.baseline:
        modes.append(("previous worker", worker(args.baseline.resolve())))
    modes.append(("current worker", worker(Path.cwd())))
    expected = {kind: direct(data[0], kind) for kind in ("info", "thumb", "preview")}
    for label, ctx in modes:
        with ctx as fn:
            for kind, count in (("info", 120), ("thumb", 24), ("preview", 12)):
                if fn(data[0], kind) != expected[kind]:
                    raise RuntimeError(f"{label} {kind}: result differs from direct")
                rate, p50, p95 = measure(fn, data, kind, count, args.repeats)
                print(f"| {label} | {kind} | {rate:.2f} | {p50:.2f} | {p95:.2f} |", flush=True)


if __name__ == "__main__":
    main()
