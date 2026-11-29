"""Photocloud — бэкап: копирует оригиналы фото и видео с сервера photocloud на этот компьютер.

Один файл, больше ничего не нужно: двойной щелчок (откроется через pythonw, без консоли).
Недостающие библиотеки (httpx, pystray, pillow) программа предложит поставить сама.
Дальше живёт значком в трее; автозапуск при входе в Windows и обновление с GitHub — в настройках.
Настройки, журнал и служебные файлы — в %USERPROFILE%\\.photocloud-backup.

Папка бэкапа:
    Архив\\…        — копия архива один в один (пути и даты изменения как на ПК)
    Версии\\…       — прежние варианты изменённых файлов и повреждённые копии, хранятся всегда
    Удалённые\\…    — файлы, которых больше нет на ПК, хранятся всегда
    .photocloud-backup\\state.db, tmp\\ — своя база и недокачанные файлы
"""
from __future__ import annotations

# --- самое первое: любая ошибка при старте — в журнал. Под pythonw консоли нет, и без этого
# программа, упавшая при входе в Windows, просто молча исчезает.
import os
import sys
import time
import traceback


def _boot_log(text: str) -> None:
    try:
        base = os.environ.get("USERPROFILE") if sys.platform == "win32" else \
            os.environ.get("XDG_CONFIG_HOME", os.path.join(os.path.expanduser("~"), ".config"))
        d = os.path.join(base or os.path.expanduser("~"), ".photocloud-backup" if sys.platform == "win32"
                         else "photocloud-backup")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "backup.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + " " + text.rstrip() + "\n")
    except Exception:  # noqa: BLE001
        pass


def _crash(exc_type, exc, tb) -> None:
    _boot_log("CRITICAL программа упала:\n" + "".join(traceback.format_exception(exc_type, exc, tb)))


sys.excepthook = _crash
_boot_log(f"BOOT процесс запущен: {' '.join(sys.argv)} (python {sys.executable})")

import base64
import collections
import concurrent.futures
import datetime
import hashlib
import importlib
import importlib.util
import json
import logging
import logging.handlers
import queue
import re
import shutil
import socket
import sqlite3
import subprocess
import threading
import zlib
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

# сторонние библиотеки: если их нет, main() предложит поставить и подгрузит
try:
    import httpx
except ImportError:
    httpx = None
try:
    from PIL import Image, ImageDraw
except ImportError:
    Image = ImageDraw = None

VERSION = "1.4.14"           # по этой строке клиент сравнивает себя с версией на GitHub
AUTOSTART_DELAY = 30        # с: пауза перед стартом при автозапуске (--tray)
DEPS = (("httpx", "httpx==0.29.0"), ("pystray", "pystray==0.19.5"), ("PIL", "pillow==13.0.0"))
log = logging.getLogger("pcbackup")
IS_WIN = sys.platform == "win32"


# ======================================================================== настройки
# Настройки клиента: %USERPROFILE%\\.photocloud-backup\\config.json.
# Токен хранится зашифрованным средствами Windows (DPAPI): расшифровать его может
# только эта учётная запись на этом компьютере.
def app_dir() -> Path:
    """Настройки, журнал и служебные файлы. В Windows — %USERPROFILE%\\.photocloud-backup, а не %APPDATA%:
    Python из Microsoft Store (и venv на его основе) прячет записанное в %APPDATA% в свою песочницу,
    и в Проводнике этих файлов не видно. Настройки из старого места переносятся один раз."""
    if not IS_WIN:
        d = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "photocloud-backup"
        d.mkdir(parents=True, exist_ok=True)
        return d
    d = Path(os.environ.get("USERPROFILE") or Path.home()) / ".photocloud-backup"
    d.mkdir(parents=True, exist_ok=True)
    old = Path(os.environ.get("APPDATA") or Path.home()) / "photocloud-backup" / "config.json"
    if not (d / "config.json").exists() and old.exists():
        try:
            shutil.copyfile(old, d / "config.json")
        except OSError:
            pass
    return d


# ---------------------------------------------------------------- DPAPI

if IS_WIN:
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def _blob(data: bytes) -> _Blob:
        buf = ctypes.create_string_buffer(data, len(data))
        b = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
        b._buf = buf                      # буфер живёт, пока жив сам blob
        return b

    def _take(b: _Blob) -> bytes:
        out = ctypes.string_at(b.pbData, b.cbData)
        ctypes.windll.kernel32.LocalFree(b.pbData)
        return out

    _ENTROPY = b"photocloud-backup"

    def protect(data: bytes) -> bytes:
        out, src, ent = _Blob(), _blob(data), _blob(_ENTROPY)
        if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(src), "photocloud", ctypes.byref(ent),
                                                      None, None, 0x1, ctypes.byref(out)):   # UI_FORBIDDEN
            raise OSError("CryptProtectData")
        return _take(out)

    def unprotect(data: bytes) -> bytes:
        out, src, ent = _Blob(), _blob(data), _blob(_ENTROPY)
        if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(src), None, ctypes.byref(ent),
                                                        None, None, 0x1, ctypes.byref(out)):
            raise OSError("CryptUnprotectData")
        return _take(out)
else:                                      # для проверки на Linux: без шифрования
    def protect(data: bytes) -> bytes:
        return data

    def unprotect(data: bytes) -> bytes:
        return data


class Config:
    FIELDS = ("server", "root", "limit_mbps", "parallel", "paused", "wake_on_start", "autostart", "min_free_gb",
              "hide_on_autostart", "check_updates", "update_branch")

    def __init__(self, path: Path | None = None):
        self.path = path or app_dir() / "config.json"
        self.server = ""
        self.token = ""
        self.root = ""
        self.limit_mbps = 0.0
        self.parallel = PARALLEL_DEFAULT  # одновременных загрузок
        self.min_free_gb = 10.0           # меньше стольких ГБ свободно на диске — новые файлы не скачиваем
        self.paused = False
        self.wake_on_start = True
        self.autostart = True
        self.hide_on_autostart = True     # при автозапуске — только значок в трее, без окна
        self.check_updates = True         # искать новую версию клиента на GitHub
        self.update_branch = ""           # пусто — основная ветка (master)
        self._mu = threading.Lock()
        self.load()

    def load(self) -> None:
        self.load_error = ""
        if not self.path.exists():
            log.info("настройки: %s — файла нет, нужна настройка", self.path)
            return
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            self.load_error = f"{type(e).__name__}: {e}"
            log.error("настройки: %s не читается: %s", self.path, self.load_error)
            return
        for k in self.FIELDS:
            if k in d:
                setattr(self, k, d[k])
        enc = d.get("token_dpapi")
        if enc:
            try:
                self.token = unprotect(base64.b64decode(enc)).decode()
            except (OSError, ValueError) as e:
                self.token = ""               # другой пользователь/компьютер — токен надо ввести заново
                self.load_error = "токен не расшифровался (другая учётная запись Windows?)"
                log.error("настройки: токен не расшифровался: %s", e)
        log.info("настройки: %s — сервер %s, папка %s, токен %s", self.path, self.server or "—",
                 self.root or "—", "есть" if self.token else "нет")

    def save(self) -> None:
        with self._mu:
            d = {k: getattr(self, k) for k in self.FIELDS}
            try:
                if self.token:
                    d["token_dpapi"] = base64.b64encode(protect(self.token.encode())).decode()
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
                os.replace(tmp, self.path)
            except Exception:
                log.exception("настройки: не удалось сохранить %s", self.path)
                raise


# ======================================================================== Windows: автозапуск, один экземпляр
# Windows: автозапуск, один экземпляр, открыть папку.
RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "PhotocloudBackup"


def _pythonw() -> str:
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    return str(w if w.exists() else exe)


def set_autostart(on: bool, script: Path) -> None:
    """Запуск при входе в Windows — запись в реестре текущего пользователя (без прав админа)."""
    if not IS_WIN:
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, f'"{_pythonw()}" "{script}" --tray')
        else:
            try:
                winreg.DeleteValue(k, RUN_NAME)
            except FileNotFoundError:
                pass


def wait_pid(pid: int, timeout: float) -> None:
    """Дождаться завершения процесса pid (не дольше timeout секунд)."""
    import time
    if IS_WIN:
        import ctypes
        h = ctypes.windll.kernel32.OpenProcess(0x00100000, False, pid)        # SYNCHRONIZE
        if h:
            ctypes.windll.kernel32.WaitForSingleObject(h, int(timeout * 1000))
            ctypes.windll.kernel32.CloseHandle(h)
        return
    t = time.time()
    while time.time() - t < timeout:
        try:
            os.kill(pid, 0)
        except OSError:
            return
        time.sleep(0.2)


def open_folder(p: str) -> None:
    if IS_WIN:
        os.startfile(p)  # noqa: S606
    else:
        subprocess.Popen(["xdg-open", p])


class WindowsInstance:
    """Local, logon-scoped pipe. Only a four-byte 'show' command is accepted."""

    def __init__(self, on_show):
        import ctypes as c
        from ctypes import wintypes as w
        self.c, self.w = c, w
        self.k = c.WinDLL('kernel32', use_last_error=True)
        self.a = c.WinDLL('advapi32', use_last_error=True)
        self.stop = threading.Event()
        self.thread = None
        self.handle = self.mutex = None
        self.on_show = on_show
        class SA(c.Structure):
            _fields_ = [('length', w.DWORD), ('descriptor', c.c_void_p), ('inherit', w.BOOL)]
        class OVERLAPPED(c.Structure):
            _fields_ = [('Internal', c.c_size_t), ('InternalHigh', c.c_size_t),
                        ('Offset', w.DWORD), ('OffsetHigh', w.DWORD), ('hEvent', w.HANDLE)]
        class SID_ATTR(c.Structure):
            _fields_ = [('Sid', c.c_void_p), ('Attributes', w.DWORD)]
        class GROUPS(c.Structure):
            _fields_ = [('count', w.DWORD), ('groups', SID_ATTR * 1)]
        self.SA, self.OV = SA, OVERLAPPED
        signatures = {
            'GetCurrentProcess': (w.HANDLE, []),
            'CreateMutexW': (w.HANDLE, [c.c_void_p, w.BOOL, w.LPCWSTR]),
            'CloseHandle': (w.BOOL, [w.HANDLE]),
            'LocalFree': (c.c_void_p, [c.c_void_p]),
            'CreateNamedPipeW': (w.HANDLE, [w.LPCWSTR, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, w.DWORD, c.c_void_p]),
            'CreateFileW': (w.HANDLE, [w.LPCWSTR, w.DWORD, w.DWORD, c.c_void_p, w.DWORD, w.DWORD, w.HANDLE]),
            'CreateEventW': (w.HANDLE, [c.c_void_p, w.BOOL, w.BOOL, w.LPCWSTR]),
            'ConnectNamedPipe': (w.BOOL, [w.HANDLE, c.c_void_p]),
            'DisconnectNamedPipe': (w.BOOL, [w.HANDLE]),
            'ReadFile': (w.BOOL, [w.HANDLE, c.c_void_p, w.DWORD, c.c_void_p, c.c_void_p]),
            'WriteFile': (w.BOOL, [w.HANDLE, c.c_void_p, w.DWORD, c.c_void_p, c.c_void_p]),
            'WaitForSingleObject': (w.DWORD, [w.HANDLE, w.DWORD]),
            'GetOverlappedResult': (w.BOOL, [w.HANDLE, c.c_void_p, c.c_void_p, w.BOOL]),
            'CancelIoEx': (w.BOOL, [w.HANDLE, c.c_void_p]),
        }
        for name, (restype, args) in signatures.items():
            fn = getattr(self.k, name)
            fn.restype, fn.argtypes = restype, args
        for name, args in {
            'OpenProcessToken': [w.HANDLE, w.DWORD, c.c_void_p],
            'GetTokenInformation': [w.HANDLE, c.c_int, c.c_void_p, w.DWORD, c.c_void_p],
            'ConvertSidToStringSidW': [c.c_void_p, c.c_void_p],
            'ConvertStringSecurityDescriptorToSecurityDescriptorW': [w.LPCWSTR, w.DWORD, c.c_void_p, c.c_void_p],
        }.items():
            fn = getattr(self.a, name)
            fn.restype, fn.argtypes = w.BOOL, args
        token, size = w.HANDLE(), w.DWORD()
        if not self.a.OpenProcessToken(self.k.GetCurrentProcess(), 8, c.byref(token)):
            raise c.WinError(c.get_last_error())
        try:
            self.a.GetTokenInformation(token, 28, None, 0, c.byref(size))  # TokenLogonSid
            buf = c.create_string_buffer(size.value)
            if not self.a.GetTokenInformation(token, 28, buf, size, c.byref(size)):
                raise c.WinError(c.get_last_error())
            groups = c.cast(buf, c.POINTER(GROUPS)).contents
            if groups.count != 1:
                raise OSError('не удалось определить сеанс входа Windows')
            sid = w.LPWSTR()
            if not self.a.ConvertSidToStringSidW(groups.groups[0].Sid, c.byref(sid)):
                raise c.WinError(c.get_last_error())
            try:
                self.sid = sid.value
            finally:
                self.k.LocalFree(c.cast(sid, c.c_void_p))
        finally:
            self.k.CloseHandle(token)
        self.name = '\\\\.\\pipe\\PhotocloudBackup-' + self.sid

    def acquire(self):
        c, w, k = self.c, self.w, self.k
        # Keep the old mutex name during migration: never start beside an old TCP client.
        self.mutex = k.CreateMutexW(None, False, 'Local\\PhotocloudBackup')
        err = c.get_last_error()
        if not self.mutex:
            raise c.WinError(err)
        if err == 183:
            k.CloseHandle(self.mutex)
            self.mutex = None
            if not self.poke():
                raise OSError('Клиент уже запущен, но не отвечает через канал. Закрой прежнюю версию в трее и повтори запуск.')
            return False
        descriptor = c.c_void_p()
        try:
            # Protected DACL: this Windows logon only, no Everyone/anonymous access.
            if not self.a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
                    f'D:P(A;;GA;;;{self.sid})', 1, c.byref(descriptor), None):
                raise c.WinError(c.get_last_error())
            sa = self.SA(c.sizeof(self.SA), descriptor, False)
            self.handle = k.CreateNamedPipeW(self.name, 0x40080003, 0x0e, 1, 64, 64, 0, c.byref(sa))
            # DUPLEX | OVERLAPPED | FIRST_INSTANCE; MESSAGE | READMODE_MESSAGE | REJECT_REMOTE
            if self.handle == c.c_void_p(-1).value:
                self.handle = None
                raise c.WinError(c.get_last_error())
            self.thread = threading.Thread(target=self.serve, name='instance-pipe', daemon=True)
            self.thread.start()
            return True
        except BaseException:
            self.close()
            raise
        finally:
            if descriptor:
                k.LocalFree(descriptor)

    def poke(self):
        c, w, k = self.c, self.w, self.k
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            h = k.CreateFileW(self.name, 0xC0000000, 0, None, 3, 0x40100000, None)
            # SECURITY_SQOS_PRESENT | SECURITY_ANONYMOUS: server cannot impersonate caller.
            if h != c.c_void_p(-1).value:
                try:
                    self.io(handle=h, write=b'show')
                    if self.io(handle=h) != b'ok':
                        return False
                    self.io(handle=h, write=b'done')
                    return True
                except OSError:
                    return False
                finally:
                    k.CloseHandle(h)
            if c.get_last_error() not in (2, 231):
                return False
            time.sleep(.05)
        return False

    def io(self, connect=False, handle=None, write=None):
        c, w, k = self.c, self.w, self.k
        handle = self.handle if handle is None else handle
        ov = self.OV()
        ov.hEvent = k.CreateEventW(None, True, False, None)
        if not ov.hEvent:
            raise c.WinError(c.get_last_error())
        n, buf = w.DWORD(), c.create_string_buffer(16)
        pending = False
        try:
            if connect:
                ok = k.ConnectNamedPipe(handle, c.byref(ov))
            elif write is not None:
                ok = k.WriteFile(handle, write, len(write), c.byref(n), c.byref(ov))
            else:
                ok = k.ReadFile(handle, buf, 16, c.byref(n), c.byref(ov))
            if not ok:
                err = c.get_last_error()
                if connect and err in (535, 232):
                    return b''
                if err != 997:
                    raise c.WinError(err)
                pending = True
                deadline = time.monotonic() + 2 if not connect else float('inf')
                while k.WaitForSingleObject(ov.hEvent, 100) == 258:
                    if self.stop.is_set() or time.monotonic() >= deadline:
                        raise TimeoutError('ожидание команды канала прервано')
                if not k.GetOverlappedResult(handle, c.byref(ov), c.byref(n), False):
                    raise c.WinError(c.get_last_error())
                pending = False
            return buf.raw[:n.value]
        finally:
            if pending:
                k.CancelIoEx(handle, c.byref(ov))
                k.GetOverlappedResult(handle, c.byref(ov), c.byref(n), True)
            k.CloseHandle(ov.hEvent)

    def serve(self):
        while not self.stop.is_set():
            try:
                self.io(connect=True)
                if self.io() == b'show' and not self.stop.is_set():
                    self.on_show()
                    self.io(write=b'ok')
                    self.io()  # client consumed acknowledgement; bounded wait before disconnect
            except (OSError, TimeoutError):
                pass
            finally:
                self.k.DisconnectNamedPipe(self.handle)

    def close(self):
        self.stop.set()
        if self.thread:
            self.thread.join()  # overlapped waits check stop every 100 ms
            self.thread = None
        if self.handle:
            self.k.CloseHandle(self.handle)
            self.handle = None
        if self.mutex:
            self.k.CloseHandle(self.mutex)
            self.mutex = None


class SingleInstance:
    """Второй запуск не создаёт второй клиент, а показывает окно первого.
    Windows: именованный канал текущего сеанса. На остальных ОС — локальный TCP."""

    def __init__(self, folder: Path, on_show):
        self.port_file = folder / "instance.port"
        self.on_show = on_show
        self.sock: socket.socket | None = None
        self._win = WindowsInstance(on_show) if IS_WIN else None

    def close(self):
        if self._win:
            self._win.close()
        if self.sock:
            self.sock.close()

    def acquire(self) -> bool:
        if self._win:
            acquired = self._win.acquire()
            if acquired:
                try:
                    self.port_file.unlink(missing_ok=True)
                except OSError:
                    log.warning("не удалось убрать старый instance.port")
            return acquired
        if self._poke():
            return False
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        s.listen(2)
        self.sock = s
        self.port_file.write_text(str(s.getsockname()[1]))
        threading.Thread(target=self._serve, name="instance", daemon=True).start()
        return True

    def _poke(self) -> bool:
        try:
            port = int(self.port_file.read_text())
            with socket.create_connection(("127.0.0.1", port), timeout=2) as c:
                c.sendall(b"show")
            return True
        except (OSError, ValueError):
            return False

    def _serve(self) -> None:
        while True:
            try:
                c, _ = self.sock.accept()
            except OSError:
                return
            with c:
                c.settimeout(2)
                try:
                    if c.recv(16) == b"show":
                        self.on_show()
                except OSError:
                    pass

winutil = SimpleNamespace(set_autostart=set_autostart, open_folder=open_folder, wait_pid=wait_pid,
                          SingleInstance=SingleInstance)


# ======================================================================== движок бэкапа
# Движок бэкапа: сверка с сервером photocloud и копирование оригиналов.
#
# Без интерфейса — окно и значок в трее только читают состояние (Engine.snapshot())
# и вызывают методы управления (pause/resume/sync_now/wake_now/confirm_delete).
#
# Папка бэкапа:
#     Архив\\…        — копия архива один в один (пути и даты изменения как на ПК)
#     Версии\\…       — прежние варианты изменённых файлов, хранятся всегда
#     Удалённые\\…    — файлы, которых больше нет на ПК, хранятся всегда
#     .photocloud-backup\\state.db, tmp\\ — своя база и недокачанные файлы

ARCHIVE, VERSIONS, DELETED, META = "Архив", "Версии", "Удалённые", ".photocloud-backup"
CHUNK = 256 * 1024
PASS_MAX = 15 * 60          # с: проход не дольше — потом свежий список (досчитались новые хеши)
IDLE_EVERY = 10             # с: всё скопировано — спрашивать сервер о новом так часто
PC_OFF_EVERY = 10           # с: ПК выключен — проверять так часто
DISK_EVERY = 10             # с: мало места — так часто смотреть, не освободилось ли
VERIFY_EVERY = 30 * 86400   # с: проверка копий (пересчёт хешей скопированного) — раз в 30 дней
VERIFY_SLICE = 20           # с: проверять кусками, между ними — обычный опрос сервера
REPORT_EVERY = 5 * 60       # с: отчёт серверу, если состояние не меняется
PARALLEL_DEFAULT, PARALLEL_MAX = 3, 6   # одновременных загрузок: по умолчанию и максимум
STALL_LIMIT = 30            # с: данные файла не приходят столько — рвём соединение и докачиваем заново
REPORT_COPYING = 5          # с: а во время копирования — так часто (админка видит ход в реальном времени)
DELETE_SUSPICIOUS = (100, 0.05)   # больше стольких И больше такой доли — ждём подтверждения


class Stop(Exception):
    """Пауза, выход или смена настроек — текущую загрузку прерываем, недокачанное остаётся."""


class PcOff(Exception):
    pass


class Gone(Exception):
    """Файла уже нет на ПК: список на сервере ещё старый, сервер его сейчас обновляет."""


class DiskFull(Exception):
    def __init__(self, free: int, keep: int, need: int):
        super().__init__(f"свободно {human(free)}, порог {human(keep)}")
        self.free, self.keep, self.need = free, keep, need


class AuthError(Exception):
    pass


def lp(p: Path) -> str:
    """Windows: длинные пути (> 260 символов) — через префикс \\\\?\\."""
    s = str(p)
    if IS_WIN and not s.startswith("\\\\?\\"):
        s = os.path.abspath(s)
        s = "\\\\?\\UNC\\" + s[2:] if s.startswith("\\\\") else "\\\\?\\" + s
    return s


def safe_rel(rel: str) -> list[str]:
    """Путь с сервера -> части пути. Никаких «..», дисков и абсолютных путей."""
    parts = rel.split("/")
    bad = '<>:"\\|?*'
    if not rel or len(rel) > 2000 or any(not x or x in (".", "..") or any(c in x for c in bad)
                                         or any(ord(c) < 32 for c in x) for x in parts):
        raise ValueError(f"недопустимый путь: {rel!r}")
    return parts


def stamp(ts: float | None = None) -> str:
    return datetime.datetime.fromtimestamp(ts or time.time()).strftime("%Y-%m-%d %H-%M-%S")


def parallel_of(cfg) -> int:
    """Одновременных загрузок из настроек: 1…PARALLEL_MAX (что-то не то в config.json — по умолчанию)."""
    try:
        return max(1, min(PARALLEL_MAX, int(getattr(cfg, "parallel", PARALLEL_DEFAULT))))
    except (TypeError, ValueError):
        return PARALLEL_DEFAULT


def plural(n: int, one: str, few: str, many: str) -> str:
    m10, m100 = n % 10, n % 100
    return one if m10 == 1 and m100 != 11 else few if 2 <= m10 <= 4 and not 12 <= m100 <= 14 else many


def bitrate(n: float) -> str:
    bits = max(0, n) * 8
    mb = bits >= 1_000_000
    value = bits / (1_000_000 if mb else 1_000)
    return f"{value:.1f}".rstrip("0").rstrip(".").replace(".", ",") + (" Мбит/с" if mb else " кбит/с")


def human(n: float) -> str:
    for unit, k in (("ТБ", 10**12), ("ГБ", 10**9), ("МБ", 10**6), ("КБ", 10**3)):
        if n >= k:
            return f"{n / k:.1f} {unit}".replace(".", ",")
    return f"{int(n)} Б"


class State:
    """Своя база в папке бэкапа: что уже лежит в Архиве и журнал событий."""

    def __init__(self, root: Path):
        d = root / META
        os.makedirs(lp(d / "tmp"), exist_ok=True)
        if IS_WIN:
            import ctypes
            ctypes.windll.kernel32.SetFileAttributesW(lp(d), 0x2)      # скрытая папка
        self.path = d / "state.db"
        self.con = sqlite3.connect(lp(self.path), check_same_thread=False, isolation_level=None, timeout=10)
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA synchronous=FULL")
        self.con.execute("""CREATE TABLE IF NOT EXISTS files (
            path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime INTEGER NOT NULL,
            sha TEXT NOT NULL, copied REAL NOT NULL) WITHOUT ROWID""")
        self.con.execute("""CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY, ts REAL NOT NULL, kind TEXT NOT NULL, path TEXT NOT NULL, detail TEXT NOT NULL)""")
        self.con.execute("""CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL) WITHOUT ROWID""")
        cols = {r[1] for r in self.con.execute("PRAGMA table_info(files)")}
        if "verified" not in cols:            # когда копию последний раз сверяли с хешем (клиент 1.2+)
            self.con.execute("ALTER TABLE files ADD COLUMN verified REAL NOT NULL DEFAULT 0")
            self.con.execute("UPDATE files SET verified = copied")
        self.con.execute("CREATE TABLE IF NOT EXISTS pending_files(path TEXT PRIMARY KEY)")
        self.mu = threading.Lock()

    def pending(self):
        with self.mu:
            return [p for (p,) in self.con.execute("SELECT path FROM pending_files")]

    def journal(self, paths, done=False):
        sql = "DELETE FROM pending_files WHERE path=?" if done else "INSERT OR IGNORE INTO pending_files VALUES(?)"
        with self.mu, self.con:
            self.con.execute("BEGIN")
            self.con.executemany(sql, [(p,) for p in paths])

    def get(self, path: str) -> tuple[int, int, str] | None:
        with self.mu:
            r = self.con.execute("SELECT size, mtime, sha FROM files WHERE path = ?", (path,)).fetchone()
        return tuple(r) if r else None

    def files(self) -> dict[str, tuple[int, int, str]]:
        with self.mu:
            return {p: (s, m, h) for p, s, m, h in self.con.execute("SELECT path, size, mtime, sha FROM files")}

    _PUT = "INSERT OR REPLACE INTO files(path, size, mtime, sha, copied, verified) VALUES(?, ?, ?, ?, ?, ?)"

    def put(self, path: str, size: int, mtime: int, sha: str) -> None:
        now = time.time()                       # только что скачан и сверен — он же проверен
        with self.mu:
            self.con.execute(self._PUT, (path, size, mtime, sha, now, now))

    def put_many(self, rows) -> None:
        """rows: (path, size, mtime, sha, ts)"""
        with self.mu, self.con:
            self.con.execute("BEGIN")
            self.con.executemany(self._PUT, [(*r, r[4]) for r in rows])
            self.con.execute("COMMIT")

    def unverified(self, since: float, limit: int) -> list[tuple[str, int, str]]:
        with self.mu:
            return list(self.con.execute("SELECT path, size, sha FROM files WHERE verified < ? LIMIT ?", (since, limit)))

    def count_unverified(self, since: float) -> tuple[int, int]:
        """(файлов, байт) ещё не проверенных в этом цикле."""
        with self.mu:
            n, b = self.con.execute("SELECT count(*), coalesce(sum(size), 0) FROM files WHERE verified < ?",
                                    (since,)).fetchone()
        return n, b

    def set_verified(self, path: str, ts: float) -> None:
        with self.mu:
            self.con.execute("UPDATE files SET verified = ? WHERE path = ?", (ts, path))

    def kv_get(self, key: str) -> str | None:
        with self.mu:
            r = self.con.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return r[0] if r else None

    def kv_set(self, key: str, value) -> None:
        with self.mu:
            if value is None:
                self.con.execute("DELETE FROM kv WHERE key = ?", (key,))
            else:
                self.con.execute("INSERT OR REPLACE INTO kv(key, value) VALUES(?, ?)", (key, str(value)))

    def drop(self, path: str) -> None:
        with self.mu:
            self.con.execute("DELETE FROM files WHERE path = ?", (path,))

    def event(self, kind: str, path: str, detail: str = "") -> None:
        with self.mu:
            self.con.execute("INSERT INTO events(ts, kind, path, detail) VALUES(?, ?, ?, ?)",
                             (time.time(), kind, path, detail))

    def events(self, n: int = 300) -> list[tuple]:
        with self.mu:
            return list(self.con.execute("SELECT ts, kind, path, detail FROM events ORDER BY id DESC LIMIT ?", (n,)))

    def close(self) -> None:
        with self.mu:
            self.con.close()


class Api:
    def __init__(self, server: str, token: str):
        self.base = server.rstrip("/")
        self.c = httpx.Client(headers={"authorization": f"Bearer {token}",
                                       "user-agent": f"photocloud-backup/{VERSION}"},
                              timeout=httpx.Timeout(60, connect=15), follow_redirects=False)

    def _check(self, r: httpx.Response) -> httpx.Response:
        if r.status_code == 401:
            raise AuthError("сервер не принял токен")
        if r.status_code == 429:
            raise AuthError(f"сервер временно заблокировал адрес (подождите {r.headers.get('retry-after', '?')} с)")
        if r.status_code == 503:
            raise PcOff()
        r.raise_for_status()
        return r

    def status(self) -> dict:
        return self._check(self.c.get(self.base + "/api/backup/status")).json()

    def wake(self) -> dict:
        r = self.c.post(self.base + "/api/backup/wake")
        if r.status_code == 403:
            raise AuthError("этому пользователю нельзя включать компьютер")
        return self._check(r).json()

    def manifest(self, etag: str | None):
        h = {"accept-encoding": "gzip"}
        if etag:
            h["if-none-match"] = etag
        r = self.c.get(self.base + "/api/backup/manifest", params={"damaged": 1}, headers=h)
        if r.status_code == 304:
            return None, etag
        self._check(r)
        return r.json(), r.headers.get("etag")

    _report_warned = 0.0

    # восстановление испорченных на ПК файлов (сервер 1.7+)
    def restore_list(self) -> dict:
        return self._check(self.c.get(self.base + "/api/backup/restore")).json()

    def restore_put(self, rel: str, offset: int, data: bytes) -> tuple[int, dict]:
        r = self.c.put(f"{self.base}/api/backup/restore?path={quote(rel, safe='')}&offset={offset}", content=data,
                       headers={"content-type": "application/octet-stream"}, timeout=httpx.Timeout(300, connect=15))
        if r.status_code in (401, 429):
            self._check(r)
        try:
            body = r.json()
        except ValueError:
            body = {}
        return r.status_code, body

    def restore_nosource(self, rel: str) -> None:
        self._check(self.c.post(f"{self.base}/api/backup/restore/nosource?path={quote(rel, safe='')}"))

    def report(self, rep: dict) -> None:
        """Отчёт серверу. Неудача не мешает копированию, но пишется в журнал (не чаще раза в минуту)."""
        try:
            r = self.c.post(self.base + "/api/backup/report", json=rep, timeout=20)
            err = "" if r.status_code < 400 else f"HTTP {r.status_code}"
        except httpx.HTTPError as e:
            err = type(e).__name__
        if err and time.monotonic() - self._report_warned > 60:
            self._report_warned = time.monotonic()
            log.warning("отчёт серверу не ушёл: %s", err)

    def stream(self, rel: str, start: int):
        h = {"accept-encoding": "identity"}
        if start:
            h["range"] = f"bytes={start}-"
        # z=1 — сжатие блоками (сервер 1.6+); старый сервер параметр не знает и отдаёт файл как есть по Range
        return self.c.stream("GET", f"{self.base}/api/backup/file?path={quote(rel, safe='')}&z=1&start={start}", headers=h,
                             timeout=httpx.Timeout(STALL_LIMIT, connect=15))

    def close(self) -> None:
        self.c.close()


class Throttle:
    """Ограничение скорости: limit() -> байт/с (0 — без ограничения). Один на все параллельные
    загрузки: лимит — на всех вместе. Каждый кусок получает своё «окно» во времени сразу за
    предыдущим (чей бы он ни был); новый лимит действует со следующего куска."""

    BURST = 0.5                                # с: после простоя — не больше полсекунды «вперёд»

    def __init__(self, limit):
        self.limit = limit
        self.next = 0.0
        self.mu = threading.Lock()

    def wait(self, n: int, stop: threading.Event) -> None:
        rate = self.limit()
        if not rate:
            return
        with self.mu:
            now = time.monotonic()
            self.next = max(self.next, now - self.BURST) + n / rate
            delay = self.next - now
        while delay > 0 and not stop.is_set():
            time.sleep(min(delay, 0.2))
            delay -= 0.2


class Engine(threading.Thread):
    def __init__(self, cfg):
        super().__init__(name="engine", daemon=True)
        self.cfg = cfg                          # объект с полями server, token, root, limit_mbps, paused, wake_on_start
        self.ev = threading.Event()             # разбудить цикл (кнопки, смена настроек)
        self.halt = threading.Event()           # прервать текущую работу
        self.quit = False
        self._want_sync = self._want_wake = self._confirm = self._want_verify = False
        self._reload = True
        self.mu = threading.Lock()
        self.log = collections.deque(maxlen=300)
        self.st = dict(state="setup", text="Укажите сервер, токен и папку в настройках", detail="",
                       files=0, bytes=0, have_files=0, have_bytes=0, left_files=0, left_bytes=0,
                       waiting_hash=0, current="", cur_done=0, cur_size=0, active=0, active_done=0,
                       speed=0.0, errors=0,
                       pending_delete=0, copied=0, copied_bytes=0, last_ok=0.0, server="",
                       wire_bytes=0, raw_bytes=0, stall=0,
                       verifying=False, verify_done=0, verify_total=0, verify_bad=0, verify_last=0.0,
                       verify_bytes=0, verify_bytes_total=0, verify_cur="", verify_cur_done=0, verify_cur_size=0,
                       verify_next=0.0)
        self.api: Api | None = None
        self._restore_n = 0
        self._restore_failed: dict[str, float] = {}   # путь -> когда не получилось (повтор не чаще раза в 10 мин)
        self._rep_mu = threading.Lock()         # отчёт шлют и цикл копирования, и «пульс»
        self._fmu = threading.Lock()            # перенос/замена файла в Архиве — копирование и проверка копий
        self._vmu = threading.Lock()            # проверка копий идёт в одном месте за раз
        self._vthread: threading.Thread | None = None
        self._last_data = time.monotonic()      # когда последний раз пришли данные файла
        self._active: dict[str, list[int]] = {}  # качается сейчас: путь -> [скачано, размер]
        self._dl_abort = threading.Event()      # прервать параллельные загрузки (остальные упёрлись в диск, токен…)
        self._thr = Throttle(lambda: int(max(0.0, float(self.cfg.limit_mbps or 0)) * 125_000))
        self.db: State | None = None
        self.root: Path | None = None
        self._woke = False
        self._speed_t, self._speed_b = time.monotonic(), 0
        self._last_report = 0.0
        self._reported = ""                    # состояние из последнего отчёта
        self._force_local = False              # обойти папку бэкапа (вместе с проверкой хешей)
        self._force_list = False               # обойти папку по «Получить список файлов»
        self._idle = False                     # прошлый проход всё сделал — ждём новое
        self._manifest = None
        self._etag = None

    # ------------------------------------------------------------ управление (из интерфейса)

    def snapshot(self) -> dict:
        with self.mu:
            d = dict(self.st)
        d["paused"] = self.cfg.paused
        d["log"] = list(self.log)
        return d

    def pause(self) -> None:
        self.cfg.paused = True
        self.cfg.save()
        self.halt.set()
        self.ev.set()

    def resume(self) -> None:
        self.cfg.paused = False
        self.cfg.save()
        if self.st["verifying"] and self.db and not (self._vthread and self._vthread.is_alive()):
            self._vthread = threading.Thread(target=self._verify_bg, name="verify", daemon=True)
            self._vthread.start()                  # прерванная паузой проверка хешей — продолжить сразу
        self.ev.set()

    def sync_now(self) -> None:
        """Свежий список с сервера — сразу, а если идёт копирование — после текущего файла (папку не обходит)."""
        self._want_sync = True
        self._force_list = True                # и обойти папку бэкапа (хеши — только у файлов не из базы)
        self._note("«Получить список файлов»: беру свежий список с сервера и сверяю папку бэкапа")
        self.ev.set()

    def wake_now(self) -> None:
        self._want_wake = True
        self.ev.set()

    def verify_now(self) -> None:
        """Проверка копий — сразу, отдельным потоком: копированию не мешает (читает только свой диск).
        Вместе с ней — обход папки бэкапа (пропавшие и посторонние файлы)."""
        self._want_verify = True
        self._force_local = True
        if self.cfg.paused:
            self._note("«Проверить хеши»: сейчас пауза — проверка начнётся после «Продолжить»")
        elif self.st["verifying"]:
            self._note("«Проверить хеши»: проверка уже идёт")
        else:
            self._note("«Проверить хеши»: начинаю — обход папки бэкапа и пересчёт хешей копий")
        if self.db and not (self._vthread and self._vthread.is_alive()):
            self._vthread = threading.Thread(target=self._verify_bg, name="verify", daemon=True)
            self._vthread.start()
        self.ev.set()

    def _verify_bg(self) -> None:
        try:
            while not (self.quit or self._reload or self.cfg.paused):
                if not self._verify_slice(bg=True):
                    return
        except Exception:  # noqa: BLE001
            log.exception("проверка копий")

    def confirm_delete(self) -> None:
        self._confirm = True
        self.ev.set()

    def reconfigure(self) -> None:
        self._reload = True
        self.halt.set()
        self.ev.set()

    def shutdown(self) -> None:
        self.quit = True
        self.halt.set()
        self.ev.set()

    # ------------------------------------------------------------ состояние

    def _set(self, **kw) -> None:
        with self.mu:
            self.st.update(kw)

    def _inc(self, **kw) -> None:
        """Счётчики: их увеличивают и параллельные загрузки — под замком."""
        with self.mu:
            for k, v in kw.items():
                self.st[k] += v

    def _publish_active(self) -> None:
        """В окне и в админке — самый большой из качающихся файлов (его ход интереснее всего),
        число параллельных загрузок и сколько скачано у всех вместе. Под self.mu."""
        a = self._active
        if not a:
            self.st.update(current="", cur_done=0, cur_size=0, active=0, active_done=0)
            return
        rel = max(a, key=lambda k: a[k][1])
        self.st.update(current=rel, cur_done=a[rel][0], cur_size=a[rel][1], active=len(a),
                       active_done=sum(v[0] for v in a.values()))

    def _note(self, text: str, kind: str = "info", path: str = "") -> None:
        log.info("%s %s", text, path)
        self.log.appendleft((time.time(), kind, text, path))

    def _sleep(self, sec: float) -> None:
        self.ev.wait(sec)
        self.ev.clear()

    # ------------------------------------------------------------ главный цикл

    def _heartbeat(self) -> None:
        """Отдельный поток: пока идёт копирование, отчёт уходит раз в 5 с, даже если данные
        файла не приходят (ПК подвис) — тогда в отчёте видно, сколько секунд ждём."""
        while not self.quit:
            time.sleep(1)
            copying = self.st["state"] == "copying"
            if not (copying or self.st["verifying"]) or self.cfg.paused:
                continue
            if copying:
                stall = int(time.monotonic() - self._last_data) if self.st["current"] else 0
                self._set(stall=stall if stall >= 5 else 0)
            # и во время проверки копий: большой файл считается дольше минуты, а админка
            # показывает ход проверки только по свежему отчёту
            if time.monotonic() - self._last_report > REPORT_COPYING:
                try:
                    self._report(self.st["state"])
                except Exception:  # noqa: BLE001
                    pass

    def run(self) -> None:
        threading.Thread(target=self._heartbeat, name="heartbeat", daemon=True).start()
        while not self.quit:
            try:
                self._loop_once()
            except Stop:
                pass
            except DiskFull as e:
                self._disk_full(e)
            except AuthError as e:
                self._set(state="error", text=str(e), detail="Проверьте токен в настройках")
                self._note(str(e), "error")
                self._sleep(3600)            # не долбим сервер: каждая ошибка токена — шаг к блокировке IP
            except httpx.HTTPError as e:
                self._set(state="error", text="Нет связи с сервером", detail=type(e).__name__)
                self._sleep(60)
            except Exception as e:  # noqa: BLE001
                log.exception("ошибка")
                self._set(state="error", text="Ошибка", detail=f"{type(e).__name__}: {e}"[:200])
                self._note(f"ошибка: {type(e).__name__}: {e}", "error")
                self._sleep(120)
        self._close()

    def _disk_full(self, e: "DiskFull") -> None:
        """Места мало: раз в 10 с смотрим диск (без запросов к серверу). Как только места хватает
        на файл, который не влез, или поменяли порог в настройках — продолжаем."""
        self._note(f"мало места на диске ({e}) — новые файлы не скачиваю", "error")
        self._report("disk_full", f"мало места: {e}")
        self._want_sync = False                   # «Получить список файлов» — заново проверить и место тоже
        while not (self.quit or self._reload or self.cfg.paused or self._want_sync):
            keep = int(max(0.0, float(self.cfg.min_free_gb or 0)) * 2**30)
            try:
                free = shutil.disk_usage(str(self.root)).free
            except OSError:
                free = 0
            if free - e.need >= keep:
                self._note(f"место освободилось ({human(free)}) — продолжаю")
                return
            self._set(state="disk_full", text="Мало места на диске", current="", speed=0.0,
                      detail=f"Свободно {human(free)}, а оставлять нужно {human(keep)}. Новые файлы не "
                             f"скачиваются — освободите место или уменьшите порог в настройках.")
            self._sleep(DISK_EVERY)

    def _close(self) -> None:
        if self.api:
            self.api.close()
            self.api = None
        if self.db:
            self.db.close()
            self.db = None

    def _open(self) -> bool:
        self._reload = False
        self.halt.clear()
        self._close()
        c = self.cfg
        if not (c.server and c.token and c.root):
            self._set(state="setup", text="Укажите сервер, токен и папку в настройках", detail="")
            return False
        self.root = Path(c.root)
        os.makedirs(lp(self.root / ARCHIVE), exist_ok=True)
        self.db = State(self.root)
        self.api = Api(c.server, c.token)
        self._manifest, self._etag, self._woke = None, None, False
        if not self.db.files() and any(os.scandir(lp(self.root / ARCHIVE))):
            self.db.kv_set("rebuild_pending", 1)       # пересчёт уже скопированного — в цикле, с паузой
        return True

    def _recover_pending(self):
        with self._fmu:
            for path in self.db.pending():
                file = self._arch(path)
                try:
                    st_file = os.stat(lp(file))
                    digest = self._sha(file)
                except FileNotFoundError:
                    self.db.drop(path)
                else:
                    self.db.put(path, st_file.st_size, int(st_file.st_mtime), digest)
                self.db.journal([path], done=True)
                self._idle = False

    def _loop_once(self) -> None:
        if self._reload and not self._open():
            self._sleep(3600)
            return
        if self.cfg.paused:
            self._set(state="paused", text="Пауза", detail="Копирование остановлено, интернет не используется",
                      current="", speed=0.0)
            self._report("paused")
            self.halt.clear()
            self._sleep(3600)
            return
        self.halt.clear()
        if self.db.kv_get("rebuild_pending"):
            self._rebuild_db()
            self.db.kv_set("rebuild_pending", None)
        self._recover_pending()
        st = self.api.status()
        self._set(server=st.get("server", ""))
        self._restore_n = int(st.get("restore") or 0)          # файлы на ПК, которые просят восстановить
        if st["pc"] != "up" and self._want_wake:
            self._wake(st)
            return
        if self._want_wake and st["pc"] == "up":
            self._note("«Разбудить ПК»: компьютер уже включён")
        self._want_wake = False
        online = st["pc"] == "up"
        if online:
            self._woke = True
        self._needs_pc = False
        if self._pass(online):
            if self._needs_pc and self.cfg.wake_on_start and not self._woke:
                self._wake(st)
                return
            # всё скопировано — в свободное время проверяем уже скопированное (кусками по 20 с)
            more = self._verify_slice() if self.st["state"] in ("done", "waiting", "pc_off", "confirm") else False
            self._sleep(0 if (more or self._want_sync) else IDLE_EVERY)
        self._want_sync = False

    def _wake(self, st: dict) -> None:
        self._woke, self._want_wake = True, False
        if not st.get("can_wake"):
            self._note("этому пользователю нельзя включать компьютер — жду, пока его включат", "warn")
            return
        try:
            self.api.wake()
            self._note("разбудил компьютер")
            self._set(state="pc_off", text="Компьютер просыпается…", detail="")
        except AuthError as e:
            self._note(str(e), "warn")
        except httpx.HTTPStatusError as e:
            self._note(f"не удалось разбудить компьютер (HTTP {e.response.status_code})", "warn")
        self._sleep(10)

    # ------------------------------------------------------------ проход

    def _pass(self, online=True) -> bool:
        """True — всё, что можно, сделано (дальше ждём новое); False — сразу следующий проход
        (прервали по времени, выключился ПК, обрыв связи)."""
        m, etag = self.api.manifest(self._etag)
        # обход папки бэкапа долгий: только вместе с проверкой хешей (раз в месяц и по кнопке «Проверить хеши»)
        # «Получить список файлов» — тоже обход: копии из базы — по размеру, файлы не из базы — по хешу
        do_local = self._force_local or self._force_list
        # короткий путь «ничего не поменялось» — только если и состояние уже итоговое: после паузы,
        # выключения ПК или ошибки проходим полностью, иначе в окне так и висело бы «Пауза»
        if m is None and self._idle and not do_local and not self._restore_n \
                and self.st["state"] in ("done", "waiting", "confirm"):
            # на сервере ничего не поменялось, у нас всё скопировано — проверять нечего
            self._set(detail=f"Проверено в {time.strftime('%H:%M:%S')}. Новое проверяется каждые {IDLE_EVERY} с.")
            self._report(self.st["state"])
            return True
        if m is not None:
            self._manifest, self._etag = m, etag
        m = self._manifest
        self._idle = False
        if not m.get("index_version"):
            self._needs_pc = not online
            self._set(state="waiting", text="Жду индекс сервера", detail="")
            return True
        bad = set(m.get("damaged") or ())                # испорчены на сервере — их не качаем
        # путь -> [путь, размер, mtime, дата, sha, испорчен]
        files = {f[0]: [*f[:5], int(f[0] in bad)] for f in m["files"]}
        if do_local:
            self._force_local = self._force_list = False
            self._set(detail="Сверяю папку бэкапа…")
            local, extras = self._verify_local(self.db.files(), files)
        else:
            local, extras = self.db.files(), []          # в остальное время — по своей базе, без обхода папки
        plan = self._plan(files, local, m.get("complete", False), set(m.get("confirmed_deleted", ())))
        moves, copies, downloads, deletes, waiting = plan
        deletes = deletes + [p for p in extras if p not in set(deletes)]   # посторонние файлы в Архиве — тоже прочь
        total_bytes = sum(f[1] for f in files.values())
        left_bytes = sum(files[p][1] for p in downloads)
        self._set(files=len(files), bytes=total_bytes, waiting_hash=waiting,
                  left_files=len(downloads) + waiting, left_bytes=left_bytes + sum(f[1] for f in files.values() if not f[4]),
                  # переносы/копии рядом — секунды; испорченных на сервере у нас нет и скачать их нельзя
                  have_files=len(files) - len(downloads) - waiting - len(self._damaged_skip),
                  have_bytes=total_bytes - left_bytes - sum(f[1] for f in files.values() if not f[4])
                  - sum(files[p][1] for p in self._damaged_skip))

        for src, dst in moves:
            if self._halted():
                raise Stop()
            with self._fmu:
                self.db.journal([src, dst])
                self._move(src, files[dst])
                self.db.journal([src, dst], done=True)
        for src, dst in copies:
            if self._halted():
                raise Stop()
            with self._fmu:
                self.db.journal([dst])
                self._copy_local(src, files[dst])
                self.db.journal([dst], done=True)
        if not m.get("complete"):
            confirmed = set(m.get("confirmed_deleted", ()))
            deletes = [p for p in deletes if p in confirmed]
        self._deletes(deletes, local, complete=True)
        if not online and (downloads or waiting or self._restore_n):
            self._needs_pc = True
            if not self.st.get("pending_delete"):
                self._set(state="pc_off", text="Компьютер выключен",
                          detail="Локальная сверка завершена. Для оставшихся операций нужен ПК.", current="", speed=0.0)
            self._report(self.st["state"])
            return True

        t0 = time.monotonic()
        downloads.sort(key=lambda p: files[p][3], reverse=True)      # сначала новые снимки
        left_files, left_b = len(downloads) + waiting, left_bytes + sum(f[1] for f in files.values() if not f[4])
        if downloads and not self._download_all(downloads, files, t0, left_files, left_b):
            return False
        self._set(current="", speed=0.0, last_ok=time.time())
        if self._restore_n:
            self._restore()
        if self._damaged_skip:
            log.info("испорчены на сервере, не скачиваю: %d", len(self._damaged_skip))
        if waiting:
            self._set(state="waiting", text="Жду хеши с сервера",
                      detail=f"Сервер ещё считает контрольные суммы: {waiting} файлов")
        elif self.st.get("pending_delete"):         # скопировали, что могли, — снова ждём «Подтвердить»
            self._set(state="confirm", text=self._confirm_text(self.st["pending_delete"]),
                      detail=f"Нажмите «Подтвердить», чтобы убрать их в «{DELETED}»")
        else:
            skip = len(self._damaged_skip)
            self._set(state="done", text="Всё скопировано",
                      detail=(f"Не скопировано {skip} {plural(skip, 'файл', 'файла', 'файлов')}: испорчены на сервере, "
                              f"скопирую после восстановления. " if skip else "")
                      + f"Проверено в {time.strftime('%H:%M:%S')}. Новое проверяется каждые {IDLE_EVERY} с.")
        self._report(self.st["state"])
        self._idle = not waiting and not self.st.get("pending_delete")
        return True                              # подождать IDLE_EVERY (и когда ждём хеши — тоже)

    def _download_all(self, downloads: list[str], files: dict, t0: float, left_files: int, left_b: int) -> bool:
        """Скачать файлы, по нескольку одновременно (настройка «Одновременных загрузок»). Узкое место —
        не канал, а задержки на каждый файл (запрос, чтение с ПК по сети, хеш), поэтому параллельно
        выходит быстрее, особенно на фото по несколько мегабайт. Лимит скорости — на всех вместе.
        True — список пройден; False — нужен новый проход (ПК выключился, обрыв, «Получить список»…)."""
        queue_ = collections.deque(downloads)               # уже по порядку: сначала новые снимки
        running: dict = {}                                  # future -> путь
        busy_sha: set[str] = set()                          # одинаковые файлы — не одновременно (общий .part)
        fatal: BaseException | None = None                  # Stop / AuthError / DiskFull — наверх после всех
        again = False                                       # закончить текущие и начать новый проход
        hold = False                                        # места мало: новые — только когда текущие докачаются
        gone = 0
        pool = concurrent.futures.ThreadPoolExecutor(max_workers=PARALLEL_MAX, thread_name_prefix="dl")
        self._dl_abort.clear()
        try:
            while queue_ or running:
                if fatal is None and (self.cfg.paused or self._reload or self.quit):
                    fatal = Stop()
                if self._want_sync:
                    again = True                            # «Получить список файлов»: после текущих файлов
                if time.monotonic() - t0 > PASS_MAX:
                    again = True                            # свежий список: могли досчитаться новые хеши
                n = parallel_of(self.cfg)
                if hold and not running:
                    hold = False                            # соседи докачались — пробуем ещё раз, уже одну
                    n = 1
                while fatal is None and not again and not hold and queue_ and len(running) < n:
                    p = next((x for x in queue_ if files[x][4] not in busy_sha), None)
                    if p is None:
                        break                               # остались только копии того, что качается
                    queue_.remove(p)
                    busy_sha.add(files[p][4])
                    pend = self.st.get("pending_delete")
                    # копирование не отменяет ожидание подтверждения — пишем и то и другое
                    self._set(state="copying", text="Копирую", left_files=left_files, left_bytes=left_b,
                              detail=f"{self._confirm_text(pend)} — ждёт «Подтвердить»" if pend else "")
                    try:
                        running[pool.submit(self._download, files[p])] = p
                    except RuntimeError:                    # программа завершается
                        fatal = Stop()
                        break
                if not running:
                    break
                done, _ = concurrent.futures.wait(running, timeout=1,
                                                  return_when=concurrent.futures.FIRST_COMPLETED)
                for fut in done:
                    p = running.pop(fut)
                    f = files[p]
                    busy_sha.discard(f[4])
                    try:
                        fut.result()
                        left_files -= 1
                        left_b -= f[1]
                    except PcOff:
                        if not again:
                            self._note("компьютер выключился — продолжу, когда включится", "warn")
                        again = True
                        self._set(state="pc_off", text="Компьютер выключен", speed=0.0)
                        continue
                    except DiskFull as e:
                        if running and fatal is None:
                            queue_.appendleft(p)            # место займут соседние загрузки: подождать их
                            hold = True
                            continue
                        fatal = e if fatal is None or isinstance(fatal, Stop) else fatal
                        self._dl_abort.set()
                        continue
                    except (Stop, AuthError) as e:
                        if fatal is None or isinstance(fatal, Stop):
                            fatal = e                       # важнее причина остановки, чем «Stop» соседей
                        self._dl_abort.set()                # остальные загрузки — тоже прервать
                        continue
                    except Gone:
                        gone += 1
                        self._note("удалён на компьютере — уберу в «Удалённые», когда сервер обновит список", "info", p)
                        if gone >= 20:
                            queue_.clear()                  # много подряд — сервер пересканирует папки, ждём список
                        continue
                    except httpx.TimeoutException:
                        self._note(f"компьютер не отдаёт данные {STALL_LIMIT} с — переподключаюсь и докачиваю", "warn", p)
                        self._set(stall=0)
                        again = True                        # новый проход: статус ПК, докачка с того же места
                        continue
                    except httpx.HTTPError as e:
                        code = f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__
                        self._error(p, f"сеть: {code}")
                        again = True
                        continue
                    except Exception as e:  # noqa: BLE001
                        self._error(p, f"{type(e).__name__}: {e}")
                    self._inc(have_files=1, have_bytes=f[1])
                    self._set(left_files=left_files, left_bytes=left_b)
                    self._report("copying")
        except BaseException:
            self._dl_abort.set()                            # не ждать докачки при неожиданной ошибке
            raise
        finally:
            pool.shutdown(wait=True)
            self._dl_abort.clear()
            with self.mu:
                self._active.clear()
                self._publish_active()
        if fatal is not None:
            raise fatal
        if again:
            if self.st["state"] == "pc_off":
                self._report("pc_off")
            return False
        return True

    # ------------------------------------------------------------ восстановление файлов на ПК

    def _restore(self) -> None:
        """Сервер нашёл на ПК испорченные файлы. Если у нас правильная копия (хеш совпадает —
        проверяем прямо перед отправкой), отправляем её кусками; сервер положит её в Restored.
        Своих файлов клиент при этом не меняет."""
        try:
            lst = self.api.restore_list()
        except (httpx.HTTPError, PcOff):
            return
        chunk = int(lst.get("chunk") or 8 * 2**20)
        for it in lst.get("items", []):
            rel, sha, size = it["path"], it["sha"], int(it["size"])
            if time.time() - self._restore_failed.get(rel, 0) < 600:
                continue
            if self._halted() or self._want_sync:
                raise Stop()
            cur = self.db.get(rel)
            a = self._arch(rel)
            ok = cur is not None and cur[2] == sha and os.path.exists(lp(a)) and os.path.getsize(lp(a)) == size
            if ok:
                self._set(state="restoring", text="Восстанавливаю файл на сервере", current=rel, cur_done=0, cur_size=size,
                          detail="На сервере файл испорчен — отправляю правильную копию из бэкапа")
                ok = self._sha(a) == sha                 # своя копия тоже должна быть целой
            if not ok:
                self._note("испорчен на сервере, но правильной копии здесь нет — сообщил серверу", "warn", rel)
                try:
                    self.api.restore_nosource(rel)
                except httpx.HTTPError:
                    pass
                continue
            self._upload(rel, a, size, int(it.get("received") or 0), chunk)

    def _upload(self, rel: str, a: Path, size: int, offset: int, chunk: int) -> None:
        thr = self._thr
        with open(lp(a), "rb") as f:
            while True:
                if self._halted():
                    raise Stop()
                f.seek(offset)
                data = f.read(min(chunk, size - offset))
                code, body = self.api.restore_put(rel, offset, data)
                if code == 409 and "received" in body:          # сервер ждёт другой кусок
                    offset = int(body["received"])
                    continue
                if code == 422:
                    self._restore_failed[rel] = time.time()
                    self._error(rel, "сервер не принял копию: хеш не совпал")
                    return
                if code >= 400:
                    self._restore_failed[rel] = time.time()
                    self._note(f"восстановить на сервере не получилось ({body.get('error') or code}) — повторю позже",
                               "warn", rel)
                    return
                offset = int(body.get("received", offset + len(data)))
                self._set(cur_done=offset)
                thr.wait(len(data), self.halt)
                if body.get("done"):
                    self._note("правильная копия передана серверу — он кладёт её в папку Restored",
                               "update", rel)
                    self.db.event("restore", rel, "передана серверу")
                    return

    def _plan(self, files: dict, local: dict, complete=True, confirmed=frozenset()):
        missing = {p: v for p, v in local.items() if p not in files}
        by_sha_missing: dict[str, list[str]] = {}
        for p, (_s, _m, h) in missing.items():
            by_sha_missing.setdefault(h, []).append(p)
        by_sha_have = {h: p for p, (_s, _m, h) in local.items() if p in files}
        moves, copies, downloads, waiting = [], [], [], 0
        damaged = self._damaged_skip = []
        unresolved_sizes = {f[1] for p, f in files.items() if not f[4] and p not in local}
        for p, f in files.items():
            sha = f[4]
            if not sha:
                waiting += 1
                continue
            have = local.get(p)
            if have and have[2] == sha:
                if have[1] != f[2]:                               # тот же файл, другая дата изменения
                    self._touch(p, f)
                continue
            if not have and by_sha_missing.get(sha):
                src = by_sha_missing[sha][-1]
                if complete or src in confirmed:
                    moves.append((by_sha_missing[sha].pop(), p))
                    by_sha_have[sha] = p
                else:
                    copies.append((src, p))      # переименован / перенесён
                continue
            if not have and sha in by_sha_have:
                copies.append((by_sha_have[sha], p))              # такой же файл уже есть рядом
                continue
            if len(f) > 5 and f[5]:
                damaged.append(p)                                 # на ПК он испорчен — скачали бы порчу
                continue
            downloads.append(p)
        used = {src for src, _ in moves}
        deletes = [p for p in missing if p not in used and (p in confirmed or missing[p][0] not in unresolved_sizes)]
        return moves, copies, downloads, deletes, waiting

    def _scan_archive(self) -> dict[str, tuple[int, int]]:
        """Что реально лежит в Архиве: путь -> размер. Обход папок (os.scandir) — в Windows размер
        приходит вместе со списком файла, без открытия каждого: 40 тысяч файлов — доли секунды."""
        top = lp(self.root / ARCHIVE)
        out: dict[str, int] = {}
        stack = [(top, "")]
        t0 = shown = time.monotonic()
        while stack:
            d, prefix = stack.pop()
            try:
                it = os.scandir(d)
            except OSError:
                continue
            with it:
                for e in it:
                    if self._halted():
                        raise Stop()
                    rel = f"{prefix}/{e.name}" if prefix else e.name
                    try:
                        if e.is_dir(follow_symlinks=False):
                            stack.append((e.path, rel))
                        elif e.is_file(follow_symlinks=False):
                            st = e.stat(follow_symlinks=False)
                            out[rel] = (st.st_size, int(st.st_mtime))
                    except OSError:
                        continue
                    now = time.monotonic()
                    if now - shown >= 0.5:                # ход обхода: на медленном диске это минуты
                        shown, dt = now, now - t0
                        self._set(detail=f"Сверяю папку бэкапа: просмотрено {num(len(out))} файлов · "
                                         f"{num(int(len(out) / dt))} файлов/с · идёт {took(dt)}")
        return out

    def _verify_local(self, local: dict, files: dict) -> tuple[dict, list[str]]:
        """Сверка Архива с базой клиента.
        Файлы из базы, которые пропали из Архива или изменились руками, считаем отсутствующими —
        их скачаем заново (изменённый сначала уйдёт в Версии).
        Файлы в Архиве, которых нет в базе (положили руками, вернули из «Удалённых»): если такой
        файл есть на ПК и хеш совпал — берём в базу без скачивания; если его нет на ПК или он
        другой — его заменит обычное скачивание (старый уйдёт в «Версии»); если его нет на ПК —
        возвращаем в списке «лишних», они уйдут в «Удалённые» как удалённые на ПК."""
        have = self._scan_archive()
        out, gone = {}, []
        for p, v in local.items():
            if (have.get(p) or (None,))[0] != v[0]:
                gone.append(p)
            else:
                out[p] = v
        for p in gone:
            self.db.drop(p)
        if gone:
            self._note(f"в папке бэкапа пропали или изменились {len(gone)} файлов — скопирую заново", "warn",
                       gone[0] if len(gone) == 1 else "")
        extras, adopted, check = [], 0, []
        for p, (size, _mtime) in have.items():
            if p in local:
                continue
            f = files.get(p)
            if f is not None and not f[4]:
                continue                                  # на сервере ещё нет хеша — решим в следующий раз
            if f is not None and f[1] == size:
                check.append(p)                           # такой же размер — сверим по хешу
            elif f is None:
                extras.append(p)       # на ПК такого нет; если есть, но другой — его заменит скачивание (старый — в «Версии»)
        total_b, done_b, t0, shown = sum(files[p][1] for p in check), 0, time.monotonic(), 0.0

        def show(cur: int) -> None:
            nonlocal shown
            now = time.monotonic()
            if now - shown < 0.5:
                return
            shown, dt = now, now - t0
            sp = (done_b + cur) / dt if dt >= 1 else 0
            tail = f" · {bitrate(sp)} · осталось ≈ {eta((total_b - done_b - cur) / sp)}" if sp else ""
            self._set(detail=f"Сверяю папку бэкапа: хеши файлов не из базы — {num(i)} из {num(len(check))}, "
                             f"{human(done_b + cur)} из {human(total_b)}{tail}")

        for i, p in enumerate(check, 1):
            f = files[p]
            try:
                ok = self._sha(self._arch(p), show) == f[4]
            except (OSError, ValueError):
                ok = False
            done_b += f[1]
            if ok:
                self.db.put(p, f[1], f[2], f[4])
                self._set_mtime(self._arch(p), f[2])
                out[p] = (f[1], f[2], f[4])
                adopted += 1
        if adopted:
            self._note(f"в папке «Архив» найдены уже скопированные файлы: {adopted} — взял без скачивания")
        if extras:
            self._note(f"в папке «Архив» лишние файлы (их нет на ПК): {len(extras)} — уберу в «{DELETED}»",
                       "warn", extras[0] if len(extras) == 1 else "")
        return out, extras

    # ------------------------------------------------------------ проверка копий

    def _verify_since(self) -> float | None:
        """Начало текущей проверки: продолжаем начатую, начинаем новую раз в 30 дней или по кнопке."""
        db, now = self.db, time.time()
        since, last = db.kv_get("verify_since"), db.kv_get("verify_last")
        if self._want_verify and not since:
            since = str(now)
            db.kv_set("verify_since", since)
            self._force_local = True
        self._want_verify = False
        if last is None and not since:
            db.kv_set("verify_last", now)           # всё только что скачано и сверено — следующая через месяц
            last = str(now)
        if not since and now - float(last) >= VERIFY_EVERY:
            since = str(now)
            db.kv_set("verify_since", since)
            self._force_local = True                    # раз в месяц — и обход папки бэкапа
            self.ev.set()
        lastf = float(db.kv_get("verify_last") or now)
        self._set(verify_last=lastf, verify_next=lastf + VERIFY_EVERY)
        return float(since) if since else None

    def _verify_slice(self, bg: bool = False) -> bool:
        """Пересчитать хеши части копий (до 20 с). True — есть ещё что проверять."""
        if not self.db or self.cfg.paused:
            return False
        if not self._vmu.acquire(blocking=False):
            return False                               # уже проверяет другой поток
        try:
            return self._verify_part(bg)
        finally:
            self._vmu.release()

    def _verify_part(self, bg: bool) -> bool:
        since = self._verify_since()
        if since is None:
            self._set(verifying=False)
            return False
        if not self.st["verifying"]:
            left, left_b = self.db.count_unverified(since)
            self._set(verifying=True, verify_total=left + self.st["verify_done"],
                      verify_bytes_total=left_b + self.st["verify_bytes"])
            self._note(f"проверяю хеши копий: {left} файлов, {human(left_b)}")
            self._report(self.st["state"], force=True)
        t0 = time.monotonic()
        while time.monotonic() - t0 < VERIFY_SLICE:
            rows = self.db.unverified(since, 50)
            if not rows:
                n, bad = self.st["verify_done"], self.st["verify_bad"]
                now = time.time()
                self.db.kv_set("verify_last", now)
                self.db.kv_set("verify_since", None)
                self.db.event("verify", "", f"проверено {n}, повреждено {bad}")
                self._note(f"проверка копий завершена: {n} файлов, повреждено {bad}", "error" if bad else "info")
                self._set(verifying=False, verify_done=0, verify_total=0, verify_bytes=0, verify_bytes_total=0,
                          verify_cur="", verify_last=now,
                          verify_next=now + VERIFY_EVERY)
                # сразу, а не через 5 минут: иначе админка до того показывает «проверка копий: N из M»
                self._report(self.st["state"], f"повреждённых копий: {bad}" if bad else "", force=True)
                return False
            for rel, size, sha in rows:
                if self._reload or self.quit or self.cfg.paused or (self._want_sync and not bg):
                    return False
                try:
                    a = self._arch(rel)
                    self._set(verify_cur=rel, verify_cur_done=0, verify_cur_size=size)
                    got = self._sha(a, self._verify_progress) if os.path.exists(lp(a)) else None
                except Stop:
                    return False                         # пауза — продолжим с этого же файла
                except (OSError, ValueError) as e:
                    got = None
                    log.warning("проверка %s: %s", rel, e)
                if got == sha:
                    self.db.set_verified(rel, time.time())
                else:
                    with self._fmu:
                        cur = self.db.get(rel)
                        if cur is None or cur[2] != sha:
                            continue                     # пока считали, файл заменили или перенесли — не трогаем
                        try:
                            again = got is not None and os.path.exists(lp(a)) and self._sha(a) == sha
                        except Stop:
                            return False
                        if again:
                            self.db.set_verified(rel, time.time())
                            continue
                        self._set(verify_bad=self.st["verify_bad"] + 1)
                        if got is not None and os.path.exists(lp(a)):
                            dst = self._aside(a, VERSIONS, rel, tag="повреждён")
                            self.db.event("corrupt", rel, str(dst))
                            self._note(f"копия повреждена — отложена в «{VERSIONS}», скачаю заново", "error", rel)
                        else:
                            self._note("копии нет в папке — скачаю заново", "warn", rel)
                        self.db.drop(rel)                # следующий проход скачает файл снова
                        self._idle = False               # и не через минуту, а сразу
                self._set(verify_done=self.st["verify_done"] + 1, verify_bytes=self.st["verify_bytes"] + size,
                          verify_cur="", verify_cur_done=0)
        return True

    # ------------------------------------------------------------ операции с файлами

    def _arch(self, rel: str) -> Path:
        return self.root.joinpath(ARCHIVE, *safe_rel(rel))

    def _aside(self, src: Path, folder: str, rel: str, tag: str = "") -> Path:
        """Убрать файл в Версии/Удалённые, не затирая то, что там уже лежит."""
        dst = self.root.joinpath(folder, *safe_rel(rel))
        if folder == VERSIONS or tag or os.path.exists(lp(dst)):
            dst = dst.with_name(f"{dst.stem} ({(tag + ' ') if tag else ''}{stamp()}){dst.suffix}")
        n = 1
        while os.path.exists(lp(dst)):
            dst = dst.with_name(f"{dst.stem}-{n}{dst.suffix}")
            n += 1
        os.makedirs(lp(dst.parent), exist_ok=True)
        os.replace(lp(src), lp(dst))
        return dst

    def _set_mtime(self, p: Path, mtime: int) -> None:
        try:
            os.utime(lp(p), (time.time(), mtime))
        except OSError:
            pass

    def _touch(self, rel: str, f) -> None:
        self._set_mtime(self._arch(rel), f[2])
        self.db.put(rel, f[1], f[2], f[4])

    def _move(self, src: str, f) -> None:
        rel = f[0]
        a, b = self._arch(src), self._arch(rel)
        os.makedirs(lp(b.parent), exist_ok=True)
        if os.path.exists(lp(b)) and os.path.normcase(str(a)) != os.path.normcase(str(b)):
            self._aside(b, VERSIONS, rel)
        os.replace(lp(a), lp(b))
        self._set_mtime(b, f[2])
        self.db.drop(src)
        self.db.put(rel, f[1], f[2], f[4])
        self.db.event("move", rel, src)
        self._note("перенесён", "move", f"{src} → {rel}")
        self._prune_dirs(a.parent)

    def _space(self, need: int, rel: str = "") -> None:
        """Перед записью нового файла: после него на диске должно остаться не меньше порога
        (с учётом того, что ещё докачают параллельные загрузки)."""
        keep = int(max(0.0, float(self.cfg.min_free_gb or 0)) * 2**30)
        with self.mu:
            others = sum(sz - done for k, (done, sz) in self._active.items() if k != rel)
        free = shutil.disk_usage(str(self.root)).free
        if free - need - others < keep:
            raise DiskFull(free, keep, need + others)

    def _copy_local(self, src: str, f) -> None:
        rel = f[0]
        self._space(f[1])
        b = self._arch(rel)
        os.makedirs(lp(b.parent), exist_ok=True)
        if os.path.exists(lp(b)):
            self._aside(b, VERSIONS, rel)
        self._copy_file(self._arch(src), b)
        self._set_mtime(b, f[2])
        self.db.put(rel, f[1], f[2], f[4])
        self.db.event("copy", rel, src)
        self._note("скопирован с соседнего", "copy", rel)

    @staticmethod
    def _confirm_text(n: int) -> str:
        return f"С компьютера пропало {n} файлов"

    def _deletes(self, deletes: list[str], local: dict, complete: bool) -> None:
        self._set(pending_delete=0)
        if not deletes:
            return
        if not complete:
            self._note(f"сервер прочитал не все папки — {len(deletes)} файлов пока не убираю в «{DELETED}»", "warn")
            return
        lim_n, lim_share = DELETE_SUSPICIOUS
        if len(deletes) > lim_n and len(deletes) > lim_share * max(1, len(local)) and not self._confirm:
            self._set(state="confirm", pending_delete=len(deletes), text=self._confirm_text(len(deletes)),
                      detail=f"Нажмите «Подтвердить», чтобы убрать их в «{DELETED}»")
            self._note(f"пропало сразу {len(deletes)} файлов — жду подтверждения", "warn")
            return
        self._confirm = False
        for p in deletes:
            if self._halted():
                raise Stop()
            a = self._arch(p)
            with self._fmu:
                try:
                    self.db.journal([p])
                    dst = self._aside(a, DELETED, p) if os.path.exists(lp(a)) else None
                except OSError as e:
                    self._error(p, f"не перенести в «{DELETED}»: {e}")
                    continue
                self.db.drop(p)
                self.db.journal([p], done=True)
            self.db.event("delete", p, str(dst or ""))
            self._note(f"удалён на компьютере → «{DELETED}»", "delete", p)
            self._prune_dirs(a.parent)

    def _prune_dirs(self, d: Path) -> None:
        """Пустые папки в Архиве после переноса/удаления убираем."""
        top = self.root / ARCHIVE
        while d != top and top in d.parents:
            try:
                os.rmdir(lp(d))
            except OSError:
                return
            d = d.parent

    def _error(self, rel: str, msg: str) -> None:
        self._inc(errors=1)
        self.db.event("error", rel, msg)
        self._note(f"ошибка: {msg}", "error", rel)

    # ------------------------------------------------------------ загрузка

    def _download(self, f) -> None:
        rel, size, mtime, _date, sha = f[:5]
        b = self._arch(rel)                         # проверка пути — до любых обращений к диску
        tmp = self.root / META / "tmp" / f"{sha}.part"
        have = os.path.getsize(lp(tmp)) if os.path.exists(lp(tmp)) else 0
        if have > size:
            os.remove(lp(tmp))
            have = 0
        self._space(size - have, rel)
        self._last_data = time.monotonic()
        with self.mu:
            self._active[rel] = [have, size]
            self._publish_active()
        try:
            if have < size:
                self._fetch(rel, tmp, have, size)
            got = self._sha(tmp)
        finally:
            with self.mu:
                self._active.pop(rel, None)
                self._publish_active()
        self._finish(rel, b, tmp, size, mtime, sha, got)

    def _finish(self, rel: str, b: Path, tmp: Path, size: int, mtime: int, sha: str, got: str) -> None:
        if got != sha:
            os.remove(lp(tmp))
            raise ValueError("контрольная сумма не совпала (файл менялся во время копирования?) — повторю позже")
        os.makedirs(lp(b.parent), exist_ok=True)
        replaced = False
        with self._fmu:
            self.db.journal([rel])
            if os.path.exists(lp(b)):
                self._aside(b, VERSIONS, rel)
                replaced = True
            os.replace(lp(tmp), lp(b))
            self._set_mtime(b, mtime)
            self.db.put(rel, size, mtime, sha)
            self.db.journal([rel], done=True)
        self.db.event("update" if replaced else "copy", rel, str(size))
        self._inc(copied=1, copied_bytes=size)
        if replaced:
            self._note(f"изменился — старый вариант в «{VERSIONS}»", "update", rel)

    def _fetch(self, rel: str, tmp: Path, have: int, size: int) -> None:
        thr = self._thr
        with self.api.stream(rel, have) as r:
            if r.status_code == 503:
                raise PcOff()
            if r.status_code == 404:
                raise Gone()
            if r.status_code == 416:
                os.remove(lp(tmp))
                raise ValueError("размер файла изменился — повторю позже")
            if r.status_code in (401, 429):
                self.api._check(r)
            r.raise_for_status()
            if r.headers.get("x-pc-frames") == "1":
                if int(r.headers.get("x-start", "-1")) != have:
                    raise ValueError("сервер начал не с того места")
                done = self._frames(r, tmp, have, thr, rel, size)
            else:
                done = self._plain(r, tmp, have, thr, rel, size)
        if done < size:
            raise PcOff()

    def _halted(self) -> bool:
        if self._dl_abort.is_set() and threading.current_thread().name.startswith("dl"):
            return True                          # потоки загрузок (пул «dl»): соседняя загрузка всё остановила
        return self.halt.is_set() or self.cfg.paused or self.quit

    def _plain(self, r, tmp: Path, have: int, thr, rel: str, size: int) -> int:
        if r.status_code == 200:
            have = 0                              # сервер отдал целиком — пишем с начала
        done = have
        with open(lp(tmp), "ab" if have else "wb") as out:
            try:
                for chunk in r.iter_bytes(CHUNK if not self.cfg.limit_mbps else 64 * 1024):
                    if self._halted():
                        raise Stop()
                    if len(chunk) > size - done:
                        raise ValueError("ответ больше ожидаемого файла")
                    out.write(chunk)
                    done += len(chunk)
                    self._wire(len(chunk), len(chunk))
                    self._progress(len(chunk), done, rel)
                    thr.wait(len(chunk), self.halt)
            except (httpx.RemoteProtocolError, httpx.ReadError):
                raise PcOff() from None             # ПК пропал посреди файла
        return done

    def _frames(self, r, tmp: Path, have: int, thr, rel: str, size: int) -> int:
        """Кадры [тип][длина][данные]: тип 0 — как есть, 1 — zlib. В файл пишутся только целые
        кадры, поэтому после обрыва файл ровно на границе блока и докачка идёт с этого места."""
        done, buf = have, bytearray()
        with open(lp(tmp), "ab" if have else "wb") as out:
            try:
                for chunk in r.iter_raw(64 * 1024):
                    if self._halted():
                        raise Stop()
                    buf += chunk
                    thr.wait(len(chunk), self.halt)
                    while len(buf) >= 5:
                        kind, n = buf[0], int.from_bytes(buf[1:5], "big")
                        if kind not in (0, 1) or n > 4 * 1024 * 1024:
                            raise ValueError("повреждённый ответ сервера")
                        if len(buf) < 5 + n:
                            break
                        payload = bytes(buf[5:5 + n])
                        del buf[:5 + n]
                        limit = min(1024 * 1024, size - done)
                        if kind == 1:
                            decoder = zlib.decompressobj()
                            data = decoder.decompress(payload, limit + 1)
                            if not decoder.eof or decoder.unused_data:
                                raise ValueError("неверный сжатый блок")
                        else:
                            data = payload
                        if not 0 < len(data) <= limit:
                            raise ValueError("блок больше ожидаемого остатка")
                        out.write(data)
                        done += len(data)
                        self._wire(5 + n, len(data))
                        self._progress(len(data), done, rel)
            except (httpx.RemoteProtocolError, httpx.ReadError):
                raise PcOff() from None
        return done

    def _wire(self, wire: int, raw: int) -> None:
        self._last_data = time.monotonic()
        with self.mu:
            self.st["wire_bytes"] += wire
            self.st["raw_bytes"] += raw

    def _progress(self, n: int, done: int, rel: str) -> None:
        now = time.monotonic()
        with self.mu:                            # скорость — общая для всех параллельных загрузок
            self._speed_b += n
            dt = now - self._speed_t
            if dt >= 1:
                sp = self.st["speed"]
                cur = self._speed_b / dt
                self.st["speed"] = cur if not sp else sp * 0.6 + cur * 0.4
                self._speed_t, self._speed_b = now, 0
            if rel in self._active:
                self._active[rel][0] = done
                self._publish_active()
        if time.monotonic() - self._last_report > REPORT_COPYING:
            self._report("copying")              # большой файл — ход виден в админке и посреди него

    def _sha(self, p: Path, progress=None) -> str:
        """SHA-256 файла. Пауза, выход или смена настроек прерывают даже большой файл (Stop)."""
        h = hashlib.sha256()
        done = 0
        with open(lp(p), "rb") as f:
            for b in iter(lambda: f.read(1024 * 1024), b""):
                if self._halted():
                    raise Stop()
                h.update(b)
                done += len(b)
                if progress:
                    progress(done)
        return h.hexdigest()

    def _verify_progress(self, done: int) -> None:
        with self.mu:
            self.st["verify_cur_done"] = done

    def _copy_file(self, src: Path, dst: Path) -> None:
        """Копия внутри папки бэкапа, которую тоже прерывает пауза (недоделанная — удаляется)."""
        tmp = dst.with_name(dst.name + ".part")
        try:
            with open(lp(src), "rb") as a, open(lp(tmp), "wb") as b:
                for chunk in iter(lambda: a.read(1024 * 1024), b""):
                    if self._halted():
                        raise Stop()
                    b.write(chunk)
            os.replace(lp(tmp), lp(dst))
        finally:
            if os.path.exists(lp(tmp)):
                os.remove(lp(tmp))

    def _rebuild_db(self) -> None:
        """Базы нет, а файлы в Архиве есть (перенесли диск, удалили базу) — пересчитываем хеши."""
        top = self.root / ARCHIVE
        self._set(state="scan", text="Проверяю уже скопированное", detail="Считаю контрольные суммы файлов в папке «Архив»")
        self._note("база бэкапа пуста — пересчитываю хеши уже скопированных файлов")
        rows, n = [], 0
        done = self.db.files()                     # прерванный паузой пересчёт продолжается, а не начинается заново
        for dirpath, _dirs, names in os.walk(lp(top)):
            for name in names:
                if self._halted() or self._reload:
                    self.db.put_many(rows)
                    raise Stop()
                full = Path(dirpath) / name
                rel = os.path.relpath(full, lp(top)).replace(os.sep, "/")
                if rel in done:
                    n += 1
                    continue
                try:
                    st = os.stat(full)
                    rows.append((rel, st.st_size, int(st.st_mtime), self._sha(full), time.time()))
                except Stop:
                    self.db.put_many(rows)             # посчитанное сохраняем — продолжим с этого места
                    raise
                except OSError:
                    continue
                n += 1
                self._set(detail=f"Проверено файлов: {n}")
                if len(rows) >= 200:
                    self.db.put_many(rows)
                    rows = []
        self.db.put_many(rows)
        self._note(f"в папке «Архив» найдено {n} файлов")

    # ------------------------------------------------------------ отчёт серверу

    def _report(self, state: str, error: str = "", force: bool = False) -> None:
        """Отчёт серверу — при смене состояния или раз в 5 минут, а не на каждый опрос
        (force — сразу: например, проверка копий началась или закончилась)."""
        if not self.api:
            return
        every = REPORT_COPYING if state == "copying" or self.st["verifying"] else REPORT_EVERY
        if state == self._reported and not error and not force and time.monotonic() - self._last_report < every:
            return
        if not self._rep_mu.acquire(blocking=False):
            return                                 # отчёт уже отправляется из другого потока
        try:
            self._send_report(state, error)
        finally:
            self._rep_mu.release()

    def _send_report(self, state: str, error: str) -> None:
        api = self.api
        if not api:
            return
        self._reported = state
        self._last_report = time.monotonic()
        s = self.snapshot()
        api.report({"state": state, "client": f"photocloud-backup {VERSION}", "files": s["files"],
                         "bytes": s["bytes"], "left_files": s["left_files"], "left_bytes": s["left_bytes"],
                         "copied": s["copied"], "copied_bytes": s["copied_bytes"], "errors": s["errors"],
                         "pending_delete": s["pending_delete"], "speed": int(s["speed"]),
                         "current": s["current"] if state == "copying" else "",
                         "cur_done": s["cur_done"], "cur_size": s["cur_size"],
                         "wire_bytes": s["wire_bytes"], "raw_bytes": s["raw_bytes"],
                         "limit_mbps": int(float(self.cfg.limit_mbps or 0)),
                         "verify_last": int(s["verify_last"]), "verify_done": s["verify_done"],
                         "verify_total": s["verify_total"] if s["verifying"] else 0, "verify_bad": s["verify_bad"],
                         "stall": s["stall"] if state == "copying" else 0,
                         **({"error": error} if error else {})})


# ======================================================================== обновление
# Обновление с GitHub (репозиторий публичный). Клиент — один файл, обновляется он сам:
# берётся последний коммит ветки (API GitHub, без пятиминутного кэша raw-ссылок), из этого
# коммита — backup/photocloud_backup.pyw, версия читается из строки VERSION = "…".
# Новый файл проверяется (компилируется) и подменяет этот; затем программа перезапускается.

REPO = "ilya12077/photocloud"
REMOTE_PATH = "backup/photocloud_backup.pyw"
SCRIPT = Path(__file__).resolve()
_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0
_VERSION_RE = re.compile(r'^VERSION = "([0-9][0-9A-Za-z.\-+]{0,30})"', re.M)
_fetched: dict[str, str] = {}             # коммит -> текст файла (чтобы не качать дважды)


def local_version() -> str:
    return VERSION


def parse(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:4]) or (0,)


def default_branch() -> str:
    """Обновления — из основной ветки репозитория (в настройках можно указать другую)."""
    return "master"


def _gh() -> "httpx.Client":
    return httpx.Client(timeout=httpx.Timeout(60, connect=15), follow_redirects=True,
                        headers={"user-agent": f"photocloud-backup/{VERSION}"})


def head_sha(branch: str) -> str | None:
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", branch):
        return None
    try:
        with _gh() as c:
            r = c.get(f"https://api.github.com/repos/{REPO}/commits/{branch}",
                      headers={"accept": "application/vnd.github.sha"})
    except httpx.HTTPError:
        return None
    sha = r.text.strip() if r.status_code == 200 else ""
    return sha if re.fullmatch(r"[0-9a-f]{40}", sha) else None


def _fetch(branch: str, ref: str) -> str | None:
    if ref in _fetched:
        return _fetched[ref]
    url = f"https://raw.githubusercontent.com/{REPO}/{ref}/{REMOTE_PATH}"
    if ref == branch:
        url += f"?t={int(time.time())}"          # API не ответил: хотя бы мимо кэша
    with _gh() as c:
        r = c.get(url, headers={"cache-control": "no-cache"})
    if r.status_code != 200:
        return None
    _fetched.clear()
    _fetched[ref] = r.text
    return r.text


def remote_version(branch: str) -> str | None:
    """Версия клиента в ветке на GitHub; None — в ветке нет клиента (или GitHub недоступен)."""
    if not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", branch):
        return None
    ref = head_sha(branch) or branch
    text = _fetch(branch, ref)
    m = _VERSION_RE.search(text or "")
    return m.group(1) if m else None


def newer(remote: str | None) -> bool:
    return bool(remote) and parse(remote) > parse(VERSION)


def apply(branch: str) -> str:
    """Скачать новую версию этого файла и подменить им себя. Возвращает новую версию."""
    ref = head_sha(branch) or branch
    text = _fetch(branch, ref)
    m = _VERSION_RE.search(text or "")
    if not text or not m:
        raise ValueError("в ветке нет клиента бэкапа")
    compile(text, str(SCRIPT), "exec")                    # битый файл не ставим
    tmp = SCRIPT.with_name(SCRIPT.name + ".new")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, SCRIPT)
    log.info("обновлено до %s (ветка %s, коммит %s)", m.group(1), branch, ref[:10])
    return m.group(1)


def restart(hidden: bool) -> None:
    """Запустить новую копию программы; она дождётся, пока эта завершится."""
    exe = Path(sys.executable)
    w = exe.with_name("pythonw.exe")
    if sys.platform == "win32" and w.exists():
        exe = w
    args = [str(exe), str(SCRIPT), "--wait-pid", str(os.getpid())]
    if hidden:
        args.append("--tray")
    flags = (0x00000008 | 0x00000200) if sys.platform == "win32" else 0   # DETACHED_PROCESS | NEW_PROCESS_GROUP
    subprocess.Popen(args, close_fds=True, creationflags=flags)


updater = SimpleNamespace(local_version=local_version, default_branch=default_branch, remote_version=remote_version,
                          newer=newer, apply=apply, restart=restart)


# ======================================================================== окно и трей
# Окно (tkinter) и значок в трее (pystray). Движок работает в своём потоке;
# сюда — только чтение его состояния раз в 0,7 с и кнопки.
COLORS = {"copying": "#2f80ed", "done": "#27ae60", "paused": "#9aa0a6", "pc_off": "#f2994a", "waiting": "#2f80ed",
          "error": "#eb5757", "confirm": "#eb5757", "disk_full": "#eb5757", "restoring": "#2f80ed", "setup": "#9aa0a6", "scan": "#2f80ed"}
TITLES = {"copying": "копирует", "done": "всё скопировано", "paused": "пауза", "pc_off": "компьютер выключен",
          "waiting": "ждёт хеши с сервера", "error": "ошибка", "disk_full": "мало места на диске",
          "restoring": "восстанавливает файл на сервере", "confirm": "ждёт подтверждения", "setup": "не настроен",
          "scan": "проверяет папку бэкапа"}
KIND = {"info": "", "warn": "⚠ ", "error": "✖ ", "move": "↪ ", "copy": "", "update": "✎ ", "delete": "🗑 "}


def num(n: int) -> str:
    return f"{n:,}".replace(",", " ")


def took(sec: float) -> str:
    """Сколько уже идёт: «12 с», «3 мин 5 с», «1 ч 4 мин»."""
    sec = int(sec)
    if sec < 60:
        return f"{sec} с"
    if sec < 3600:
        return f"{sec // 60} мин {sec % 60} с"
    return f"{sec // 3600} ч {sec % 3600 // 60} мин"


def eta(sec: float) -> str:
    sec = int(sec)
    if sec < 90:
        return "меньше 2 мин"
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    return " ".join(x for x in (f"{d} д" if d else "", f"{h} ч" if h else "", f"{m} мин" if not d else "") if x)


def tray_image(color: str) -> Image.Image:
    im = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    d.rounded_rectangle((2, 2, 62, 62), 14, fill=color)
    d.ellipse((17, 19, 47, 49), outline="white", width=6)        # объектив, как у значка сайта
    d.rectangle((40, 10, 52, 18), fill="white")
    return im


class App:
    def __init__(self, cfg, engine, script: Path, start_hidden: bool, log_path: Path | None = None):
        self.cfg, self.engine, self.script = cfg, engine, script
        self._closing = False
        self.log_path = log_path
        self.q: queue.Queue = queue.Queue()
        self._last_state, self._last_paused, self._log_top = None, None, None
        self._vsamples: collections.deque = collections.deque()   # (время, байт) — скорость проверки хешей
        if sys.platform == "win32":
            try:
                import ctypes
                ctypes.windll.shcore.SetProcessDpiAwareness(1)
            except Exception:  # noqa: BLE001
                pass
        self.root = tk.Tk()
        self.root.report_callback_exception = self._tk_error     # под pythonw консоли нет — пишем в журнал
        self.root.title(f"PhotoCloud — репликатор {VERSION}")
        if sys.platform == "win32":
            try:                                   # своя группа на панели задач и свой значок, а не python.exe
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("photocloud.backup")
            except Exception:  # noqa: BLE001
                pass
        self.root.geometry("700x620")
        self.root.minsize(600, 540)
        self.root.protocol("WM_DELETE_WINDOW", self.hide)
        try:
            self._icon_img = tk.PhotoImage(data=self._png(tray_image(COLORS["done"])))
            self.root.iconphoto(True, self._icon_img)
        except tk.TclError:
            pass
        self._build()
        self.tray = None
        self._tray_thread = None
        self._tray_status = "Photocloud — бэкап"
        self._start_tray()
        configured = bool(cfg.server and cfg.token and cfg.root)
        if not configured:
            self.nb.select(self.tab_set)
        if getattr(cfg, "load_error", ""):
            self.root.after(500, lambda: messagebox.showwarning(
                "Бэкап", f"Настройки не прочитались: {cfg.load_error}\nФайл: {cfg.path}", parent=self.root))
        if start_hidden and configured and cfg.hide_on_autostart and not getattr(self, "_no_pystray", False):
            self.root.withdraw()
        self.root.after(300, self.tick)
        self._offered: set[str] = set()
        self.root.after(30_000, self._auto_update)          # через полминуты после запуска, потом раз в 6 ч

    def _tk_error(self, exc, val, tb) -> None:
        log.error("ошибка в окне", exc_info=(exc, val, tb))
        if self._closing:
            return                               # окно уже закрывается — показывать некуда
        try:
            messagebox.showerror("Бэкап", f"Ошибка: {exc.__name__}: {val}", parent=self.root)
        except tk.TclError:
            pass

    @staticmethod
    def _png(im: Image.Image) -> bytes:
        import base64
        import io
        b = io.BytesIO()
        im.resize((32, 32)).save(b, "PNG")
        return base64.b64encode(b.getvalue())

    # ------------------------------------------------------------ окно

    def _build(self) -> None:
        pad = {"padx": 12, "pady": 4}
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True, padx=8, pady=8)

        # --- состояние
        t = ttk.Frame(self.nb)
        self.nb.add(t, text="Состояние")
        self.v_state = tk.StringVar()
        self.v_detail = tk.StringVar()
        self.v_counts = tk.StringVar()
        self.v_current = tk.StringVar()
        self.v_speed = tk.StringVar()
        self.v_verify = tk.StringVar()
        ttk.Label(t, textvariable=self.v_state, font=("Segoe UI", 14, "bold")).pack(anchor="w", padx=12, pady=(12, 0))
        self._fluid(ttk.Label(t, textvariable=self.v_detail, foreground="#666", wraplength=640)).pack(anchor="w", **pad)
        self.bar = ttk.Progressbar(t, maximum=1000)
        self.bar.pack(fill="x", padx=12, pady=(8, 4))
        ttk.Label(t, textvariable=self.v_counts).pack(anchor="w", **pad)
        self._fluid(ttk.Label(t, textvariable=self.v_current, foreground="#666", wraplength=640)).pack(anchor="w", **pad)
        ttk.Label(t, textvariable=self.v_speed).pack(anchor="w", **pad)
        self._fluid(ttk.Label(t, textvariable=self.v_verify, foreground="#666", wraplength=600)).pack(anchor="w", **pad)

        self.confirm = ttk.Frame(t)
        ttk.Label(self.confirm, text="Файлы уберутся в папку «Удалённые» внутри бэкапа — ничего не стирается.",
                  wraplength=420).pack(side="left", padx=(0, 8))
        ttk.Button(self.confirm, text="Подтвердить", command=self.engine.confirm_delete).pack(side="left")

        row = ttk.Frame(t)
        row.pack(fill="x", padx=12, pady=(12, 4), side="bottom")
        self.b_pause = ttk.Button(row, text="Пауза", command=self.toggle_pause, width=14)
        self.b_pause.pack(side="left")
        ttk.Button(row, text="Получить список файлов", command=self.engine.sync_now).pack(side="left", padx=6)
        ttk.Button(row, text="Разбудить ПК", command=self.engine.wake_now).pack(side="left")
        ttk.Button(row, text="Открыть папку", command=self.open_root).pack(side="right")
        ttk.Button(row, text="Проверить хеши", command=self.engine.verify_now).pack(side="right", padx=6)

        lim = ttk.Frame(t)
        lim.pack(fill="x", padx=12, pady=4, side="bottom")
        ttk.Label(lim, text="Лимит скорости, Мбит/с (0 — без ограничения):").pack(side="left")
        self.v_limit = tk.StringVar(value=self._fmt_limit(self.cfg.limit_mbps))
        sp = ttk.Spinbox(lim, from_=0, to=1000, increment=1, width=7, textvariable=self.v_limit,
                         command=self.apply_limit)
        sp.pack(side="left", padx=6)
        sp.bind("<Return>", lambda _e: self.apply_limit())
        sp.bind("<FocusOut>", lambda _e: self.apply_limit())
        par = ttk.Frame(t)
        par.pack(fill="x", padx=12, pady=4, side="bottom")
        ttk.Label(par, text=f"Одновременных загрузок (1–{PARALLEL_MAX}):").pack(side="left")
        self.v_par = tk.StringVar(value=str(self._par()))
        sp2 = ttk.Spinbox(par, from_=1, to=PARALLEL_MAX, increment=1, width=4, textvariable=self.v_par,
                          command=self.apply_parallel)
        sp2.pack(side="left", padx=6)
        sp2.bind("<Return>", lambda _e: self.apply_parallel())
        sp2.bind("<FocusOut>", lambda _e: self.apply_parallel())

        # --- журнал
        lg = ttk.Frame(self.nb)
        self.nb.add(lg, text="Журнал")
        lb = ttk.Frame(lg)
        lb.pack(fill="x", side="bottom", pady=(6, 0))
        if self.log_path:
            ttk.Label(lb, text=f"Подробный журнал: {self.log_path}", foreground="#999", wraplength=480).pack(
                side="left", padx=4)
            ttk.Button(lb, text="Открыть", command=lambda: winutil.open_folder(str(self.log_path))).pack(side="right")
        self.logbox = tk.Text(lg, wrap="none", height=10, state="disabled", font=("Consolas", 9))
        ys = ttk.Scrollbar(lg, orient="vertical", command=self.logbox.yview)
        self.logbox.configure(yscrollcommand=ys.set)
        ys.pack(side="right", fill="y")
        self.logbox.pack(fill="both", expand=True)

        # --- настройки
        s = ttk.Frame(self.nb)
        self.tab_set = s
        self.nb.add(s, text="Настройки")
        s.columnconfigure(1, weight=1)
        self.v_server = tk.StringVar(value=self.cfg.server)
        self.v_token = tk.StringVar()
        self.v_root = tk.StringVar(value=self.cfg.root)
        self.v_auto = tk.BooleanVar(value=self.cfg.autostart)
        self.v_hide = tk.BooleanVar(value=self.cfg.hide_on_autostart)
        self.v_wake = tk.BooleanVar(value=self.cfg.wake_on_start)
        self.v_upd = tk.BooleanVar(value=self.cfg.check_updates)
        self.v_branch = tk.StringVar(value=self.cfg.update_branch)
        self.v_updmsg = tk.StringVar()
        self.v_free = tk.StringVar(value=self._fmt_limit(round(float(self.cfg.min_free_gb or 0) * 2**30 / 10**9, 2)))
        self.v_test = tk.StringVar()
        r = 0
        ttk.Label(s, text="Адрес сайта:").grid(row=r, column=0, sticky="w", padx=12, pady=(14, 4))
        ttk.Entry(s, textvariable=self.v_server).grid(row=r, column=1, columnspan=2, sticky="ew", padx=12, pady=(14, 4))
        r += 1
        ttk.Label(s, text="Токен:").grid(row=r, column=0, sticky="w", padx=12, pady=4)
        ttk.Entry(s, textvariable=self.v_token, show="•").grid(row=r, column=1, columnspan=2, sticky="ew", padx=12, pady=4)
        r += 1
        self.l_token = self._fluid(ttk.Label(s, foreground="#666", wraplength=420))
        self.l_token.grid(row=r, column=1, columnspan=2, sticky="w", padx=12)
        r += 1
        ttk.Label(s, text="Папка бэкапа:").grid(row=r, column=0, sticky="w", padx=12, pady=4)
        ttk.Entry(s, textvariable=self.v_root).grid(row=r, column=1, sticky="ew", padx=(12, 4), pady=4)
        ttk.Button(s, text="Выбрать…", command=self.pick_root).grid(row=r, column=2, padx=(0, 12), pady=4)
        r += 1
        ttk.Label(s, text="Оставлять свободным:").grid(row=r, column=0, sticky="w", padx=12, pady=4)
        fr = ttk.Frame(s)
        fr.grid(row=r, column=1, columnspan=2, sticky="w", padx=12, pady=4)
        ttk.Spinbox(fr, from_=0, to=10000, increment=1, width=7, textvariable=self.v_free).pack(side="left")
        ttk.Label(fr, text="ГБ на диске (иначе новые файлы не качаются)", foreground="#666").pack(
            side="left", padx=6)
        r += 1
        ttk.Checkbutton(s, text="Запускать при входе в Windows", variable=self.v_auto,
                        command=self._sync_hide).grid(row=r, column=1, columnspan=2, sticky="w", padx=12, pady=(10, 2))
        r += 1
        self.c_hide = ttk.Checkbutton(s, text="Не показывать окно при автозапуске (только значок в трее)",
                                      variable=self.v_hide)
        self.c_hide.grid(row=r, column=1, columnspan=2, sticky="w", padx=(32, 12), pady=2)
        self._sync_hide()
        r += 1
        ttk.Checkbutton(s, text="Будить домашний компьютер при запуске", variable=self.v_wake).grid(
            row=r, column=1, columnspan=2, sticky="w", padx=12, pady=2)
        r += 1
        ttk.Checkbutton(s, text="Проверять обновления на GitHub и предлагать обновиться", variable=self.v_upd).grid(
            row=r, column=1, columnspan=2, sticky="w", padx=12, pady=2)
        r += 1
        ttk.Label(s, text="Ветка обновлений:").grid(row=r, column=0, sticky="w", padx=12, pady=4)
        ub = ttk.Frame(s)
        ub.grid(row=r, column=1, columnspan=2, sticky="w", padx=12, pady=4)
        ttk.Entry(ub, textvariable=self.v_branch, width=18).pack(side="left")
        ttk.Label(ub, text=f"пусто — {updater.default_branch()}", foreground="#666").pack(side="left", padx=6)
        ttk.Button(ub, text="Проверить обновления", command=lambda: self.check_update(manual=True)).pack(side="left")
        r += 1
        self._fluid(ttk.Label(s, textvariable=self.v_updmsg, foreground="#666", wraplength=560)).grid(
            row=r, column=1, columnspan=2, sticky="w", padx=12)
        r += 1
        b = ttk.Frame(s)
        b.grid(row=r, column=1, columnspan=2, sticky="w", padx=12, pady=12)
        ttk.Button(b, text="Сохранить", command=self.save_settings).pack(side="left")
        ttk.Button(b, text="Проверить связь", command=self.test_conn).pack(side="left", padx=6)
        r += 1
        self._fluid(ttk.Label(s, textvariable=self.v_test, wraplength=440)).grid(row=r, column=1, columnspan=2, sticky="w", padx=12)
        r += 1
        note = ttk.Label(s, text="Закрытие окна оставляет программу в трее (значок у часов; в Windows 11 он может "
                          "быть спрятан под стрелкой ^ — его можно перетащить на панель). Выход — правой кнопкой "
                          "по значку → «Выход».", foreground="#666", wraplength=640)
        self._fluid(note).grid(
            row=r, column=0, columnspan=3, sticky="w", padx=12, pady=(12, 0))
        r += 1
        self._fluid(ttk.Label(s, text=f"Настройки: {self.cfg.path}", foreground="#999", wraplength=640)).grid(
            row=r, column=0, columnspan=3, sticky="w", padx=12, pady=(12, 0))
        r += 1
        ttk.Label(s, text=f"photocloud-backup {VERSION}", foreground="#999").grid(
            row=r, column=0, columnspan=3, sticky="sw", padx=12, pady=12)
        s.rowconfigure(r, weight=1)
        self._token_hint()

    def _sync_hide(self) -> None:
        self.c_hide.state(["!disabled"] if self.v_auto.get() else ["disabled"])

    def _token_hint(self) -> None:
        self.l_token.configure(text="Токен сохранён (зашифрован). Оставьте поле пустым, чтобы не менять."
                               if self.cfg.token else "Токен выдаёт администратор: Админка → Бэкап → Новый клиент.")

    @staticmethod
    def _fluid(lbl):
        """Перенос строк по ширине окна: растянули окно — текст стал шире, сузили — переносится."""
        parent = lbl.master

        def fit(_e=None):
            w = parent.winfo_width() - lbl.winfo_x() - 16
            try:
                cur = int(float(str(lbl.cget("wraplength")) or 0))
            except ValueError:
                cur = 0
            if w > 150 and abs(w - cur) > 4:          # без лишних перерисовок (и без зацикливания)
                lbl.configure(wraplength=w)

        parent.bind("<Configure>", fit, add="+")
        lbl.bind("<Map>", fit, add="+")
        return lbl

    @staticmethod
    def _fmt_limit(v) -> str:
        v = float(v or 0)
        return str(int(v)) if v == int(v) else str(v)

    def apply_limit(self) -> None:
        try:
            v = float(self.v_limit.get().replace(",", "."))
        except ValueError:
            v = -1
        if not 0 <= v <= 10000:
            self.v_limit.set(self._fmt_limit(self.cfg.limit_mbps))
            return
        if v != self.cfg.limit_mbps:
            self.cfg.limit_mbps = v
            self.cfg.save()

    def _par(self) -> int:
        return parallel_of(self.cfg)

    def apply_parallel(self) -> None:
        """Меняется на лету: больше — новые загрузки начнутся сразу, меньше — по мере окончания текущих."""
        try:
            v = int(self.v_par.get().strip())
        except ValueError:
            v = 0
        if not 1 <= v <= PARALLEL_MAX:
            self.v_par.set(str(self._par()))
            return
        if v != self.cfg.parallel:
            self.cfg.parallel = v
            self.cfg.save()
            self.engine.ev.set()

    def pick_root(self) -> None:
        d = filedialog.askdirectory(title="Папка для бэкапа", initialdir=self.v_root.get() or str(Path.home()))
        if d:
            self.v_root.set(str(Path(d)))

    def _server(self) -> str | None:
        srv = self.v_server.get().strip().rstrip("/")
        if srv and "://" not in srv:
            srv = "https://" + srv
        local = srv.startswith(("http://localhost", "http://127.0.0.1"))
        if not (srv.startswith("https://") or local):
            messagebox.showerror("Бэкап", "Адрес сайта должен начинаться с https://", parent=self.root)
            return None
        return srv

    def save_settings(self) -> None:
        srv = self._server()
        if srv is None:
            return
        root = self.v_root.get().strip()
        if not root:
            messagebox.showerror("Бэкап", "Выберите папку для бэкапа", parent=self.root)
            return
        try:
            Path(root).mkdir(parents=True, exist_ok=True)
        except OSError as e:
            messagebox.showerror("Бэкап", f"Не создать папку: {e}", parent=self.root)
            return
        try:
            free_gb = float(self.v_free.get().replace(",", "."))
            if not 0 <= free_gb <= 100000:
                raise ValueError
        except ValueError:
            messagebox.showerror("Бэкап", "Свободное место: число ГБ, 0 — без ограничения", parent=self.root)
            return
        tok = self.v_token.get().strip()
        if not tok and not self.cfg.token:
            messagebox.showerror("Бэкап", "Вставьте токен", parent=self.root)
            return
        moved = self.cfg.root and Path(root) != Path(self.cfg.root)
        if moved and not messagebox.askyesno(
                "Бэкап", "Сменить папку бэкапа? Старая папка останется как есть; "
                         "в новую файлы будут скопированы заново (если там уже лежит бэкап — он будет проверен).",
                parent=self.root):
            return
        self.cfg.server, self.cfg.root = srv, root
        if tok:
            self.cfg.token = tok
        self.cfg.autostart, self.cfg.wake_on_start = self.v_auto.get(), self.v_wake.get()
        self.cfg.hide_on_autostart = self.v_hide.get()
        self.cfg.check_updates = self.v_upd.get()
        self.cfg.update_branch = self.v_branch.get().strip()
        # Persist the legacy unit so older clients and existing limits remain compatible.
        if free_gb != round(float(self.cfg.min_free_gb or 0) * 2**30 / 10**9, 2):
            self.cfg.min_free_gb = free_gb * 10**9 / 2**30
        try:
            self.cfg.save()
        except Exception as e:  # noqa: BLE001
            messagebox.showerror("Бэкап", f"Не удалось сохранить настройки в {self.cfg.path}:\n{type(e).__name__}: {e}",
                                 parent=self.root)
            return
        try:
            winutil.set_autostart(self.cfg.autostart, self.script)
        except OSError as e:
            messagebox.showwarning("Бэкап", f"Автозапуск не настроен: {e}", parent=self.root)
        self.v_token.set("")
        self._token_hint()
        self.v_server.set(srv)
        self.engine.reconfigure()
        self.v_test.set("Сохранено.")
        self.test_conn()

    # ------------------------------------------------------------ обновления

    def _branch(self) -> str:
        return (self.cfg.update_branch or "").strip() or updater.default_branch()

    def _auto_update(self) -> None:
        if self.cfg.check_updates:
            self.check_update(manual=False)
        self.root.after(6 * 3600 * 1000, self._auto_update)

    def check_update(self, manual: bool) -> None:
        branch = self._branch()
        if manual:
            self.v_updmsg.set(f"Проверяю ветку {branch}…")

        def run():
            try:
                remote = updater.remote_version(branch)
                err = ""
            except httpx.HTTPError as e:
                remote, err = None, type(e).__name__
            self.q.put(lambda: self._update_found(branch, remote, err, manual))

        threading.Thread(target=run, daemon=True).start()

    def _update_found(self, branch: str, remote: str | None, err: str, manual: bool) -> None:
        cur = updater.local_version()
        if err:
            self.v_updmsg.set(f"Не удалось проверить обновления: {err}")
            return
        if remote is None:
            self.v_updmsg.set(f"В ветке {branch} нет клиента бэкапа (или GitHub недоступен).")
            return
        if not updater.newer(remote):
            self.v_updmsg.set(f"Установлена последняя версия {cur} (ветка {branch}).")
            return
        self.v_updmsg.set(f"Доступна версия {remote} (сейчас {cur}).")
        if remote in self._offered and not manual:
            return                                       # уже предлагали — не надоедаем до следующего запуска
        self._offered.add(remote)
        self.show()
        if messagebox.askyesno("Photocloud — бэкап", f"Доступно обновление клиента: {remote} (сейчас {cur}).\n\n"
                               "Обновить сейчас? Программа перезапустится, копирование продолжится с того же места.",
                               parent=self.root):
            self.update_now(branch)

    def update_now(self, branch: str) -> None:
        self.v_updmsg.set("Скачиваю обновление…")
        hidden = self.root.state() == "withdrawn"

        def run():
            try:
                new = updater.apply(branch)
                self.q.put(lambda: self._restart(new, hidden))
            except Exception as e:  # noqa: BLE001
                import logging
                logging.getLogger("pcbackup").exception("обновление не удалось")
                msg = f"{type(e).__name__}: {e}"
                self.q.put(lambda: (self.v_updmsg.set(f"Обновление не удалось: {msg}"),
                                    messagebox.showerror("Бэкап", f"Обновление не удалось:\n{msg}", parent=self.root)))

        threading.Thread(target=run, daemon=True).start()

    def _restart(self, new: str, hidden: bool) -> None:
        import logging
        logging.getLogger("pcbackup").info("перезапуск после обновления до %s", new)
        self._closing = True
        self.engine.shutdown()
        if self.tray:
            try:
                self.tray.stop()
            except Exception:  # noqa: BLE001
                pass
        self.engine.join(10)
        updater.restart(hidden)
        self.root.destroy()

    def test_conn(self) -> None:
        srv = self._server()
        if srv is None:
            return
        tok = self.v_token.get().strip() or self.cfg.token
        self.v_test.set("Проверяю…")

        def run():
            api = Api(srv, tok)
            try:
                st = api.status()
                pc = {"up": "включён", "down": "выключен", "waking": "просыпается"}.get(st.get("pc"), st.get("pc"))
                msg = f"✔ Связь есть: «{st.get('name')}», сервер {st.get('server')}, компьютер {pc}."
            except AuthError as e:
                msg = f"✖ {e}"
            except PcOff:
                msg = "✔ Сервер отвечает, компьютер выключен."
            except httpx.HTTPError as e:
                msg = f"✖ Нет связи с сервером: {type(e).__name__}"
            finally:
                api.close()
            self.q.put(lambda: self.v_test.set(msg))

        threading.Thread(target=run, daemon=True).start()

    def open_root(self) -> None:
        if self.cfg.root:
            winutil.open_folder(self.cfg.root)

    def toggle_pause(self) -> None:
        if self.cfg.paused:
            self.engine.resume()
        else:
            self.engine.pause()
        self.tick(once=True)

    def show(self) -> None:
        self.root.deiconify()
        self.root.lift()
        self.root.focus_force()

    def hide(self) -> None:
        """Крестик — окно прячется совсем (и из панели задач); программа остаётся значком в трее.
        Значка нет (pystray не установлен) — прятать некуда: спрашиваем и закрываем программу."""
        if getattr(self, "_no_pystray", False):
            if messagebox.askyesno("Бэкап", "Значка в трее нет (не установлена библиотека pystray), поэтому "
                                   "свернуть в трей нельзя. Закрыть программу? Копирование остановится.",
                                   parent=self.root):
                self.quit()
            return
        self.root.withdraw()

    def quit(self) -> None:
        self._closing = True
        self.engine.shutdown()
        if self.tray:
            try:
                self.tray.stop()
                self._tray_thread.join(3)
            except Exception:  # noqa: BLE001
                pass
        self.engine.join(5)
        self.root.destroy()

    # ------------------------------------------------------------ трей

    def _start_tray(self) -> None:
        """Значок в трее (pystray). Важно для Windows: значок создаётся и работает в ОДНОМ своём
        потоке — его цикл сообщений видит только окна своего потока; если создать Icon в потоке
        окна, а run() вызвать в другом, значок висит или не появляется (pystray #94).
        Окно tkinter — в главном потоке; из меню значка команды идут в окно через очередь."""
        try:
            import pystray
        except ImportError:
            import logging
            logging.getLogger("pcbackup").error("нет библиотеки pystray (python: %s) — значка в трее не будет",
                                                sys.executable)
            self._no_pystray = True
            self.root.after(800, self._offer_pystray)
            return
        except Exception:  # noqa: BLE001 — библиотека есть, но не работает (нет системной части): без значка
            import logging
            logging.getLogger("pcbackup").exception("pystray не запустился — значка в трее не будет")
            self._no_pystray = True
            return
        self._no_pystray = False
        call = lambda fn: (lambda *_a: self.q.put(fn))        # noqa: E731 — из потока трея в поток окна
        self._tray_status = "Photocloud — бэкап"
        self._tray_menu = pystray.Menu(
            pystray.MenuItem(lambda _i: self._tray_status, None, enabled=False),      # состояние
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Открыть окно", call(self.show), default=True),        # и по щелчку по значку
            pystray.MenuItem(lambda _i: "Продолжить копирование" if self.cfg.paused else "Пауза",
                             call(self.toggle_pause)),
            pystray.MenuItem("Получить список файлов", call(self.engine.sync_now)),
            pystray.MenuItem("Разбудить домашний ПК", call(self.engine.wake_now)),
            pystray.MenuItem("Проверить хеши", call(self.engine.verify_now)),
            pystray.MenuItem("Открыть папку бэкапа", call(self.open_root)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Выход", call(self.quit)),
        )
        self._tray_imgs = {c: tray_image(c) for c in set(COLORS.values())}
        base = pystray.Icon
        if sys.platform == "win32":
            from pystray._util import win32 as w32

            class TrayIcon(base):
                def _on_notify(self, wparam, lparam):
                    # меню собираем заново прямо перед показом, в потоке значка: всегда свежее состояние
                    if lparam == w32.WM_RBUTTONUP:
                        try:
                            self._update_menu()
                        except Exception:  # noqa: BLE001
                            pass
                    return super()._on_notify(wparam, lparam)
            self._tray_cls = TrayIcon
        else:
            self._tray_cls = base
        self._tray_attempt = 0
        self._launch_tray()

    def _offer_pystray(self) -> None:
        """pystray не установлен в тот Python, которым запущена программа (часто — другой venv):
        предлагаем поставить прямо отсюда, тем же интерпретатором."""
        import subprocess
        self.show()
        cmd = [sys.executable, "-m", "pip", "install", dict(DEPS)["pystray"]]
        if not messagebox.askyesno(
                "Бэкап", "Для значка в трее нужна библиотека pystray, а в этом Python её нет:\n"
                         f"{sys.executable}\n\nУстановить сейчас?", parent=self.root):
            return

        def run():
            import logging
            lg = logging.getLogger("pcbackup")
            flags = 0x08000000 if sys.platform == "win32" else 0        # CREATE_NO_WINDOW
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=600, creationflags=flags)
                ok = r.returncode == 0
                lg.info("pip install pystray: %s\n%s", r.returncode, (r.stdout + r.stderr)[-2000:])
            except Exception as e:  # noqa: BLE001
                ok = False
                lg.error("pip install pystray: %s", e)

            def done():
                if ok:
                    import importlib
                    importlib.invalidate_caches()
                    self._start_tray()
                    if not self._no_pystray:
                        messagebox.showinfo("Бэкап", "Готово — значок появился в трее.", parent=self.root)
                        return
                messagebox.showerror("Бэкап", "Не получилось установить pystray. Выполните в командной строке:\n"
                                     + " ".join(f'"{c}"' if " " in c else c for c in cmd), parent=self.root)
            self.q.put(done)

        threading.Thread(target=run, daemon=True).start()

    def _launch_tray(self) -> None:
        """Не поднялся (бывает при автозапуске, пока панель задач ещё не готова) — снова через 15 с."""
        import logging
        lg = logging.getLogger("pcbackup")
        self._tray_attempt += 1
        img = self._tray_imgs[COLORS.get(self._last_state or "setup", COLORS["setup"])]

        def setup(ic):
            for i in range(120):                     # панель задач может появиться не сразу
                try:
                    ic.visible = True
                    lg.info("значок в трее показан (попытка %d)", self._tray_attempt)
                    return
                except Exception:  # noqa: BLE001
                    if i == 0:
                        lg.exception("значок в трее пока не показывается — повторяю")
                    time.sleep(5)

        def run():
            try:
                icon = self._tray_cls("photocloud-backup", img, self._tray_status[:120], self._tray_menu)
                self.tray = icon                     # создан в этом же потоке, где и run()
                icon.run(setup)
            except Exception:  # noqa: BLE001
                lg.exception("значок в трее не запустился (попытка %d)", self._tray_attempt)
                self.q.put(self._tray_failed)

        self._tray_thread = threading.Thread(target=run, name="tray", daemon=True)
        self._tray_thread.start()

    def _tray_failed(self) -> None:
        self.tray = None
        self.root.after(15000, self._launch_tray)

    def _tray_text(self, s: dict, state: str) -> str:
        t = TITLES.get(state, state)
        if state == "copying":
            if s["bytes"]:
                t += f" · {100 * s['have_bytes'] // s['bytes']}%"
            if s["speed"]:
                t += f" · {bitrate(s['speed'])}"
        elif state in ("done", "waiting") and s["files"]:
            t += f" · {num(s['have_files'])} из {num(s['files'])}"
        return "Бэкап: " + t

    # ------------------------------------------------------------ обновление

    def tick(self, once: bool = False) -> None:
        while not self._closing:
            try:
                self.q.get_nowait()()
            except queue.Empty:
                break
        if self._closing:
            return                               # «Выход» или перезапуск — окна уже нет
        s = self.engine.snapshot()
        state = "paused" if s["paused"] else s["state"]
        self.v_state.set(s["text"] if not s["paused"] else "Пауза")
        self.v_detail.set(s["detail"] if not s["paused"] else "Копирование остановлено, интернет не используется")
        if s["bytes"]:
            part = s["active_done"] if state == "copying" and s["current"] else 0  # большой файл — видно, что идёт
            self.bar["value"] = 1000 * min(s["bytes"], s["have_bytes"] + part) / s["bytes"]
            self.v_counts.set(f"Скопировано: {num(s['have_files'])} из {num(s['files'])} файлов · "
                              f"{human(s['have_bytes'])} из {human(s['bytes'])}")
        else:
            self.bar["value"] = 0
            self.v_counts.set("")
        if s["current"] and state == "copying":
            pct = f" — {100 * s['cur_done'] // max(1, s['cur_size'])}% из {human(s['cur_size'])}" if s["cur_size"] else ""
            wait = f" · ждёт данные с ПК {s['stall']} с" if s.get("stall") else ""
            more = s["active"] - 1
            more = f" · и ещё {more} {plural(more, 'файл', 'файла', 'файлов')} параллельно" if more > 0 else ""
            self.v_current.set(f"Файл: {s['current']}{pct}{wait}{more}")
        else:
            self.v_current.set("")
        if state == "copying" and s["speed"] > 0:
            self.v_speed.set(f"Скорость: {bitrate(s['speed'])} · осталось ≈ {eta(s['left_bytes'] / s['speed'])}"
                             + (f" · ошибок: {s['errors']}" if s["errors"] else ""))
        elif s["left_files"] and state != "done":
            self.v_speed.set(f"Осталось: {num(s['left_files'])} файлов, {human(s['left_bytes'])}"
                             + (f" · ошибок: {s['errors']}" if s["errors"] else ""))
        else:
            self.v_speed.set(f"Ошибок: {s['errors']}" if s["errors"] else "")
        if s["pending_delete"]:                    # кнопка видна и пока идёт копирование
            self.confirm.pack(fill="x", padx=12, pady=8)
        else:
            self.confirm.pack_forget()
        self.b_pause.configure(text="Продолжить" if s["paused"] else "Пауза")
        day = lambda ts: time.strftime("%d.%m.%Y", time.localtime(ts)) if ts else "—"     # noqa: E731
        bad = f" · повреждено и скачивается заново: {s['verify_bad']}" if s["verify_bad"] else ""
        if s["verifying"]:
            done_b = s["verify_bytes"] + s["verify_cur_done"]
            cur = ""
            if s["verify_cur"]:
                cur = f" · {s['verify_cur'].rsplit('/', 1)[-1]}"
                if s["verify_cur_size"] > 50 * 2**20:          # большой файл — видно, что идёт
                    cur += f" {100 * s['verify_cur_done'] // max(1, s['verify_cur_size'])}%"
            paused = " · на паузе" if s["paused"] else ""
            # скорость — по последним 30 с (отметки раз в тик окна), и сколько осталось
            now = time.monotonic()
            vs = self._vsamples
            if vs and done_b < vs[-1][1]:
                vs.clear()                                  # новая проверка — счёт с нуля
            vs.append((now, done_b))
            while len(vs) > 2 and now - vs[0][0] > 30:
                vs.popleft()
            pace = ""
            if not s["paused"] and now - vs[0][0] >= 3 and done_b > vs[0][1]:
                sp = (done_b - vs[0][1]) / (now - vs[0][0])
                pace = f" · {bitrate(sp)} · осталось ≈ {eta((s['verify_bytes_total'] - done_b) / sp)}"
            self.v_verify.set(f"Проверка хешей: {num(s['verify_done'])} из {num(s['verify_total'])} файлов, "
                              f"{human(done_b)} из {human(s['verify_bytes_total'])}{cur}{pace}{paused}{bad}")
        elif s["verify_last"]:
            self._vsamples.clear()
            self.v_verify.set(f"Проверка хешей: последняя {day(s['verify_last'])}, следующая {day(s['verify_next'])}{bad}")
        else:
            self.v_verify.set("")
        top = s["log"][0] if s["log"] else None
        if top != self._log_top:
            self._log_top = top
            self.logbox.configure(state="normal")
            self.logbox.delete("1.0", "end")
            for ts, kind, text, path in s["log"]:
                self.logbox.insert("end", f"{time.strftime('%d.%m %H:%M:%S', time.localtime(ts))}  "
                                          f"{KIND.get(kind, '')}{text}{'  ' + path if path else ''}\n")
            self.logbox.configure(state="disabled")
        if self.tray:
            text = self._tray_text(s, state)
            try:
                if state != self._last_state or s["paused"] != self._last_paused:
                    self.tray.icon = self._tray_imgs[COLORS.get(state, COLORS["setup"])]
                if text != self._tray_status:
                    self._tray_status = text
                    self.tray.title = text[:120]           # подсказка при наведении (Windows: до 127 символов)
                    if sys.platform != "win32":            # в Windows меню пересобирается при каждом показе
                        self.tray.update_menu()
            except Exception:  # noqa: BLE001 — значок не обновился: окно всё равно работает
                pass
        self._last_state, self._last_paused = state, s["paused"]
        if not once:
            self.root.after(700, self.tick)

    def run(self) -> None:
        self.root.mainloop()


# ======================================================================== запуск

def _ensure_deps() -> bool:
    """Нет httpx/pystray/pillow в этом Python — предложить поставить их тем же интерпретатором."""
    global httpx, Image, ImageDraw
    missing = [pip for mod, pip in DEPS if importlib.util.find_spec(mod) is None]
    if missing:
        root = tk.Tk()
        root.withdraw()
        py = Path(sys.executable)
        py = py.with_name("python.exe") if py.name.lower() == "pythonw.exe" and py.with_name("python.exe").exists() else py
        cmd = [str(py), "-m", "pip", "install", *missing]
        need_core = any(importlib.util.find_spec(m) is None for m in ("httpx", "PIL"))
        if messagebox.askyesno("Photocloud — бэкап", "Для работы нужны библиотеки: " + ", ".join(missing) +
                               f".\n\nУстановить их сейчас в этот Python?\n{py}\n\nЭто займёт около минуты."):
            w = tk.Toplevel(root)
            w.title(f"PhotoCloud — репликатор {VERSION}")
            ttk.Label(w, text="Устанавливаю библиотеки…", padding=24).pack()
            w.update()
            try:
                r = subprocess.run(cmd, capture_output=True, text=True, timeout=900,
                                   creationflags=0x08000000 if sys.platform == "win32" else 0)
                log.info("pip install %s: %s\n%s", " ".join(missing), r.returncode, (r.stdout + r.stderr)[-3000:])
                ok = r.returncode == 0
            except Exception as e:  # noqa: BLE001
                log.error("pip install: %s", e)
                ok = False
            w.destroy()
            if not ok:
                messagebox.showerror("Photocloud — бэкап", "Не получилось установить. Выполните в командной строке:\n"
                                     + " ".join(f'"{c}"' if " " in c else c for c in cmd))
            importlib.invalidate_caches()
        elif need_core:
            root.destroy()
            return False
        root.destroy()
    try:
        import httpx as _h
        from PIL import Image as _i, ImageDraw as _d
    except ImportError as e:
        log.error("нет библиотеки %s", e.name)
        return False
    httpx, Image, ImageDraw = _h, _i, _d
    return True


def main() -> None:
    d = app_dir()
    log_path = d / "backup.log"
    h = logging.handlers.RotatingFileHandler(log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[h], format="%(asctime)s %(levelname)s %(message)s")
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    log.info("старт %s: %s, python %s", VERSION, Path(__file__).resolve(), sys.executable)
    if "WindowsApps" in sys.executable or "PythonSoftwareFoundation" in sys.prefix:
        log.warning("Python из Microsoft Store: файлы в %%APPDATA%% он хранит в своей песочнице")

    threading.excepthook = lambda a: log.critical("ошибка в потоке %s", a.thread.name if a.thread else "?",
                                                  exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    if "--wait-pid" in sys.argv:             # перезапуск после обновления: ждём, пока старая копия выйдет
        try:
            winutil.wait_pid(int(sys.argv[sys.argv.index("--wait-pid") + 1]), 30)
        except (ValueError, IndexError):
            pass
    app = None
    show_pending = threading.Event()
    def request_show():
        show_pending.set()
        if app:
            app.q.put(app.show)
    inst = winutil.SingleInstance(d, request_show)
    import atexit
    atexit.register(inst.close)
    if not inst.acquire():
        log.info("уже запущен — показываю окно работающей копии")
        return                                   # уже запущен — показали его окно
    if "--tray" in sys.argv and "--wait-pid" not in sys.argv:
        # автозапуск: сразу после входа Windows ещё поднимает панель задач, сеть и OneDrive —
        # даём ей полминуты, иначе значок в трее и первые запросы могут не получиться
        log.info("автозапуск: жду 30 с, пока Windows догрузится")
        time.sleep(AUTOSTART_DELAY)
    if not _ensure_deps():
        return
    cfg = Config()
    script = Path(__file__).resolve()
    if cfg.autostart and cfg.server:
        try:
            winutil.set_autostart(True, script)  # файл могли перенести — путь в автозапуске обновляем
        except OSError:
            pass
    engine = Engine(cfg)
    engine.start()
    log.info("запуск, папка: %s", cfg.root or "—")
    app = App(cfg, engine, script, start_hidden="--tray" in sys.argv, log_path=log_path)
    if show_pending.is_set():
        app.q.put(app.show)
    try:
        app.run()
    finally:
        inst.close()
        engine.shutdown()


if __name__ == "__main__":
    main()
