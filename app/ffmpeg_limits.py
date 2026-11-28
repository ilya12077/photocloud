"""Linux resource limits for an FFmpeg child, without preexec_fn in threads."""
import ctypes
import os
import resource
import signal
import sys


def main():
    parent, timeout = int(sys.argv[1]), int(sys.argv[2])
    command = sys.argv[3:]
    # Kill the decoder if its calling worker or web server dies.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent:
        raise SystemExit(125)
    for kind, requested in ((resource.RLIMIT_AS, 1024 * 1024**2),
                            (resource.RLIMIT_CPU, timeout + 5),
                            (resource.RLIMIT_CORE, 0)):
        _, hard = resource.getrlimit(kind)
        limit = requested if hard == resource.RLIM_INFINITY else min(requested, hard)
        resource.setrlimit(kind, (limit, limit))
    # Do not expose SMB, OAuth or notification tokens through FFmpeg's environment.
    env = {key: value for key, value in os.environ.items()
           if key in ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ")}
    os.execvpe(command[0], command, env)


if __name__ == "__main__":
    main()
