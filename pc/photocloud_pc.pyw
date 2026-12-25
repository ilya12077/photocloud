"""Photocloud — клиент на ПК с архивом: удаляет в корзину Windows фото, помеченные в галерее «на удаление».

Один файл, двойной щелчок (откроется через pythonw, без консоли). Без автозапуска и без трея:
запустил, посмотрел, удалил, закрыл. Недостающие библиотеки (httpx, pillow, cryptography)
программа предложит поставить сама. Настройки и журнал — в %USERPROFILE%\\.photocloud-pc.

Вход на сервер — ключом в TPM этого ПК (ключ не извлекается из чипа):
1) в админке: «Клиенты» → «Агент основного ПК» → «Привязать» (окно на 10 минут);
2) программа присылает открытый ключ, кладёт подписанный файл в служебную папку шары
   (.photocloud\\ — скрытая), сервер читает его по сети и запоминает ключ;
3) дальше каждый сеанс открывается подписью ключа, каждый запрос подписан ключом сеанса,
   а отчёт об удалении — ещё и свежей подписью ключа TPM над точным списком файлов.

Перед удалением программа сама проверяет каждый файл на диске: путь внутри папки галереи,
размер, дата изменения и SHA-256 — как в момент пометки. Изменённый после пометки файл не удаляется.
Удаляет только в корзину; что удалить — выбираешь ты, глядя на превью.
"""
from __future__ import annotations

import os
import sys
import time
import traceback


def _boot_log(text: str) -> None:
    try:
        base = os.environ.get("USERPROFILE") if sys.platform == "win32" else \
            os.environ.get("XDG_CONFIG_HOME", os.path.join(os.path.expanduser("~"), ".config"))
        d = os.path.join(base or os.path.expanduser("~"), ".photocloud-pc" if sys.platform == "win32" else "photocloud-pc")
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "pc.log"), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + " " + text.rstrip() + "\n")
    except Exception:  # noqa: BLE001
        pass


sys.excepthook = lambda t, e, tb: _boot_log("CRITICAL программа упала:\n" + "".join(traceback.format_exception(t, e, tb)))

import base64
import concurrent.futures
import datetime
import hashlib
import hmac
import importlib
import importlib.util
import io
import json
import logging
import logging.handlers
import queue
import re
import shutil
import socket
import subprocess
import threading
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

try:
    import httpx
except ImportError:
    httpx = None
try:
    from PIL import Image, ImageTk
except ImportError:
    Image = ImageTk = None
try:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
except ImportError:
    ec = None

VERSION = "1.2.33"           # по этой строке программа сравнивает себя с версией на GitHub
DEPS = (("watchdog", "watchdog==7.1.1"), ("httpx", "httpx==0.29.0"), ("PIL", "pillow==13.0.0"), ("cryptography", "cryptography==50.0.2"))
KEY_NAME = "photocloud-pc"
APP = "PhotoCloud — клиент ПК"
IS_WIN = sys.platform == "win32"
log = logging.getLogger("pcclient")


import sqlite3
from contextlib import closing


def app_dir() -> Path:
    if IS_WIN:
        d = Path(os.environ.get("USERPROFILE") or Path.home()) / ".photocloud-pc"
    else:
        d = Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "photocloud-pc"
    d.mkdir(parents=True, exist_ok=True)
    return d


class Config:
    FIELDS = ("server", "root", "client_id", "key_type", "fp")

    def __init__(self):
        self.path = app_dir() / "config.json"
        self.server = self.root = self.client_id = self.key_type = self.fp = ""
        self.updates = True                              # проверять обновления при запуске
        try:
            d = json.loads(self.path.read_text(encoding="utf-8"))
            for k in self.FIELDS:
                if isinstance(d.get(k), str):
                    setattr(self, k, d[k])
            if isinstance(d.get("updates"), bool):
                self.updates = d["updates"]
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        d = {k: getattr(self, k) for k in self.FIELDS}
        d["updates"] = self.updates
        tmp.write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)


def b64e(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def b64d(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def human(n: int) -> str:
    for u in ("Б", "КБ", "МБ", "ГБ", "ТБ"):
        if n < 1000 or u == "ТБ":
            return f"{n:.0f} {u}" if u == "Б" else f"{n:.1f} {u}".replace(".", ",")
        n /= 1000
    return str(n)


# ======================================================================== ключ (TPM)
# Windows CNG: «Microsoft Platform Crypto Provider» — ключи в TPM, наружу не выдаются.
# Нет TPM 2.0 — можно (с предупреждением) «Microsoft Software Key Storage Provider»: ключ
# не экспортируемый, но лежит в профиле Windows, а не в чипе. На Linux (только для проверки
# программы) — ключ в файле.

class KeyError_(Exception):
    pass


if IS_WIN:
    import ctypes
    import winreg
    from ctypes import wintypes

    _nc = ctypes.WinDLL("ncrypt")
    _H = ctypes.c_size_t
    _ok = lambda r: (r & 0xFFFFFFFF) == 0  # noqa: E731
    NTE_BAD_KEYSET = 0x80090016
    PROVIDERS = {"tpm": "Microsoft Platform Crypto Provider", "software": "Microsoft Software Key Storage Provider"}

    class NKey:
        def __init__(self, kind: str, create: bool):
            self.kind = kind
            self.prov, self.key = _H(), _H()
            r = _nc.NCryptOpenStorageProvider(ctypes.byref(self.prov), PROVIDERS[kind], 0)
            if not _ok(r):
                raise KeyError_(f"хранилище ключей «{PROVIDERS[kind]}» недоступно (0x{r & 0xFFFFFFFF:08X})")
            r = _nc.NCryptOpenKey(self.prov, ctypes.byref(self.key), KEY_NAME, 0, 0)
            if not _ok(r):
                if (r & 0xFFFFFFFF) != NTE_BAD_KEYSET or not create:
                    raise KeyError_(f"ключ не открылся (0x{r & 0xFFFFFFFF:08X})")
                r = _nc.NCryptCreatePersistedKey(self.prov, ctypes.byref(self.key), "ECDSA_P256", KEY_NAME, 0, 0)
                if not _ok(r):
                    raise KeyError_(f"ключ не создался (0x{r & 0xFFFFFFFF:08X}) — нет TPM 2.0 с ECC P-256?")
                r = _nc.NCryptFinalizeKey(self.key, 0)
                if not _ok(r):
                    raise KeyError_(f"ключ не создался (0x{r & 0xFFFFFFFF:08X})")
                log.info("создан ключ %s в «%s»", KEY_NAME, PROVIDERS[kind])

        def public_raw(self) -> bytes:
            n = wintypes.DWORD()
            _nc.NCryptExportKey(self.key, 0, "ECCPUBLICBLOB", None, None, 0, ctypes.byref(n), 0)
            buf = ctypes.create_string_buffer(n.value)
            r = _nc.NCryptExportKey(self.key, 0, "ECCPUBLICBLOB", None, buf, n, ctypes.byref(n), 0)
            if not _ok(r):
                raise KeyError_(f"открытый ключ не прочитался (0x{r & 0xFFFFFFFF:08X})")
            blob = buf.raw[:n.value]
            cb = int.from_bytes(blob[4:8], "little")          # BCRYPT_ECCKEY_BLOB: magic, cbKey, X, Y
            return blob[8:8 + 2 * cb]

        def sign(self, message: bytes) -> bytes:
            """Подпись r||s над SHA-256 сообщения — подписывает сам TPM."""
            digest = hashlib.sha256(message).digest()
            hb = ctypes.create_string_buffer(digest, len(digest))
            n = wintypes.DWORD()
            sig = ctypes.create_string_buffer(256)
            r = _nc.NCryptSignHash(self.key, None, hb, len(digest), sig, 256, ctypes.byref(n), 0)
            if not _ok(r):
                raise KeyError_(f"подпись не удалась (0x{r & 0xFFFFFFFF:08X})")
            return sig.raw[:n.value]

        def delete(self) -> None:
            _nc.NCryptDeleteKey(self.key, 0)
            self.key = _H()

    def open_key(kind: str, create: bool):
        return NKey(kind, create)

    def machine_guid() -> str:
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                                winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
                return str(winreg.QueryValueEx(k, "MachineGuid")[0])
        except OSError:
            return ""

    def share_path(name: str) -> str:
        """Локальная папка общей папки Windows по её имени (реестр LanmanServer\\Shares)."""
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Services\LanmanServer\Shares") as k:
                i = 0
                while True:
                    try:
                        vname, val, _t = winreg.EnumValue(k, i)
                    except OSError:
                        return ""
                    i += 1
                    if vname.lower() == name.lower():
                        for line in val if isinstance(val, list) else str(val).split("\0"):
                            if line.lower().startswith("path="):
                                return line[5:]
        except OSError:
            return ""

    def set_hidden(p: Path) -> None:
        ctypes.windll.kernel32.SetFileAttributesW(str(p), 0x2)

    class _SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT), ("pFrom", wintypes.LPCWSTR),
                    ("pTo", wintypes.LPCWSTR), ("fFlags", ctypes.c_ushort), ("fAnyOperationsAborted", wintypes.BOOL),
                    ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR)]

    def to_recycle_bin(paths: list[Path]) -> str:
        """Пачку файлов — в корзину (можно восстановить) одним вызовом SHFileOperation с FOF_ALLOWUNDO:
        по одному файлу это в разы дольше. Если в корзину нельзя (файл больше её размера, корзина
        отключена) — FOF_WANTNUKEWARNING: Windows спросит, а не удалит молча.
        -> пояснение ошибки или ""; что удалилось, вызывающий проверяет сам (файла больше нет)."""
        buf = ctypes.create_unicode_buffer("\0".join(str(p) for p in paths) + "\0\0")
        op = _SHFILEOPSTRUCTW(None, 3, ctypes.cast(buf, wintypes.LPCWSTR), None,
                              0x40 | 0x10 | 0x4 | 0x400 | 0x4000, False, None, None)
        r = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if op.fAnyOperationsAborted:
            return "отменено"
        return f"не удалось отправить в корзину (код {r})" if r else ""

    def open_folder(p: Path) -> None:
        os.startfile(str(p))  # noqa: S606
else:
    class FileKey:
        """ТОЛЬКО ДЛЯ ПРОВЕРКИ НА LINUX: ключ в файле."""

        def __init__(self, kind: str, create: bool):
            self.kind, self.path = kind, app_dir() / "test-key.pem"
            if self.path.exists():
                self.k = serialization.load_pem_private_key(self.path.read_bytes(), None)
            elif create:
                self.k = ec.generate_private_key(ec.SECP256R1())
                self.path.write_bytes(self.k.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                                           serialization.NoEncryption()))
            else:
                raise KeyError_("нет ключа")

        def public_raw(self) -> bytes:
            n = self.k.public_key().public_numbers()
            return n.x.to_bytes(32, "big") + n.y.to_bytes(32, "big")

        def sign(self, message: bytes) -> bytes:
            r, s = decode_dss_signature(self.k.sign(message, ec.ECDSA(hashes.SHA256())))
            return r.to_bytes(32, "big") + s.to_bytes(32, "big")

        def delete(self) -> None:
            self.path.unlink(missing_ok=True)

    def open_key(kind: str, create: bool):
        return FileKey(kind, create)

    def machine_guid() -> str:
        try:
            return Path("/etc/machine-id").read_text().strip()
        except OSError:
            return ""

    def share_path(name: str) -> str:
        return os.environ.get("PHOTOCLOUD_TEST_ROOT", "")

    def set_hidden(p: Path) -> None:
        pass

    def to_recycle_bin(paths: list[Path]) -> str:
        trash = app_dir() / "trash"
        trash.mkdir(exist_ok=True)
        for p in paths:
            shutil.move(str(p), str(trash / f"{time.time_ns()}-{p.name}"))
        return ""

    def open_folder(p: Path) -> None:
        subprocess.Popen(["xdg-open", str(p)])



def recycle_with_fallback(ready, recycle, validate, should_stop):
    """Корзина Windows: не больше трёх попыток на файл (пачка, половина, одиночно).

    После каждого вызова проверяем реально удалённые файлы. Ошибка группы не
    переносится на элементы: о конкретной ошибке сообщаем после одиночного
    отказа. Перед повторами заново валидируем исходные файлы.
    """
    gone, failed = [], []

    def attempt(batch):
        if not batch:
            return []
        if should_stop():
            return [(item, path, "остановлено") for item, path in batch]
        try:
            error = recycle([path for item, path in batch]) or ""
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        remain = []
        for item, path in batch:
            try:
                still_exists = path.exists()
            except OSError as exc:
                still_exists = True
                reason = f"не удалось проверить результат: {type(exc).__name__}: {exc}"
            else:
                reason = error or "Windows оставила файл на месте"
            if still_exists:
                remain.append((item, path, reason))
            else:
                gone.append(item)
        return remain

    def revalidate(group):
        verified = []
        for item, _path, _reason in group:
            if should_stop():
                failed.append((item["path"], "остановлено"))
                continue
            try:
                state, path, note = validate(item)
            except Exception as exc:
                failed.append((item["path"], f"ошибка перепроверки: {type(exc).__name__}: {exc}"))
                continue
            if state != "ok" or path is None:
                failed.append((item["path"], note or "файл изменён"))
            else:
                verified.append((item, path))
        return verified

    pending = attempt(ready)
    if not pending:
        return gone, failed
    if should_stop() or any(why == "отменено" for _item, _path, why in pending):
        failed.extend((item["path"], why) for item, _path, why in pending)
        return gone, failed

    # Вторая попытка — только неудавшиеся файлы, двумя подгруппами.
    step = max(1, (len(pending) + 1) // 2)
    second_pending = []
    for start in range(0, len(pending), step):
        if should_stop():
            failed.extend((item["path"], "остановлено") for item, _, _ in pending[start:])
            break
        second_pending.extend(attempt(revalidate(pending[start:start + step])))
    if should_stop():
        failed.extend((item["path"], "остановлено") for item, _, _ in second_pending)
        return gone, failed

    # Последний раз — каждый файл отдельно; дальше никаких повторов.
    for item, path, reason in second_pending:
        if should_stop() or reason == "отменено":
            failed.append((item["path"], "остановлено" if should_stop() else reason))
            continue
        for bad, _path, why in attempt(revalidate([(item, path, reason)])):
            failed.append((bad["path"], why))
    return gone, failed

def plan_action_groups(sizes, outer_width, padding=12, gap=8, row_gap=6):
    """Координаты групп в независимых строках; общих колонок между строками нет.

    sizes: (ширина, высота) каждой группы. Возвращает (геометрия, высота панели).
    При очень узком окне ширина группы не обрезается: вызывающий должен
    установить минимальную ширину окна не меньше самой широкой группы.
    """
    available = max(1, int(outer_width) - 2 * padding)
    x, y, row_height = padding, 0, 0
    positions = []
    for width, height in sizes:
        width, height = int(width), int(height)
        if x > padding and x + width > padding + available:
            x, y = padding, y + row_height + row_gap
            row_height = 0
        positions.append((x, y, width, height))
        x += width + gap
        row_height = max(row_height, height)
    return positions, y + row_height + row_gap + 8


# ======================================================================== сервер

def pair_message(nonce: str, pub: str) -> bytes:
    return f"photocloud-pair\n{nonce}\n{pub}".encode()


def session_message(cid: str, eph: str, ts: int, guid: str) -> bytes:
    return f"photocloud-session\n{cid}\n{eph}\n{ts}\n{guid}".encode()


def delete_message(sid: str, ts: int, items: list) -> bytes:
    return ("photocloud-delete\n" + sid + "\n" + str(ts) + "\n"
            + json.dumps(items, ensure_ascii=False, sort_keys=True, separators=(",", ":"))).encode()


class NotPaired(Exception):
    pass


class ServerError(Exception):
    pass


class Api:
    """Сеанс с сервером: открывается подписью ключа TPM над одноразовым ключом ECDH,
    дальше каждый запрос подписан ключом сеанса (HMAC)."""

    def __init__(self, cfg: Config, key):
        self.cfg, self.key = cfg, key
        self.c = httpx.Client(base_url=cfg.server, timeout=httpx.Timeout(60, connect=15),
                              headers={"user-agent": f"photocloud-pc/{VERSION}"})
        self.mu = threading.Lock()
        self.sid, self.skey, self.exp, self.ctr = "", b"", 0, 0

    def close(self) -> None:
        self.c.close()

    def _session(self) -> None:
        mine = ec.generate_private_key(ec.SECP256R1())
        n = mine.public_key().public_numbers()
        eph_raw = n.x.to_bytes(32, "big") + n.y.to_bytes(32, "big")
        eph, ts, guid = b64e(eph_raw), int(time.time()), machine_guid()
        sig = b64e(self.key.sign(session_message(self.cfg.client_id, eph, ts, guid)))
        r = self.c.post("/api/pc/session", json={"id": self.cfg.client_id, "eph": eph, "ts": ts, "guid": guid, "sig": sig})
        if r.status_code in (401, 403):
            err = _err(r)
            if "не привязан" in err:
                raise NotPaired(err)
            raise ServerError(err)
        if r.status_code != 200:
            raise ServerError(f"сервер: {r.status_code} {_err(r)}")
        d = r.json()
        srv = b64d(d["eph"])
        peer = ec.EllipticCurvePublicNumbers(int.from_bytes(srv[:32], "big"), int.from_bytes(srv[32:], "big"),
                                             ec.SECP256R1()).public_key()
        shared = mine.exchange(ec.ECDH(), peer)
        self.skey = HKDF(algorithm=hashes.SHA256(), length=32, salt=eph_raw + srv,
                         info=b"photocloud-pc-session").derive(shared)
        self.sid, self.exp, self.ctr = d["sid"], int(d["exp"]), 0
        log.info("сеанс открыт до %s", time.strftime("%H:%M", time.localtime(self.exp)))

    def call(self, method: str, path: str, body: dict | None = None, _again: bool = True, *, sign_body=None):
        with self.mu:
            if not self.sid or time.time() > self.exp - 60:
                self._session()
            self.ctr += 1
            sid, skey, ctr = self.sid, self.skey, self.ctr
        if sign_body is not None:
            body = sign_body(sid)
        data = json.dumps(body, ensure_ascii=False).encode() if body is not None else b""
        ts = int(time.time())
        msg = f"{method}\n{path}\n{hashlib.sha256(data).hexdigest()}\n{ts}\n{ctr}".encode()
        h = {"x-pc-sid": sid, "x-pc-ts": str(ts), "x-pc-ctr": str(ctr),
             "x-pc-mac": hmac.new(skey, msg, hashlib.sha256).hexdigest()}
        if body is not None:
            h["content-type"] = "application/json"
        # Подтверждение большого видео может требовать длительного чтения
        # исходника по SMB, поэтому не обрываем его через 60 секунд.
        timeout = (3600 if path == "/api/pc/uploads/complete" else
                   5 if path == "/api/pc/uploads/progress" else
                   300 if path.startswith("/api/pc/uploads/") and path.endswith("/thumb") else 60)
        r = self.c.request(method, path, content=data if body is not None else None,
                           headers=h, timeout=timeout)
        if r.status_code == 401 and _again:          # сеанс истёк или сервер перезапускался — новый сеанс
            with self.mu:
                self.sid = ""
            return self.call(method, path, body, False, sign_body=sign_body)
        return r


def _err(r) -> str:
    try:
        d = r.json()
        return str(d.get("error") or d.get("detail") or r.status_code)
    except ValueError:
        return f"HTTP {r.status_code}"


# ======================================================================== проверка файлов

def safe_rel(rel: str) -> list[str]:
    parts = rel.split("/")
    if not rel or any(p in ("", ".", "..") or "\\" in p or ":" in p or "\x00" in p for p in parts):
        raise ValueError("недопустимый путь")
    return parts


def check_file(root: Path, item: dict) -> tuple[str, Path | None, str]:
    """Быстрая проверка перед удалением: путь, обычный файл, размер и mtime."""
    import stat
    try:
        p = root.joinpath(*safe_rel(item["path"]))
        if root.resolve() not in p.resolve(strict=False).parents:
            return "bad", None, "путь ведёт за пределы папки галереи"
    except (ValueError, OSError) as e:
        return "bad", None, str(e)
    try:
        st = p.lstat()
    except FileNotFoundError:
        return "missing", p, "файла уже нет"
    except OSError as e:
        return "bad", p, f"не читается: {e}"
    if (not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400
            or st.st_nlink != 1):
        return "bad", p, "не обычный файл или ссылка"
    if st.st_size != item["size"] or int(st.st_mtime) != item["mtime"]:
        return "changed", p, "файл изменили после пометки (размер или дата)"
    return "ok", p, "проверен: размер и дата"

def restore_path(root: Path, rel: str, restored: bool = False) -> Path:
    """Reject Windows aliases, links/junctions and all service subtrees as originals."""
    import stat
    parts = safe_rel(rel)
    if not restored and parts[0].lower() in ("restored", ".photocloud"):
        raise ValueError("служебная папка не может быть оригиналом")
    p = root.absolute()
    for part in (["Restored"] if restored else []) + parts:
        if (part.endswith((".", " ")) or any(ord(c) < 32 for c in part)
                or any(c in part for c in '<>"|?*')
                or part.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", "CLOCK$", "CONIN$", "CONOUT$"}
                or re.fullmatch(r"(?i)(COM|LPT)[0-9¹²³](?:\..*)?", part)):
            raise ValueError("недопустимое имя Windows")
        st = p.lstat()
        if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
            raise ValueError("ссылки и точки повторного анализа запрещены")
        p /= part
    st = p.lstat()
    if not stat.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400 or st.st_nlink != 1:
        raise ValueError("нужен обычный файл без ссылок")
    if root.resolve() not in p.resolve().parents:
        raise ValueError("путь вне галереи")
    return p


def restore_digest(path: Path, progress=None) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
            if progress:
                progress(f.tell())
    return h.hexdigest()


def apply_restored(root: Path, item: dict) -> bool:
    """Apply one fresh server record. A repeated run is safe after a lost HTTP reply.

    Restored is untrusted. Copy to a private sibling, hash THAT copy, then replace.
    Keep the damaged original in a private recovery directory outside the share.
    Archive directory ACLs must exclude untrusted local writers.
    """
    import tempfile
    good, bad = item.get("sha_good"), item.get("sha_bad")
    if not isinstance(good, str) or not re.fullmatch("[0-9a-f]{64}", good):
        raise ValueError("нет эталонного SHA-256")
    dst = restore_path(root, item["path"])
    before = dst.stat()
    actual = restore_digest(dst)
    if actual == good:
        return False  # replacement succeeded previously; only server acknowledgement remains
    if not isinstance(bad, str) or not re.fullmatch("[0-9a-f]{64}", bad) or actual != bad:
        raise ValueError("оригинал изменён либо нет хеша повреждённого файла; замена запрещена")
    if before.st_size != item["size"] or int(before.st_mtime) != int(item["mtime"]):
        raise ValueError("размер или дата оригинала изменились")
    src = restore_path(root, item["restored"], restored=True)
    recovery = app_dir() / "replaced-originals"
    recovery.mkdir(parents=True, exist_ok=True)
    # Exclusive temporary files: never follow an attacker-prepared target.
    stage = None
    try:
        with tempfile.NamedTemporaryFile(prefix="original-", suffix=".bak", dir=recovery, delete=False) as out:
            backup_name = out.name
            with dst.open("rb") as inp:
                shutil.copyfileobj(inp, out)
            out.flush()
            os.fsync(out.fileno())
        with tempfile.NamedTemporaryFile(prefix=".photocloud-restore-", suffix=".tmp", dir=dst.parent, delete=False) as out:
            stage = Path(out.name)
            with src.open("rb") as inp:
                remaining = item["size"]
                while remaining:
                    chunk = inp.read(min(4 * 1024 * 1024, remaining))
                    if not chunk:
                        raise ValueError("восстановленная копия короче ожидаемого")
                    out.write(chunk)
                    remaining -= len(chunk)
                if inp.read(1):
                    raise ValueError("восстановленная копия длиннее ожидаемого")
            out.flush()
            os.fsync(out.fileno())
        if restore_digest(stage) != good or stage.stat().st_size != item["size"]:
            raise ValueError("SHA-256 восстановленной копии не совпадает")
        if restore_digest(Path(backup_name)) != bad:
            raise ValueError("оригинал изменился при сохранении резервной копии")
        # Revalidate ancestors and original immediately before the atomic replacement.
        restore_path(root, item["restored"], restored=True)
        restore_path(root, item["path"])
        now = dst.stat()
        if (now.st_dev, now.st_ino, now.st_size, now.st_mtime_ns, now.st_ctime_ns) != (
                before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns
        ) or restore_digest(dst) != bad:
            raise ValueError("оригинал изменился во время проверки")
        os.utime(stage, (item["mtime"], item["mtime"]))
        with stage.open("r+b") as f:
            os.fsync(f.fileno())
        if os.name != "nt":
            fd = os.open(recovery, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        os.replace(stage, dst)
        if os.name != "nt":
            fd = os.open(dst.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        log.info("восстановлен %s; прежний оригинал: %s", item["path"], backup_name)
        return True
    finally:
        if stage is not None:
            stage.unlink(missing_ok=True)



def decode_upload_preview(raw):
    """Только маленькие серверные JPEG/WebP; оригинал никогда не декодируется здесь."""
    if not raw or len(raw) > 2 * 1024 * 1024:
        raise ValueError("недопустимый размер превью")
    with Image.open(io.BytesIO(raw), formats=("JPEG", "WEBP")) as im:
        if max(im.size) > 2048 or min(im.size) < 1:
            raise ValueError("недопустимое разрешение превью")
        return im.convert("RGB")


def import_uploaded(root: Path, item: dict, destination_folder: str = "", progress=None,
                    reserve=None, fixed_destination=None, verify_progress=None, verified=None) -> str:
    """Без перезаписи импортировать подтверждённую сервером копию из Restored.

    После fsync перечитываем записанный файл. В галерею публикуется тот же
    файл через hardlink без перезаписи. При ошибке исходник остаётся в Restored.
    """
    import stat
    import tempfile

    ident = item.get("id", "")
    if not isinstance(ident, str) or not re.fullmatch("[0-9a-f]{32}", ident):
        raise ValueError("неверный номер загрузки")
    name, staged = item.get("name", ""), item.get("staged", "")
    if not isinstance(name, str) or len(name) > 200 or not isinstance(staged, str):
        raise ValueError("неверное имя загрузки")
    parts = safe_rel(staged)
    if len(parts) != 3 or parts[0] != "PhotoCloud-Uploads" or parts[1] != ident:
        raise ValueError("копия не в служебной папке загруженных")
    # Сервер не является источником доверия для путей и типов файлов.
    if safe_rel(name) != [name] or parts[2] != name:
        raise ValueError("имя файла не совпадает с манифестом")
    if os.path.splitext(name)[1].lower() not in {
        ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".dng",
        ".mp4", ".mov", ".m4v", ".3gp", ".webm", ".mts", ".m2ts", ".avi", ".mpg", ".mpeg", ".vob"
    }:
        raise ValueError("разрешены только фото и видео")
    if (name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", "CLOCK$"}
            or re.fullmatch(r"(?i)(COM|LPT)[0-9¹²³](?:\..*)?", name)):
        raise ValueError("недопустимое имя файла")
    digest = item.get("sha", "")
    size = item.get("size")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        raise ValueError("сервер не прислал SHA-256")
    if not isinstance(size, int) or size < 1 or size > 4 * 1024**3:
        raise ValueError("неверный размер")

    src = restore_path(root, staged, restored=True)
    if src.stat().st_size != size:
        raise ValueError("файл в Restored не совпадает с серверной копией")

    folder = destination_folder if destination_folder is not None else item.get("folder", "")
    if not isinstance(folder, str) or len(folder) > 1500:
        raise ValueError("неверная папка")
    names = safe_rel(folder) if folder else []
    if len(names) > 24 or any(part.casefold() in ("restored", ".photocloud", "photocloud-uploads") for part in names):
        raise ValueError("служебная папка запрещена")
    base = root.resolve()
    parent = base
    for part in names:
        # Отдельная проверка для будущих путей: точки повторной обработки
        # и symlink/junction не должны позволять выход из архива.
        if (part.endswith((".", " ")) or any(ord(c) < 32 for c in part)
            or any(c in part for c in '<>"|?*')
            or part.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL", "CLOCK$"}
            or re.fullmatch(r"(?i)(COM|LPT)[0-9¹²³](?:\..*)?", part)):
            raise ValueError("недопустимое имя папки")
        parent = parent / part
        parent.mkdir(exist_ok=True)
        st = parent.lstat()
        if not stat.S_ISDIR(st.st_mode) or getattr(st, "st_file_attributes", 0) & 0x400:
            raise ValueError("папка — ссылка или точка повторного анализа")
    if parent.resolve() != base and base not in parent.resolve().parents:
        raise ValueError("путь вышел за пределы галереи")
    if name.endswith((".", " ")) or any(ord(c) < 32 or c in '<>"|?*' for c in name):
        raise ValueError("недопустимое имя файла")
    stem, ext = os.path.splitext(name)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(prefix=".photocloud-upload-", suffix=".tmp",
                                         dir=parent, delete=False) as out:
            temp = Path(out.name)
            copied = 0
            with src.open("rb") as f:
                while True:
                    part = f.read(4 * 1024 * 1024)
                    if not part:
                        break
                    copied += len(part)
                    if copied > size:
                        raise ValueError("изменён размер загруженного файла")
                    out.write(part)
                    if progress:
                        progress(copied)
            out.flush()
            os.fsync(out.fileno())
        os.utime(temp, (item["mtime"], item["mtime"]))
        def identity(path):
            st = path.lstat()
            return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns

        written = identity(temp)
        if verify_progress:
            verify_progress(0)
        if (copied != size or written[2] != size or restore_digest(temp, verify_progress) != digest
                or identity(temp) != written):
            raise ValueError("записанная копия не прошла проверку SHA-256")
        for index in range(1, 100):
            finalname = name if index == 1 else f"{stem} ({index}){ext}"
            candidate = parent / finalname
            relative = "/".join(names + [finalname])
            if fixed_destination is not None and relative != fixed_destination:
                continue
            try:
                st = candidate.lstat()
            except FileNotFoundError:
                # The durable server exclusion and local journal must exist
                # BEFORE the first visible gallery filename can be created.
                if reserve:
                    reserve(relative, False)
                if identity(temp) != written:
                    raise ValueError("копия изменилась после проверки")
                os.link(temp, candidate)
                if verified is not None:
                    verified(written)
                return relative
            if (stat.S_ISREG(st.st_mode) and not getattr(st, "st_file_attributes", 0) & 0x400
                    and st.st_nlink == 1 and st.st_size == size and restore_digest(candidate) == digest):
                existing = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
                if reserve:
                    reserve(relative, True)
                if verified is not None:
                    verified(existing)
                return relative
            if fixed_destination is not None:
                raise FileExistsError("зарегистрированный путь занят другим файлом")
        raise FileExistsError("слишком много файлов с одинаковым именем")
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)



# Durable journal of locally approved transfers. No server-provided command or
# arbitrary path is executed. Scope binds a record to the configured archive.
_upload_move_lock = threading.RLock()


def upload_journal(cfg, item=None, destination=None, remove=False, clear_destination=False):
    scope = json.dumps([cfg.server, cfg.client_id, cfg.root])
    with closing(sqlite3.connect(app_dir() / "uploads.db")) as con, con:
        con.execute("PRAGMA synchronous=FULL")
        con.execute("""CREATE TABLE IF NOT EXISTS approved (
            scope TEXT, id TEXT, item TEXT NOT NULL, destination TEXT,
            PRIMARY KEY(scope,id))""")
        if item is not None:
            if remove:
                con.execute("DELETE FROM approved WHERE scope=? AND id=?", (scope,item["id"]))
            elif clear_destination:
                con.execute("UPDATE approved SET destination=NULL WHERE scope=? AND id=?",
                            (scope, item["id"]))
            else:
                con.execute("""INSERT INTO approved VALUES(?,?,?,?)
                    ON CONFLICT(scope,id) DO UPDATE SET item=excluded.item,
                    destination=COALESCE(excluded.destination,approved.destination)""",
                    (scope,item["id"],json.dumps(item,ensure_ascii=False),destination))
        if item is not None:
            return []  # write-only callers do not need to rescan the journal
        return [(json.loads(raw),dst) for raw,dst in con.execute(
            "SELECT item,destination FROM approved WHERE scope=?", (scope,))]


def upload_stamp(path):
    st = path.lstat()
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_nlink)


def prepare_upload(cfg, item, destination=None, progress=None, approved=None, api=None, verify_progress=None):
    """Bind the verified local copy to its journalled destination."""
    if approved is None:
        approved = {i["id"]:(i,dst) for i,dst in upload_journal(cfg)}
    saved = approved.get(item["id"])
    if saved is not None:
        if saved[0]["sha"] != item["sha"]:
            raise ValueError("загрузка изменилась после подтверждения")
        item, destination = saved
    root = Path(cfg.root)
    if safe_rel(item["staged"]) != ["PhotoCloud-Uploads",item["id"],item["name"]]:
        raise ValueError("неверный путь временной копии")
    try:
        src = restore_path(root,item["staged"],restored=True)
        source_stamp = upload_stamp(src)
    except FileNotFoundError:
        src, source_stamp = None, None
    attempted = destination

    def reserve_path(path, reuse):
        nonlocal attempted
        if api is None:
            raise ServerError("для переноса требуется соединение с сервером")
        upload_journal(cfg,item,path)
        attempted = path
        response = api.call("POST","/api/pc/uploads/reserve",
                            {"id":item["id"],"sha":item["sha"],"destination":path,"reuse":reuse})
        if response.status_code != 200 or not response.json().get("ok") or response.json().get("destination") != path:
            raise ServerError(_err(response))

    def release_path(path):
        if api is None or path is None:
            return
        response = api.call("POST", "/api/pc/uploads/release",
                            {"id":item["id"],"sha":item["sha"],"destination":path})
        if response.status_code != 200 or not response.json().get("ok"):
            raise ServerError(_err(response))
        upload_journal(cfg,item,clear_destination=True)
        if approved is not None:
            approved[item["id"]] = (item, None)

    dst = None
    if destination is not None:
        try:
            dst = restore_path(root,destination)
        except FileNotFoundError:
            pass  # interrupted after reservation, before the exclusive link
    if dst is None:
        if src is None:
            raise FileNotFoundError("временная копия отсутствует")
        if saved is None:
            upload_journal(cfg,item)
        checked = []
        try:
            destination = import_uploaded(root,item,item["folder"],progress=progress,
                                          reserve=reserve_path,fixed_destination=destination,
                                          verify_progress=verify_progress,verified=checked.append)
        except OSError:
            release_path(attempted)
            raise
        if upload_stamp(restore_path(root,item["staged"],restored=True)) != source_stamp:
            raise ValueError("временная копия изменилась при переносе")
        dst = restore_path(root,destination)
        destination_stamp = upload_stamp(dst)
        if checked != [destination_stamp[:4]]:
            raise ValueError("файл в галерее изменился после проверки")
    elif src is None and saved and saved[1] == destination:
        # Cleanup already happened. Only replay the notification, even if the
        # destination has since changed. The server must see the original SHA.
        return item, destination, None, None
    else:
        # A persisted receipt can bypass the server's SHA check on a replay.
        destination_stamp = upload_stamp(dst)
        matches = destination_stamp[2] == item["size"] and restore_digest(dst) == item["sha"]
        if upload_stamp(dst) != destination_stamp:
            raise ValueError("файл в галерее изменился; временная копия сохранена")
        if not matches:
            try:
                release_path(destination)
            except ServerError as exc:
                raise ValueError(f"Файл в галерее изменился; временная копия сохранена. {exc}") from exc
            raise ValueError("путь занят другим файлом; при повторе будет выбрано новое имя")
        if src is not None and (source_stamp[2] != item["size"]
                or restore_digest(src) != item["sha"] or upload_stamp(src) != source_stamp):
            raise ValueError("временная копия изменилась; не удаляем")
        reserve_path(destination, True)
    if destination_stamp[2] != item["size"]:
        raise ValueError("размер файла в галерее изменился")
    return item, destination, source_stamp, destination_stamp


def finish_upload(cfg, prepared):
    """Remove only the unchanged source. Keep the journal until notification succeeds."""
    item, destination, source_stamp, destination_stamp = prepared
    if source_stamp is None:
        return destination
    root = Path(cfg.root)
    dst = restore_path(root,destination)
    if upload_stamp(dst) != destination_stamp:
        raise ValueError("файл в галерее изменился после проверки; временная копия сохранена")
    try:
        src = restore_path(root,item["staged"],restored=True)
    except FileNotFoundError:
        pass
    else:
        if source_stamp is None or upload_stamp(src) != source_stamp:
            raise ValueError("временная копия изменилась; не удаляем")
        src.unlink()
        try:
            src.parent.rmdir()
        except OSError:
            pass
    return destination


def resume_upload(cfg, api, item, destination=None):
    with _upload_move_lock:
        prepared = prepare_upload(cfg,item,destination,api=api)
        item, destination = prepared[:2]
        finish_upload(cfg,prepared)
        response = api.call("POST","/api/pc/uploads/complete",
                            {"id":item["id"],"destination":destination})
        if response.status_code != 200 or not response.json().get("ok"):
            raise ServerError(_err(response))
        upload_journal(cfg,item,remove=True)
        return destination


def upload_batches(items, max_files=50, max_bytes=512*1024**2):
    batch, size = [], 0
    for item in items:
        n = item["size"]
        if batch and (len(batch) >= max_files or size+n > max_bytes):
            yield batch
            batch, size = [], 0
        batch.append(item)
        size += n
    if batch:
        yield batch


def move_upload_batch(cfg, api, items, progress=None, *, defer_report=False):
    """Complete local transfers before reporting them to the server."""
    update = progress or (lambda *args: None)
    done, failures, prepared = [], [], []
    with _upload_move_lock:
        approved = {i["id"]:(i,dst) for i,dst in upload_journal(cfg)}
        for item in items:
            try:
                update("Копирование",item,0)
                record = prepare_upload(cfg,item,progress=lambda n: update("Копирование",item,n),
                                        verify_progress=lambda n: update("Проверка SHA-256",item,n),
                                        approved=approved,api=api)
                finish_upload(cfg,record)
                prepared.append(record)
                done.append(item)
                update("Файл перенесён",item,0)
            except Exception as exc:
                log.exception("подготовка переноса %s",item["name"])
                failures.append((item,str(exc)))
                update("Ошибка подготовки",item,0)
        # The UI refresh worker drains the journal even after a restart.
        if defer_report or not prepared:
            return done, failures
        entries = [{"id":p[0]["id"],"destination":p[1]} for p in prepared]
        accepted, errors = {}, {}
        try:
            r = api.call("POST", "/api/pc/uploads/complete", {"items":entries}) if len(entries)>1 else None
            if r is not None and r.status_code == 200:
                data = r.json()
                accepted = {i["id"]:i["destination"] for i in data.get("completed",[])}
                errors = {i["id"]:i.get("reason","сервер отклонил файл") for i in data.get("errors",[])}
            elif r is not None and r.status_code != 400:
                raise ServerError(_err(r))
            else:
                # An older server only understands the single-file request.
                for entry in entries:
                    try:
                        r = api.call("POST", "/api/pc/uploads/complete", entry)
                        if r.status_code != 200 or not r.json().get("ok"):
                            raise ServerError(_err(r))
                        accepted[entry["id"]] = entry["destination"]
                    except Exception as exc:
                        errors[entry["id"]] = str(exc)
        except Exception as exc:
            log.exception("подтверждение пачки загрузок")
            for entry in entries:
                errors[entry["id"]] = str(exc)
        for record in prepared:
            item, destination = record[:2]
            try:
                if accepted.get(item["id"]) != destination:
                    raise ServerError(errors.get(item["id"],"нет подтверждения сервера"))
                upload_journal(cfg,item,remove=True)
                try:
                    # Only remove the now empty folder of this validated manifest.
                    parent = Path(cfg.root) / "Restored" / "PhotoCloud-Uploads" / item["id"]
                    if parent.resolve() == Path(cfg.root).resolve() / "Restored" / "PhotoCloud-Uploads" / item["id"]:
                        parent.rmdir()
                except OSError:
                    pass
            except Exception as exc:
                log.warning("перенесён %s, уведомление сервера отложено: %s",item["name"],exc)
                update("Перенесено, уведомление сервера отложено",item,0)
    return done, failures


def retry_approved_uploads(cfg,api):
    with _upload_move_lock:
        for batch in upload_batches([item for item,_ in upload_journal(cfg)]):
            move_upload_batch(cfg,api,batch)


# ======================================================================== обновление с GitHub
# Как у клиента бэкапа: последний коммит master, оттуда pc/photocloud_pc.pyw; если VERSION новее —
# файл проверяется (компилируется), подменяет этот, программа перезапускается.

REPO = "ilya12077/photocloud"
REMOTE_PATH = "pc/photocloud_pc.pyw"
SCRIPT = Path(__file__).resolve()
_VERSION_RE = re.compile(r'^VERSION = "([0-9][0-9A-Za-z.\-+]{0,30})"', re.M)


def _ver(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v)[:4]) or (0,)


def fetch_update() -> tuple[str, str, str] | None:
    """-> (версия, текст файла, коммит), если на GitHub версия новее; иначе None. Сбой — исключение."""
    with httpx.Client(timeout=httpx.Timeout(30, connect=10), follow_redirects=True,
                      headers={"user-agent": f"photocloud-pc/{VERSION}"}) as c:
        r = c.get(f"https://api.github.com/repos/{REPO}/commits/master", headers={"accept": "application/vnd.github.sha"})
        sha = r.text.strip() if r.status_code == 200 and re.fullmatch(r"[0-9a-f]{40}", r.text.strip()) else "master"
        r = c.get(f"https://raw.githubusercontent.com/{REPO}/{sha}/{REMOTE_PATH}", headers={"cache-control": "no-cache"})
    if r.status_code != 200:
        raise ServerError(f"GitHub: HTTP {r.status_code}")
    m = _VERSION_RE.search(r.text)
    if not m:
        raise ServerError("на GitHub нет клиента")
    return (m.group(1), r.text, sha) if _ver(m.group(1)) > _ver(VERSION) else None


def install(text: str) -> None:
    compile(text, str(SCRIPT), "exec")                 # битый файл не поставится
    tmp = SCRIPT.with_name(SCRIPT.name + ".new")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, SCRIPT)


def restart() -> None:
    exe = Path(sys.executable)
    if IS_WIN and exe.with_name("pythonw.exe").exists():
        exe = exe.with_name("pythonw.exe")
    subprocess.Popen([str(exe), str(SCRIPT)], close_fds=True,
                     creationflags=(0x00000008 | 0x00000200) if IS_WIN else 0)


# ======================================================================== окно

CARD_W, THUMB, GAP = 236, 220, 10
CARD_H = THUMB + 104
BG, CARD, IMGBG, TEXT, DIM, ACCENT = "#ececec", "#ffffff", "#e2e2e2", "#1f1f1f", "#6b6f75", "#e8a33d"
STATE = {"ok": ("✔", "#1e9e50"), "changed": ("⚠", "#d9822b"), "missing": ("—", DIM), "bad": ("✖", "#d93b3b"),
         "checking": ("…", DIM)}


def watch_archive(app):
    from watchdog.events import FileSystemEventHandler
    from watchdog.observers import Observer
    import uuid

    cfg = app.cfg
    root = Path(cfg.root).resolve()
    scope = json.dumps([cfg.server, cfg.client_id, str(root)])
    path = app_dir() / "archive-events.db"

    def connect():
        con = sqlite3.connect(path, timeout=30)
        con.execute("PRAGMA synchronous=FULL")
        return con

    def record(kind, src="", dst=""):
        with closing(connect()) as con, con:
            con.execute("INSERT INTO events VALUES(?,?,?,?,?,?)",
                        (scope, uuid.uuid4().hex, time.time(), kind, src, dst))

    class Changes(FileSystemEventHandler):
        def on_any_event(self, event):
            if event.event_type not in ("created", "deleted", "modified", "moved"):
                return
            def relative(value):
                if not value:
                    return ""
                try:
                    rel = Path(value).relative_to(root)
                except ValueError:
                    return ""
                if not rel.parts or rel.parts[0].lower() == "restored" or any(p.startswith(".") for p in rel.parts):
                    return ""
                return rel.as_posix()
            src, dst = relative(event.src_path), relative(getattr(event, "dest_path", ""))
            if (src or dst) and not (event.is_directory and event.event_type == "modified"):
                record(event.event_type, src, dst)

    with closing(connect()) as con, con:
        con.execute("CREATE TABLE IF NOT EXISTS events(scope TEXT,id TEXT PRIMARY KEY,at REAL,kind TEXT,src TEXT,dst TEXT)")
    observer = Observer()
    observer.schedule(Changes(), str(root), recursive=True)
    observer.start()
    try:
        record("startup")
        while (cfg.server, cfg.client_id, cfg.root) == app._watch_scope and Path(cfg.root).resolve() == root:
            with closing(connect()) as con:
                rows = con.execute("SELECT id,at,kind,src,dst FROM events WHERE scope=? ORDER BY rowid LIMIT 256",
                                   (scope,)).fetchall()
            if rows:
                try:
                    response = app.api.call("POST", "/api/pc/changes", {"events": rows})
                    response.raise_for_status()
                    with closing(connect()) as con, con:
                        con.executemany("DELETE FROM events WHERE scope=? AND id=?", [(scope, r[0]) for r in rows])
                    continue
                except Exception as exc:
                    log.debug("журнал архива: повтор после ошибки %s", type(exc).__name__)
            time.sleep(3)
    finally:
        observer.stop()
        observer.join()


def action_styles(root):
    style = ttk.Style(root)
    if Image is None or ImageTk is None:
        return  # Keep native TButton rendering until Pillow is installed.
    from PIL import ImageDraw
    radius = max(3, round(root.winfo_fpixels("3p")))
    edge = radius + 1
    # Tk tiles the centre and the edges. A one-pixel centre costs thousands
    # of image draws per button on Windows. Keep a wide reusable centre.
    width, height = edge * 2 + 128, edge * 2 + 24
    if not hasattr(root, "_action_images"):
        root._action_images = []
    base = root.winfo_rgb(style.lookup("TFrame", "background") or root.cget("background"))
    for name, colour, ink in (("Gallery.TButton", "#16ad59", "#104d2d"),
                              ("Remove.TButton", "#e73535", "#861c23")):
        rgb = root.winfo_rgb(colour)

        def tint(alpha, target=rgb):
            return "#" + "".join(f"{round((a + (b-a)*alpha)/257):02x}" for a, b in zip(base, target))

        # Scale only the centre and straight edges. Supersample the corners.
        def face(fill, outline):
            image = Image.new("RGBA", (width * 4, height * 4))
            ImageDraw.Draw(image).rounded_rectangle(
                (0, 0, width*4-1, height*4-1), radius=radius*4, width=4,
                fill=tint(fill), outline=tint(outline, (0, 0, 0)))
            photo = ImageTk.PhotoImage(image.resize((width, height), Image.Resampling.LANCZOS), master=root)
            root._action_images.append(photo)
            return photo

        element = name + ".surface"
        if element not in style.element_names():
            style.element_create(element, "image", face(.16, .15),
                                 ("disabled", face(.07, .09)), ("pressed", face(.35, .35)),
                                 ("active", face(.25, .25)), ("focus", face(.16, .5)),
                                 border=edge, padding=1, width=1, height=1, sticky="nswe")
        label = ("Button.label", {"sticky": "nswe"})
        padding = ("Button.padding", {"sticky": "nswe", "children": [label]})
        focus = ("Button.focus", {"sticky": "nswe", "children": [padding]})
        style.layout(name, [(element, {"sticky": "nswe", "children": [focus]})])
        style.configure(name, foreground=ink, padding=(4, 2), anchor="center")
        style.map(name, foreground=[("disabled", "#797979"), ("!disabled", ink)])


class App:
    """Сетка рисуется на одном холсте и только видимая часть: сотни отдельных виджетов и картинок
    исчерпывают ресурсы окон Windows (пустые карточки, мусор на экране)."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.root = tk.Tk()
        self.root.title(f"{APP} {VERSION}")
        self.root.geometry("1100x760")
        self.root.minsize(820, 420)
        self.q: queue.Queue = queue.Queue()          # из рабочих потоков — в окно
        self.check_pool = concurrent.futures.ThreadPoolExecutor(2)   # проверка файлов на диске
        self.thumb_pool = concurrent.futures.ThreadPoolExecutor(4)   # превью с сервера — отдельно, не тормозит проверку
        self.key = None
        self.api: Api | None = None
        self.items: list[dict] = []
        self.index: dict[str, int] = {}
        self.thumbs: dict[str, bytes] = {}           # путь -> превью (WebP), пока программа открыта
        self.asked: set[str] = set()                 # превью уже запрошено
        self.want: set[str] = set()                  # видно сейчас (и экран вокруг)
        self.drawn: dict[int, object] = {}           # нарисованные карточки -> их картинка
        self.cols, self.gen, self._pending = 1, 0, False
        self.busy, self.stop = False, False              # идёт удаление; просили остановить
        self._sorted_checks_gen = -1                     # проблемные файлы наверх после проверки всех
        self._restore_startup_checked = False           # проверка восстановленных копий один раз при запуске
        self.upload_items = []
        self.upload_by_id = {}
        self.marked_uploads = {}
        self._marked_preview_img = None
        self._up_refreshing = False
        self._marks_refreshing = False
        self.up_thumbs = {}                     # миниатюры загруженных фото по ID
        self.up_no_thumb = set()               # видео/неподдерживаемые файлы
        self.up_asked = set()
        self.up_drawn = {}                     # изображения отображаемых плиток
        self.up_visible = set()
        self.up_cols = self.up_gen = 1
        self._up_pending_render = False
        self._up_last_tile = None
        self._up_active_id = None             # последний нажатый файл для предпросмотра
        self._build()
        h = _UiLog(self)
        log.addHandler(h)
        self.root.after(100, self._pump)
        self.root.after(200, self.start)
        self._watch_worker = None
        self._watch_scope = None
        self.root.after(1000, self._start_watch)
        self.root.after(13000, self._poll_uploads)

    def _start_watch(self):
        if self.api and self.cfg.client_id and self.cfg.root and Path(self.cfg.root).is_dir():
            if not self._watch_worker or not self._watch_worker.is_alive():
                self._watch_scope = (self.cfg.server, self.cfg.client_id, self.cfg.root)
                self._watch_worker = threading.Thread(target=watch_archive, args=(self,), daemon=True)
                self._watch_worker.start()
        self.root.after(3000, self._start_watch)

    # ---- разметка
    def _build(self) -> None:
        action_styles(self.root)
        self.nb = ttk.Notebook(self.root)
        self.nb.pack(fill="both", expand=True)
        main = ttk.Frame(self.nb)
        self.delete_tab = main
        self.nb.add(main, text="Удаление")
        self.delete_views = ttk.Notebook(main)
        self.delete_views.pack(fill="both", expand=True)
        gallery_marks = self.gallery_marks_tab = ttk.Frame(self.delete_views)
        self.delete_views.add(gallery_marks, text="Из галереи")
        self._build_main(gallery_marks)
        self.marked_upload_tab = ttk.Frame(self.delete_views)
        self.delete_views.add(self.marked_upload_tab, text="Из загрузок")
        self._build_marked_uploads(self.marked_upload_tab)
        uploads = ttk.Frame(self.nb)
        self.upload_tab = uploads
        self.nb.add(uploads, text="Загруженные")
        self._build_uploads(uploads)
        self.restored_tab = ttk.Frame(self.nb)
        self.nb.add(self.restored_tab, text="Восстановленные")
        restore_actions = ttk.Frame(self.restored_tab, padding=12)
        restore_actions.pack(fill="x")
        ttk.Button(restore_actions, text="Обновить список", command=self.load).pack(side="left")
        ttk.Button(restore_actions, text="Применить восстановленные копии", style="Gallery.TButton",
                   command=self.apply_restores).pack(side="left", padx=8)
        self.restored_status = ttk.Label(self.restored_tab, padding=(12, 0, 12, 8))
        self.restored_status.pack(fill="x")
        restored_list = ttk.Frame(self.restored_tab, padding=(12, 0, 12, 12))
        restored_list.pack(fill="both", expand=True)
        self.restored_tree = ttk.Treeview(restored_list, columns=("state",))
        self.restored_tree.heading("#0", text="Файл")
        self.restored_tree.heading("state", text="Действие")
        scroll = ttk.Scrollbar(restored_list, command=self.restored_tree.yview)
        scroll.pack(side="right", fill="y")
        self.restored_tree.configure(yscrollcommand=scroll.set)
        self.restored_tree.pack(side="left", fill="both", expand=True)
        self.nb.bind("<<NotebookTabChanged>>", self._on_pc_tab_changed)
        lg = ttk.Frame(self.nb)
        self.nb.add(lg, text="Журнал")
        self._build_log(lg)
        st = ttk.Frame(self.nb)
        self.nb.add(st, text="Настройки")
        self._build_settings(st)
        self._buttons(False)

    # ---- новые файлы, загруженные администратором через браузер

    def _build_uploads(self, tab) -> None:
        actions = ttk.Frame(tab, padding=12)
        actions.pack(fill="x")
        self.b_up_refresh = ttk.Button(actions, text="Обновить список", command=self.load)
        self.b_up_refresh.pack(side="left")
        ttk.Button(actions, text="Выделить все", command=self._up_select_all).pack(side="left", padx=(8, 4))
        ttk.Button(actions, text="Снять выделение", command=self._up_clear_selection).pack(side="left", padx=(0, 8))
        self.b_up_move = ttk.Button(actions, text="Перенести выбранные в галерею", style="Gallery.TButton", command=self._up_move)
        self.b_up_move.pack(side="left")
        self.b_up_delete = ttk.Button(actions, text="Удалить выбранные из загрузок", style="Remove.TButton", command=self._up_delete)
        self.b_up_delete.pack(side="left", padx=(10, 0))
        self.up_status = ttk.Label(tab, text="Новые загрузки появятся здесь автоматически",
                                   padding=(12, 3, 12, 10))
        self.up_status.pack(fill="x")
        self.up_move_progress = ttk.Frame(tab, padding=(12, 0, 12, 8))
        self.up_move_text = ttk.Label(self.up_move_progress, text="")
        self.up_move_text.pack(fill="x")
        self.up_move_bar = ttk.Progressbar(self.up_move_progress, maximum=100)
        self.up_move_bar.pack(side="left", fill="x", expand=True)
        self.up_move_stop = ttk.Button(self.up_move_progress, text="Остановить", command=lambda: setattr(self, "_up_stop_requested", True))
        self.up_move_stop.pack(side="right", padx=(10, 0))
        ttk.Label(tab, text="Файлы сгруппированы по папкам, выбранным при загрузке на сайте. "
                            "Изменить папку назначения в клиенте нельзя.",
                  padding=(12, 0, 12, 8), foreground="#777").pack(fill="x")

        wrap = ttk.Frame(tab)
        wrap.pack(fill="both", expand=True, padx=12, pady=(0, 8))
        self.up_views = ttk.Notebook(wrap)
        self.up_views.pack(fill="both", expand=True)

        # По умолчанию — такие же карточки с миниатюрами и выделением,
        # как на главной вкладке «Удаление». Список оставлен для удобства
        # поиска имён и массового выделения.
        gallery = ttk.Frame(self.up_views)
        self.up_views.add(gallery, text="Плитки с эскизами")
        self.up_canvas = tk.Canvas(gallery, highlightthickness=0, background=BG,
                                   yscrollincrement=20)
        upscroll = ttk.Scrollbar(gallery, orient="vertical", command=self.up_canvas.yview)
        self.up_canvas.configure(yscrollcommand=lambda a, b: (upscroll.set(a, b), self._up_soon()))
        upscroll.pack(side="right", fill="y")
        self.up_canvas.pack(side="left", fill="both", expand=True)
        self.up_canvas.bind("<Configure>", lambda _e: self._up_layout())
        self.up_canvas.tag_bind("up-card", "<Button-1>", self._up_tile_click)
        self.up_canvas.tag_bind("up-img", "<Double-Button-1>", self._up_tile_big)
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.up_canvas.bind(sequence, self._up_wheel)

        table = ttk.Frame(self.up_views)
        self.up_table = table
        self.up_views.add(table, text="Список")
        columns = ("name", "size", "sender")
        self.up_tree = ttk.Treeview(table, columns=columns, show="tree headings",
                                    selectmode="extended")
        self.up_tree.heading("#0", text="Папка назначения (выбрана при загрузке)")
        self.up_tree.column("#0", width=290, stretch=True)
        for key, title, width in (("name", "Файл", 300), ("size", "Размер", 100),
                                   ("sender", "Загрузил", 125)):
            self.up_tree.heading(key, text=title)
            self.up_tree.column(key, width=width, stretch=key == "name")
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.up_tree.yview)
        self.up_tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.up_tree.pack(side="left", fill="both", expand=True)
        self.up_tree.bind("<<TreeviewSelect>>", self._up_selection_changed)

        preview = ttk.Frame(tab, padding=(12, 0, 12, 12))
        preview.pack(fill="x")
        self.up_preview = ttk.Label(preview, text="Выберите файл для предпросмотра",
                                    width=34, anchor="center")
        self.up_preview.pack(side="left")
        self._up_preview_img = None
        self.up_details = ttk.Label(preview, text="", wraplength=700)
        self.up_details.pack(side="left", fill="x", expand=True, padx=12)

    # ---- сетка загруженных файлов: виртуализированные карточки и превью

    def _up_wheel(self, event):
        if not self.up_canvas.winfo_ismapped():
            return
        step = -1 if (getattr(event, "delta", 0) > 0 or getattr(event, "num", 0) == 4) else 1
        self.up_canvas.yview_scroll(step * 3, "units")
        self._up_soon()
        return "break"

    def _up_layout(self):
        """Загруженные файлы группируются по исходной папке назначения."""
        c = self.up_canvas
        width, height = max(1, c.winfo_width()), max(1, c.winfo_height())
        self.up_cols = max(1, (width - GAP) // (CARD_W + GAP))
        self.up_positions = []
        self.up_headers = []
        y, start = GAP, 0
        while start < len(self.upload_items):
            folder = self.upload_items[start].get("folder") or ""
            finish = start + 1
            while finish < len(self.upload_items) and self.upload_items[finish].get("folder", "") == folder:
                finish += 1
            count = finish - start
            self.up_headers.append((y, folder or "Корень галереи", count))
            y += 32
            for local in range(count):
                x = GAP + (local % self.up_cols) * (CARD_W + GAP)
                cy = y + (local // self.up_cols) * (CARD_H + GAP)
                self.up_positions.append((x, cy))
            y += ((count + self.up_cols - 1) // self.up_cols) * (CARD_H + GAP) + GAP
            start = finish
        c.configure(scrollregion=(0, 0, width, max(height, y + GAP)))
        c.delete("all")
        self.up_drawn = {}
        if not self.upload_items:
            c.create_text(width // 2, 70, text="Нет загруженных файлов, ожидающих переноса.",
                          fill=DIM, font=("Segoe UI", 12))
        else:
            for pos, folder, count in self.up_headers:
                c.create_text(GAP + 4, pos + 15, anchor="w",
                              text=f"📁 {folder} · {count} файл(ов)",
                              fill=TEXT, font=("Segoe UI", 11, "bold"),
                              tags=("upload-group-heading",))
            self._up_render()

    def _up_soon(self):
        if not self._up_pending_render:
            self._up_pending_render = True
            self.root.after_idle(self._up_render)

    def _up_render(self):
        self._up_pending_render = False
        if not self.upload_items:
            return
        c = self.up_canvas
        top, h = c.canvasy(0), max(1, c.winfo_height())
        visible = {idx for idx, (_x, cy) in enumerate(self.up_positions)
                   if cy + CARD_H >= top - h and cy <= top + 2 * h}
        for idx in list(self.up_drawn):
            if idx not in visible:
                c.delete(f"up{idx}")
                self.up_drawn.pop(idx, None)
        for idx in sorted(visible - self.up_drawn.keys()):
            self._up_card(idx)
        self.up_visible = {self.upload_items[i]["id"] for i in visible}
        for idx in sorted(visible):
            item = self.upload_items[idx]
            ident = item["id"]
            if ident not in self.up_thumbs and ident not in self.up_asked and ident not in self.up_no_thumb:
                self.up_asked.add(ident)
                self.thumb_pool.submit(self._up_thumb, ident, self.up_gen)

    def _up_card(self, idx: int):
        item, c, tag = self.upload_items[idx], self.up_canvas, f"up{idx}"
        ident = item["id"]
        selected = ident in self.up_tree.selection()
        active = selected and ident == self._up_active_id
        x, y = self.up_positions[idx]
        c.create_rectangle(x, y, x + CARD_W, y + CARD_H,
                           fill=CARD, outline=ACCENT if selected else "#d6d6d6",
                           width=4 if active else 2 if selected else 1, tags=(tag, "up-card"))
        ix, iy = x + (CARD_W - THUMB) // 2, y + 8
        c.create_rectangle(ix, iy, ix + THUMB, iy + THUMB,
                           fill=IMGBG, outline="", tags=(tag, "up-card", "up-img"))
        picture = None
        raw = self.up_thumbs.get(ident)
        if raw and Image is not None and ImageTk is not None:
            try:
                im = decode_upload_preview(raw)
                im.thumbnail((THUMB, THUMB))
                picture = ImageTk.PhotoImage(im)
            except (OSError, ValueError):
                self.up_no_thumb.add(ident)
        if picture is not None:
            c.create_image(ix + THUMB // 2, iy + THUMB // 2, image=picture,
                           tags=(tag, "up-card", "up-img"))
        else:
            is_video = item["name"].lower().endswith(
                (".mp4", ".mov", ".m4v", ".3gp", ".webm", ".avi", ".mts", ".m2ts", ".mpg", ".mpeg", ".vob"))
            c.create_text(ix + THUMB // 2, iy + THUMB // 2,
                          text="Нет эскиза" if ident in self.up_no_thumb else "Загружаю…",
                          fill=DIM, font=("Segoe UI", 11), tags=(tag, "up-card", "up-img"))
        ty = iy + THUMB + 6
        c.create_text(x + 8, ty, text="☑" if selected else "☐", anchor="nw",
                      fill=ACCENT if selected else TEXT, font=("Segoe UI Symbol", 14),
                      tags=(tag, "up-card"))
        name = item["name"]
        c.create_text(x + 34, ty + 5, text=name[:23] + "…" if len(name) > 24 else name,
                      anchor="nw", fill=TEXT, font=("Segoe UI", 9), tags=(tag, "up-card"))
        folder = item.get("folder") or "Корень галереи"
        info = f"{human(item['size'])} · {item.get('user', '')}\n→ {folder}"
        c.create_text(x + 8, ty + 30, text=info, anchor="nw", width=CARD_W - 16,
                      fill=DIM, font=("Segoe UI", 8), tags=(tag, "up-card"))
        self.up_drawn[idx] = picture

    def _up_redraw(self, ident: str):
        if ident not in self.upload_by_id:
            return
        for idx in list(self.up_drawn):
            if self.upload_items[idx]["id"] == ident:
                self.up_canvas.delete(f"up{idx}")
                self._up_card(idx)
                break

    def _up_thumb(self, ident: str, gen: int):
        if gen != self.up_gen or ident not in self.up_visible:
            self.up_asked.discard(ident)
            return
        try:
            r = self.api.call("GET", f"/api/pc/uploads/{ident}/thumb")
            if r.status_code == 200 and r.content:
                self.up_thumbs[ident] = r.content
            elif r.status_code == 404:
                self.up_no_thumb.add(ident)
            else:
                self.up_asked.discard(ident)
        except Exception:
            self.up_asked.discard(ident)
            return
        self.ui(lambda: self._up_redraw(ident) if ident in self.up_visible else None)

    def _up_hit(self):
        for tag in self.up_canvas.gettags("current"):
            if tag.startswith("up") and tag[2:].isdigit():
                i = int(tag[2:])
                if i < len(self.upload_items):
                    return i
        return None

    def _up_tile_click(self, event):
        idx = self._up_hit()
        if idx is None:
            return
        ident = self.upload_items[idx]["id"]
        previous = list(self.up_tree.selection())
        if event.state & 0x0001 and self._up_last_tile is not None:
            low, high = sorted((self._up_last_tile, idx))
            chosen = [x["id"] for x in self.upload_items[low:high+1]]
            self.up_tree.selection_set(list(dict.fromkeys(previous + chosen)))
        elif ident in previous:
            self.up_tree.selection_remove(ident)
        else:
            self.up_tree.selection_add(ident)
        self._up_last_tile = idx
        if ident in self.up_tree.selection():
            self._up_active_id = ident
        elif self._up_active_id == ident:
            # Сняли выделение с текущего файла: возвращаемся к
            # предыдущему выбранному, а не к верхней карточке по умолчанию.
            self._up_active_id = next((sid for sid in reversed(previous)
                                      if sid != ident and sid in self.up_tree.selection()), None)
        self._up_selection_changed()
        return "break"

    def _up_tile_big(self, _event):
        idx = self._up_hit()
        if idx is None:
            return
        ident = self.upload_items[idx]["id"]
        window = tk.Toplevel(self.root)
        window.title(self.upload_items[idx]["name"])
        window.configure(bg="#000")
        label = tk.Label(window, text="Загружаю превью…", bg="#000", fg="#ccc")
        label.pack(fill="both", expand=True)
        def load():
            raw = self.up_thumbs.get(ident)
            if raw is None:
                try:
                    r = self.api.call("GET", f"/api/pc/uploads/{ident}/thumb")
                    raw = r.content if r.status_code == 200 else None
                except Exception:
                    raw = None
            def show():
                if raw and Image is not None and ImageTk is not None:
                    try:
                        im = decode_upload_preview(raw)
                        im.thumbnail((self.root.winfo_screenwidth()-80, self.root.winfo_screenheight()-160))
                        photo = ImageTk.PhotoImage(im)
                        label.configure(image=photo, text="")
                        label.image = photo
                        return
                    except (ValueError, OSError, tk.TclError):
                        pass
                label.configure(text="Для этого файла превью недоступно")
            self.ui(show)
        self.thumb_pool.submit(load)

    def _on_pc_tab_changed(self, _event=None) -> None:
        if self.nb.select() in (str(self.upload_tab), str(self.delete_tab), str(self.restored_tab)):
            self.refresh_uploads()

    def _poll_uploads(self) -> None:
        try:
            if self.api and self.cfg.client_id and not self.busy:
                self.refresh_uploads()
        finally:
            self.root.after(30000, self._poll_uploads)

    def refresh_uploads(self) -> None:
        if self._up_refreshing or not self.api or not self.cfg.client_id:
            return
        self._up_refreshing = True
        api = self.api

        def worker():
            items, folders, error = [], [], ""
            restored, restore_error = [], ""
            try:
                if not self.busy:
                    retry_approved_uploads(self.cfg, api)
                r = api.call("GET", "/api/pc/uploads?protocol=2")
                if r.status_code != 200:
                    raise ServerError(_err(r))
                d = r.json()
                items, folders = d.get("items", []), d.get("folders", [])
            except Exception as exc:
                error = str(exc)
                log.warning("очередь загрузок: %s", error)
            try:
                r = api.call("GET", "/api/pc/restored")
                if r.status_code != 200:
                    raise ServerError(_err(r))
                restored = r.json()["items"]
            except Exception as exc:
                restore_error = str(exc)
                log.warning("восстановленные копии: %s", restore_error)

            def show():
                self._up_refreshing = False
                if self.api is api:
                    self._up_show(items, folders, error)
                    self._show_restored(restored, restore_error)
            self.ui(show)
        threading.Thread(target=worker, name="upload-poll", daemon=True).start()

    def _show_restored(self, items, error):
        if error:
            self.restored_status.configure(text="Не удалось обновить список: " + error)
            return
        n = len(items)
        self.nb.tab(self.restored_tab, text=f"Восстановленные ({n})" if n else "Восстановленные")
        self.restored_status.configure(text=f"Копий в Restored: {n}" if n else "Восстановленных файлов нет")
        self.restored_tree.delete(*self.restored_tree.get_children())
        for item in items:
            state = "Можно применить" if item.get("sha_bad") else "Ручная проверка"
            self.restored_tree.insert("", "end", text=item["path"], values=(state,))

    def _update_delete_tabs(self):
        gallery = len(self.items)
        uploads = len(self.marked_uploads)
        total = gallery + uploads
        self.nb.tab(self.delete_tab, text=f"Удаление ({total})" if total else "Удаление")
        self.delete_views.tab(self.gallery_marks_tab, text=f"Из галереи ({gallery})" if gallery else "Из галереи")
        self.delete_views.tab(self.marked_upload_tab, text=f"Из загрузок ({uploads})" if uploads else "Из загрузок")

    def _up_show(self, items, folders, error: str = "") -> None:
        self._up_refreshing = False
        if error:
            self.up_status.configure(text="Не удалось получить очередь: " + error)
            self.marked_status.configure(text="Не удалось обновить список: " + error)
            return
        old_selected = set(self.up_tree.selection())
        # Автообновление списка не должно прокручивать вкладку к первой
        # карточке: остаёмся на позиции последнего выбранного файла.
        scroll_position = self.up_canvas.yview()[0] if self.upload_items else 0.0
        self._marked_show([item for item in items if item.get("delete_at")])
        self.upload_items = sorted(
            (item for item in items if not item.get("delete_at")),
            key=lambda it: ((it.get("folder") or "").casefold(),
                            it.get("folder") or "", -float(it.get("created") or 0),
                            (it.get("name") or "").casefold()))
        self.upload_by_id = {item["id"]: item for item in self.upload_items}
        present = set(self.upload_by_id)
        self.up_thumbs = {ident: raw for ident, raw in self.up_thumbs.items() if ident in present or ident in self.marked_uploads}
        self.up_asked.difference_update(self.up_no_thumb)
        self.up_no_thumb.clear()
        self.up_asked.intersection_update(present)
        n = len(self.upload_items)
        self.nb.tab(self.upload_tab, text=f"Загруженные ({n})" if n else "Загруженные")
        self.up_tree.delete(*self.up_tree.get_children())
        self.up_groups = {}
        for item in self.upload_items:
            folder = item.get("folder") or ""
            group_id = "folder:" + folder
            if group_id not in self.up_groups:
                self.up_groups[group_id] = []
                self.up_tree.insert("", "end", iid=group_id,
                                    text=f"📁 {folder or 'Корень галереи'}", open=True)
            self.up_groups[group_id].append(item["id"])
            self.up_tree.insert(group_id, "end", iid=item["id"],
                                values=(("На удаление: " if item.get("delete_at") else "") + item["name"],
                                        human(item["size"]), item["user"]))
        self.up_tree.selection_set([ident for ident in old_selected if ident in present])
        if self._up_active_id not in present:
            self._up_active_id = None
        self.up_gen += 1
        self._up_layout()
        self.up_canvas.yview_moveto(scroll_position)
        self._up_render()
        self._up_selection_changed()
        self.up_status.configure(text=f"Загруженные: {n}. Помеченные на удаление — во вкладке «Удаление → Из загрузок». "
                              "Выберите файлы для переноса в галерею или удаления из Restored.")

    def _up_select_all(self):
        self.up_tree.selection_set(list(self.upload_by_id))
        if self.upload_items:
            self._up_active_id = self.upload_items[-1]["id"]
        self._up_selection_changed()

    def _build_marked_uploads(self, tab):
        actions = ttk.Frame(tab, padding=12)
        actions.pack(fill="x")
        ttk.Button(actions, text="Обновить список", command=self.load).pack(side="left")
        ttk.Button(actions, text="Выбрать все",
                   command=lambda: self.marked_tree.selection_set(list(self.marked_uploads))).pack(side="left", padx=8)
        ttk.Button(actions, text="Снять выбор",
                   command=lambda: self.marked_tree.selection_remove(self.marked_tree.selection())).pack(side="left")
        ttk.Button(actions, text="Удалить выбранные окончательно", style="Remove.TButton",
                   command=self._marked_delete).pack(side="left", padx=8)
        self.marked_status = ttk.Label(tab, text="Загрузка списка…", padding=(12, 0, 12, 8))
        self.marked_status.pack(fill="x")
        ttk.Label(tab, text="Файлы из Restored ещё не входят в галерею. Снять пометку можно на сайте.",
                  padding=(12, 0, 12, 8)).pack(fill="x")
        body = ttk.Frame(tab, padding=(12, 0, 12, 12))
        body.pack(fill="both", expand=True)
        preview = ttk.Frame(body, padding=8)
        preview.pack(side="right", fill="y")
        self.marked_preview = ttk.Label(preview, text="Выберите файл для предпросмотра")
        self.marked_preview.pack()
        self.marked_tree = ttk.Treeview(body, columns=("name", "folder", "size", "user"),
                                       show="headings", selectmode="extended")
        for key, label, width in (("name", "Файл", 220), ("folder", "Папка назначения", 160),
                                  ("size", "Размер", 90), ("user", "Загрузил", 100)):
            self.marked_tree.heading(key, text=label)
            self.marked_tree.column(key, width=width)
        scroll = ttk.Scrollbar(body, orient="vertical", command=self.marked_tree.yview)
        scroll.pack(side="right", fill="y")
        self.marked_tree.configure(yscrollcommand=scroll.set)
        self.marked_tree.pack(side="left", fill="both", expand=True)
        self.marked_tree.bind("<<TreeviewSelect>>", self._marked_selection)

    def _marked_show(self, items):
        selected = set(self.marked_tree.selection())
        self.marked_uploads = {item["id"]: item for item in items}
        self.marked_tree.delete(*self.marked_tree.get_children())
        for item in sorted(items, key=lambda it: (it.get("folder", "").casefold(), it["name"].casefold())):
            self.marked_tree.insert("", "end", iid=item["id"],
                                    values=(item["name"], item.get("folder") or "корень",
                                            human(item["size"]), item.get("user", "")))
        self.marked_tree.selection_set([ident for ident in selected if ident in self.marked_uploads])
        n = len(items)
        self._update_delete_tabs()
        self.marked_status.configure(text=f"Помечено на удаление: {n}")
        self._marked_selection()

    def _marked_selection(self, _event=None):
        selected = self.marked_tree.selection()
        ident = selected[-1] if selected else None
        self._marked_preview_img = None
        self.marked_preview.configure(image="", text="Загружаю превью…" if ident else "Выберите файл для предпросмотра")
        if not ident or ident not in self.marked_uploads:
            return

        def worker():
            raw = self.up_thumbs.get(ident)
            if raw is None:
                try:
                    r = self.api.call("GET", f"/api/pc/uploads/{ident}/thumb")
                    raw = r.content if r.status_code == 200 else b""
                except Exception:
                    raw = b""
            def show():
                selected = self.marked_tree.selection()
                if not selected or selected[-1] != ident or ident not in self.marked_uploads:
                    return
                try:
                    img = decode_upload_preview(raw)
                    img.thumbnail((220, 180))
                    self._marked_preview_img = ImageTk.PhotoImage(img)
                    self.marked_preview.configure(image=self._marked_preview_img, text="")
                    self.up_thumbs[ident] = raw
                except Exception:
                    self.marked_preview.configure(text="Превью недоступно")
            self.ui(show)
        self.thumb_pool.submit(worker)

    def _marked_delete(self):
        items = [self.marked_uploads[ident] for ident in self.marked_tree.selection()
                 if ident in self.marked_uploads]
        self._up_delete(items)

    def _up_clear_selection(self):
        self.up_tree.selection_remove(self.up_tree.selection())
        self._up_active_id = None
        self._up_selection_changed()

    def _up_selection_changed(self, _event=None):
        selected = self.up_tree.selection()
        category_ids = [sid for sid in selected if sid in self.up_groups]
        if category_ids:
            # Выбор категории равнозначен выбору всех файлов этой папки.
            expanded = {sid for sid in selected if sid in self.upload_by_id}
            for group in category_ids:
                expanded.update(self.up_groups[group])
            self.up_tree.selection_set(list(expanded))
            return
        picked = [self.upload_by_id[k] for k in selected if k in self.upload_by_id]
        # Для таблицы последним нажатым является Treeview.focus().
        # При клике по карточке запоминаем ID напрямую в _up_tile_click,
        # поэтому скрытый Treeview не должен перехватывать фокус.
        if _event is not None and self.up_views.select() == str(self.up_table):
            focused = self.up_tree.focus()
            if focused in self.upload_by_id and focused in selected:
                self._up_active_id = focused
        if self._up_active_id not in {p["id"] for p in picked}:
            self._up_active_id = picked[-1]["id"] if picked else None
        for i in list(self.up_drawn):
            self.up_canvas.delete(f"up{i}")
            self._up_card(i)
        self.b_up_delete.state(["!disabled"] if picked and not self.busy else ["disabled"])
        self.b_up_move.state(["!disabled"] if picked and not self.busy
                             and not any(i.get("delete_at") for i in picked) else ["disabled"])
        if not picked:
            self.up_details.configure(text="")
            self.up_preview.configure(image="", text="Выберите файл для предпросмотра")
            self._up_preview_img = None
            return
        item = self.upload_by_id[self._up_active_id]
        self.up_details.configure(text=f"{item['name']}\nЗагружено: {item['user']}\n"
                                       f"Папка: {item['folder'] or 'корень'}\n"
                                       f"Выделено: {len(picked)}")
        self.up_preview.configure(image="", text="Загружаю превью…")
        self._up_preview_img = None
        def worker():
            raw = self.up_thumbs.get(item["id"])
            if raw is None:
                try:
                    r = self.api.call("GET", f"/api/pc/uploads/{item['id']}/thumb")
                    raw = r.content if r.status_code == 200 else b""
                    if raw:
                        self.up_thumbs[item["id"]] = raw
                except Exception:
                    raw = b""
            def show():
                if item["id"] != self._up_active_id or item["id"] not in self.up_tree.selection():
                    return  # устаревшая загрузка превью уже неактуальна
                if not raw:
                    self.up_preview.configure(text="Превью недоступно")
                    return
                try:
                    img = decode_upload_preview(raw)
                    img.thumbnail((200, 130))
                    self._up_preview_img = ImageTk.PhotoImage(img)
                    self.up_preview.configure(image=self._up_preview_img, text="")
                except Exception:
                    self.up_preview.configure(text="Превью недоступно")
            self.ui(show)
        threading.Thread(target=worker, daemon=True).start()

    def _up_delete(self, items=None) -> None:
        """Подтверждённое удаление только полученных веб-загрузок из Restored."""
        if items is None:
            items = [self.upload_by_id[ident] for ident in self.up_tree.selection() if ident in self.upload_by_id]
        if self.busy or not items:
            messagebox.showinfo(APP, "Выберите одну или несколько загруженных карточек.")
            return
        total = sum(item["size"] for item in items)
        if not messagebox.askyesno(
            APP, f"Удалить {len(items)} загруженных файлов ({human(total)}) из Restored?\n\n"
                 "Файлы будут удалены с ПК окончательно и НЕ попадут в основную галерею.\n"
                 "Файлы основной галереи и восстановленные копии затронуты не будут.\n\n"
                 "Отменить это действие после удаления нельзя."
        ):
            return
        entries = [{"id":item["id"], "sha":item["sha"], "delete_at":item.get("delete_at")} for item in items]
        self.busy = True
        self.b_up_delete.state(["disabled"])
        self.b_up_move.state(["disabled"])

        def go():
            done, failures = [], []
            for index in range(0, len(entries), 100):
                batch = entries[index:index + 100]
                try:
                    r = self.api.call("POST", "/api/pc/uploads/discard", {"items": batch})
                    if r.status_code != 200:
                        raise ServerError(_err(r))
                    data = r.json()
                    done.extend(data.get("deleted", []))
                    failures.extend(f"{it.get('id')}: {it.get('reason')}" for it in data.get("errors", []))
                except Exception as exc:
                    log.exception("удаление загруженных фото и видео")
                    failures.extend(f"{it['id']}: {exc}" for it in batch)

            def finish():
                self.busy = False
                for ident in done:
                    self.up_thumbs.pop(ident, None)
                    self.up_no_thumb.discard(ident)
                    self.up_asked.discard(ident)
                self.refresh_uploads()
                self.b_up_delete.state(["!disabled"])
                self.b_up_move.state(["!disabled"])
                messagebox.showinfo(APP,
                    f"Удалено из Restored: {len(done)} из {len(entries)}.\n"
                    "Удалённые файлы не попадут в основную галерею."
                    + ("\n\nНе удалось удалить:\n" + "\n".join(failures[:12]) if failures else ""))
            self.ui(finish)
        self.bg(go)

    def _up_move(self) -> None:
        ids = list(self.up_tree.selection())
        if self.busy or not ids:
            messagebox.showinfo(APP, "Выберите файлы для переноса.")
            return
        if any(self.upload_by_id[ident].get("delete_at") for ident in ids if ident in self.upload_by_id):
            messagebox.showinfo(APP, "Снимите пометку на удаление на сайте перед переносом.")
            return
        destinations = {self.upload_by_id[ident].get("folder", "") for ident in ids
                        if ident in self.upload_by_id}
        if not messagebox.askyesno(APP,
            f"Перенести {len(ids)} файл(ов) в галерею?\n"
            f"Папок назначения: {len(destinations)}.\n"
            "Для каждого файла будет использована папка, заданная при загрузке на сайте.\n\n"
            "Существующие файлы не будут заменены."):
            return
        items = [self.upload_by_id[ident] for ident in ids if ident in self.upload_by_id]
        if not items:
            return
        self.busy = True
        self._up_stop_requested = False
        self.b_up_move.state(["disabled"])
        self.b_up_delete.state(["disabled"])
        self.up_move_stop.state(["!disabled"])
        self.up_move_progress.pack(fill="x", after=self.up_status)
        self.up_move_bar.configure(value=0)
        self.up_move_text.configure(text="Подготовка переноса…")

        def go():
            done, failures = [], []
            total = len(items)
            total_bytes = sum(item["size"] for item in items)
            sizes = {item["id"]:item["size"] for item in items}
            batches = list(upload_batches(items))
            started = time.monotonic()
            last_ui = 0.0
            last_stage = ""
            copied, confirmed, rejected_ids = {}, set(), set()
            def show_progress(stage, number, item=None, n=0, force=False):
                nonlocal last_ui, last_stage
                if item is not None:
                    ident = item["id"]
                    if stage in ("Копирование", "Проверка SHA-256"):
                        offset = sizes[ident] if stage == "Проверка SHA-256" else 0
                        copied[ident] = max(copied.get(ident,0),offset+n)
                    elif stage == "Файл перенесён":
                        confirmed.add(ident)
                    elif stage in ("Ошибка подготовки","Ошибка переноса"):
                        rejected_ids.add(ident)
                now = time.monotonic()
                if not force and stage == last_stage and now-last_ui < .2:
                    return
                last_ui, last_stage = now, stage
                confirmed_bytes = sum(sizes[i] for i in confirmed)
                settled = confirmed | rejected_ids
                settled_bytes = sum(sizes[i] for i in settled)
                copied_bytes = sum(n for i,n in copied.items() if i not in settled)
                speed = confirmed_bytes / max(now-started, .001)
                remaining = max(0,total_bytes-settled_bytes)
                eta = f" · осталось ≈ {int(remaining/speed)} с" if speed else ""
                rate = f" · {human(speed)}/с{eta}" if speed else ""
                detail = f" · {item['name']}" if item else ""
                if item and stage in ("Копирование", "Проверка SHA-256"):
                    detail += f" ({human(n)} из {human(item['size'])})"
                text = (f"Перенесено: {len(confirmed)} из {total} · {human(confirmed_bytes)} из {human(total_bytes)}"
                        f"{rate} · ошибок: {len(rejected_ids)}\n"
                        f"{stage} · пачка {number} из {len(batches)}{detail}")
                # Copy and local read-back each account for one full pass.
                # A partially copied large file moves the bar immediately.
                value = 100 * (2*settled_bytes+copied_bytes) / max(2*total_bytes,1)
                self.ui(lambda t=text, v=value: (self.up_move_text.configure(text=t),self.up_move_bar.configure(value=v)))
            try:
                for number,batch in enumerate(batches,1):
                    if self._up_stop_requested:
                        break
                    show_progress("Подготовка",number,force=True)
                    accepted, rejected = move_upload_batch(self.cfg,self.api,batch,
                        lambda stage,item,n: show_progress(stage,number,item,n,force=(item is None)),
                        defer_report=True)
                    done.extend(accepted)
                    failures.extend(f"{item['name']}: {why}" for item,why in rejected)
                    show_progress("Пачка обработана",number,force=True)
            except Exception as exc:
                log.exception("перенос загрузок")
                failures.append(str(exc))
            def finish():
                self.busy = False
                self.b_up_move.state(["!disabled"])
                self.b_up_delete.state(["!disabled"])
                self.up_move_stop.state(["disabled"])
                confirmed_bytes = sum(item["size"] for item in done)
                self.up_move_text.configure(text=f"Перенесено: {len(done)} из {total} · {human(confirmed_bytes)} из {human(total_bytes)} · ошибок: {len(failures)}"
                    + (" · остановлено" if self._up_stop_requested else " · завершено"))
                self.refresh_uploads()
                messagebox.showinfo(APP, f"Импортировано: {len(done)} из {total}."
                    + ("\n\nОстановлено. Перенесённые файлы сохранены." if self._up_stop_requested else "")
                    + ("\n\nОшибки:\n" + "\n".join(failures[:12]) if failures else "")
                    + "\n\nПК передаст сведения о переносе в фоне. Сервер проверит файлы при индексации.")
            self.ui(finish)
        self.bg(go)


    def _build_main(self, main) -> None:
        top = ttk.Frame(main, padding=(12, 8, 12, 4))
        top.pack(fill="x")
        self.status = ttk.Label(top, text="Запуск…")
        self.status.pack(side="left", fill="x", expand=True)

        # Общий адаптивный ряд для пяти групп. Переносим их целиком по ширине окна.
        toolbar = ttk.Frame(main, height=62)
        toolbar.pack(fill="x")
        toolbar.pack_propagate(False)   # дочерние группы размещаются через place()
        listing = ttk.LabelFrame(toolbar, text="Список", padding=(8, 5))
        self.b_reload = ttk.Button(listing, text="Обновить список", command=self.load)
        self.b_reload.pack()
        selection = ttk.LabelFrame(toolbar, text="Выделение", padding=(8, 5))
        ttk.Button(selection, text="Выбрать все", command=lambda: self._select(True)).pack(side="left")
        ttk.Button(selection, text="Снять выбор", command=lambda: self._select(False)).pack(side="left", padx=(6, 0))
        deletion = ttk.LabelFrame(toolbar, text="Удаление и пометки", padding=(8, 5))
        self.b_del = ttk.Button(deletion, text="Удалить выбранные в корзину", style="Remove.TButton", command=self.delete)
        self.b_del.pack(side="left")
        self.b_unmark = ttk.Button(deletion, text="Снять пометку на удаление", command=self.unmark)
        self.b_unmark.pack(side="left", padx=(6, 0))
        gallery = ttk.LabelFrame(toolbar, text="Галерея", padding=(8, 5))
        self.b_restore = ttk.Button(gallery, text="Вернуть в галерею", style="Gallery.TButton", command=self.restore)
        self.b_restore.pack()
        recovery = ttk.LabelFrame(toolbar, text="Восстановление файлов", padding=(8, 5))
        self.b_apply = ttk.Button(recovery, text="Применить восстановленные копии", style="Gallery.TButton", command=self.apply_restores)
        self.b_apply.pack(side="left")
        ttk.Label(recovery, text="SHA-256 и проверка сервера", foreground="#666").pack(side="left", padx=(8, 0))
        self._action_groups = (listing, selection, deletion, gallery, recovery)
        self._action_layout = None
        toolbar.bind("<Configure>", self._arrange_actions)
        self.root.after_idle(self._arrange_actions)

        self.summary = ttk.Label(main, text="", padding=(12, 0, 12, 8))
        self.summary.pack(fill="x")
        self.prog = ttk.Frame(main, padding=(12, 0, 12, 8))       # прогресс: проверка файлов, удаление
        self.prog_text = ttk.Label(self.prog, text="")
        self.prog_text.pack(side="left")
        self.b_stop = ttk.Button(self.prog, text="Остановить", command=self._stop)
        self.prog_bar = ttk.Progressbar(self.prog, maximum=1)
        self.prog_bar.pack(side="left", fill="x", expand=True, padx=(10, 0))
        wrap = ttk.Frame(main)
        wrap.pack(fill="both", expand=True)
        self._wrap = wrap
        self.canvas = tk.Canvas(wrap, highlightthickness=0, background=BG, yscrollincrement=20)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=lambda a, b: (sb.set(a, b), self._soon()))
        sb.pack(side="right", fill="y")
        self.canvas.pack(side="left", fill="both", expand=True)
        self.canvas.bind("<Configure>", lambda e: self._layout())
        self.canvas.tag_bind("card", "<Button-1>", self._click)
        self.canvas.tag_bind("img", "<Double-Button-1>", self._dbl)
        self.root.bind_all("<MouseWheel>", self._wheel)
        self.root.bind_all("<Button-4>", self._wheel)
        self.root.bind_all("<Button-5>", self._wheel)

    def _arrange_actions(self, _event=None) -> None:
        """Строки независимы по горизонтали: группа никогда не вылезает за окно."""
        toolbar = self._action_groups[0].master
        sizes = [(group.winfo_reqwidth(), group.winfo_reqheight()) for group in self._action_groups]
        # На большом масштабе Windows не разрешаем сузить окно сильнее самой
        # широкой группы. Иначе физически невозможно показать её целиком.
        required_width = max(820, max(width for width, _ in sizes) + 24)
        if self.root.winfo_width() < required_width or _event is None:
            self.root.minsize(required_width, 420)

        width = toolbar.winfo_width()
        if width <= 1:  # окно ещё не рассчитано Tk — следующее Configure даст реальную ширину
            return
        positions, height = plan_action_groups(sizes, width)
        layout = (tuple(positions), height)
        if layout == self._action_layout:
            return
        self._action_layout = layout
        toolbar.configure(height=height)
        for group, (x, y, _width, _height) in zip(self._action_groups, positions):
            group.place(x=x, y=y)

    def _build_log(self, lg) -> None:
        bot = ttk.Frame(lg, padding=(8, 6))
        bot.pack(fill="x", side="bottom")
        ttk.Button(bot, text="Открыть папку", command=lambda: open_folder(app_dir())).pack(side="right")
        ttk.Label(bot, text=f"Подробный журнал: {app_dir() / 'pc.log'}", foreground="#777").pack(side="left")
        self.logbox = tk.Text(lg, wrap="none", state="disabled", font=("Consolas", 9), height=10)
        ys = ttk.Scrollbar(lg, orient="vertical", command=self.logbox.yview)
        xs = ttk.Scrollbar(lg, orient="horizontal", command=self.logbox.xview)
        self.logbox.configure(yscrollcommand=ys.set, xscrollcommand=xs.set)
        ys.pack(side="right", fill="y")
        xs.pack(side="bottom", fill="x")
        self.logbox.pack(fill="both", expand=True)
        try:                                             # прошлые запуски — последние строки файла
            with open(app_dir() / "pc.log", encoding="utf-8", errors="replace") as f:
                tail = f.readlines()[-300:]
            for line in tail:
                self._log_line(line.rstrip("\n"))
        except OSError:
            pass

    def _log_line(self, line: str) -> None:
        b = self.logbox
        at_end = b.yview()[1] >= 0.999
        b.configure(state="normal")
        b.insert("end", line + "\n")
        if int(b.index("end-1c").split(".")[0]) > 3000:
            b.delete("1.0", "500.0")
        b.configure(state="disabled")
        if at_end:
            b.see("end")

    def _build_settings(self, s) -> None:
        s.columnconfigure(1, weight=1)
        pad = {"padx": 12, "pady": 4}
        self.v_server = tk.StringVar(value=self.cfg.server)
        self.v_root = tk.StringVar(value=self.cfg.root)
        self.v_setmsg, self.v_key, self.v_updmsg = tk.StringVar(), tk.StringVar(), tk.StringVar()
        self.v_upd = tk.BooleanVar(value=self.cfg.updates)
        r = 0
        ttk.Label(s, text="Адрес сайта:").grid(row=r, column=0, sticky="w", padx=12, pady=(14, 4))
        ttk.Entry(s, textvariable=self.v_server).grid(row=r, column=1, columnspan=2, sticky="ew", padx=12, pady=(14, 4))
        r += 1
        ttk.Label(s, text="Папка галереи:").grid(row=r, column=0, sticky="w", **pad)
        ttk.Entry(s, textvariable=self.v_root).grid(row=r, column=1, sticky="ew", padx=(12, 4), pady=4)
        ttk.Button(s, text="Выбрать…", command=self._pick_root).grid(row=r, column=2, padx=(0, 12), pady=4)
        r += 1
        b = ttk.Frame(s)
        b.grid(row=r, column=1, columnspan=2, sticky="w", **pad)
        ttk.Button(b, text="Сохранить", command=self.save_settings).pack(side="left")
        ttk.Label(b, textvariable=self.v_setmsg, foreground="#666", wraplength=520).pack(side="left", padx=10)
        r += 1
        ttk.Separator(s).grid(row=r, column=0, columnspan=3, sticky="ew", padx=12, pady=10)
        r += 1
        ttk.Label(s, text="Ключ входа:").grid(row=r, column=0, sticky="w", **pad)
        kb = ttk.Frame(s)
        kb.grid(row=r, column=1, columnspan=2, sticky="w", **pad)
        ttk.Label(kb, textvariable=self.v_key).pack(side="left")
        ttk.Button(kb, text="Привязать заново", command=self.repair).pack(side="left", padx=10)
        r += 1
        ttk.Separator(s).grid(row=r, column=0, columnspan=3, sticky="ew", padx=12, pady=10)
        r += 1
        ttk.Label(s, text="Версия:").grid(row=r, column=0, sticky="w", **pad)
        ttk.Label(s, text=VERSION).grid(row=r, column=1, sticky="w", **pad)
        r += 1
        ttk.Checkbutton(s, text="Проверять обновления на GitHub при запуске", variable=self.v_upd,
                        command=self._save_upd).grid(row=r, column=1, columnspan=2, sticky="w", **pad)
        r += 1
        ub = ttk.Frame(s)
        ub.grid(row=r, column=1, columnspan=2, sticky="w", **pad)
        ttk.Button(ub, text="Проверить обновления", command=self.check_update).pack(side="left")
        ttk.Label(ub, textvariable=self.v_updmsg, foreground="#666", wraplength=520).pack(side="left", padx=10)
        r += 1
        ttk.Label(s, text="Автозапуска нет: программа работает, только пока открыто окно. Настройки и журнал — "
                          f"в {app_dir()}.", foreground="#777", wraplength=700).grid(
            row=r, column=0, columnspan=3, sticky="w", padx=12, pady=(18, 4))
        self._key_text()

    def _key_text(self) -> None:
        if self.cfg.client_id and self.cfg.fp:
            kind = "программный, не в TPM" if self.cfg.key_type == "software" else "в TPM"
            self.v_key.set(f"{self.cfg.fp} ({kind})")
        else:
            self.v_key.set("не привязан")

    def _wheel(self, e) -> None:
        try:
            if e.widget.winfo_toplevel() is not self.root:
                return
        except (AttributeError, tk.TclError):
            return
        if e.num in (4, 5):
            n = -3 if e.num == 4 else 3
        else:
            n = int(-e.delta / 40) or (-1 if e.delta > 0 else 1)
        self.canvas.yview_scroll(n, "units")

    def _buttons(self, on: bool) -> None:
        for b in (self.b_del, self.b_restore, self.b_unmark, self.b_reload, self.b_apply):
            b.state(["!disabled"] if on else ["disabled"])

    def say(self, text: str) -> None:
        self.status.configure(text=text)

    def _pump(self) -> None:
        try:
            while True:
                fn = self.q.get_nowait()
                fn()
        except queue.Empty:
            pass
        self.root.after(80, self._pump)

    def ui(self, fn) -> None:
        self.q.put(fn)

    def bg(self, fn) -> None:
        def run():
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                log.exception("ошибка")
                msg = str(e) or type(e).__name__

                def show():
                    self.busy = False
                    self.b_stop.pack_forget()
                    self._progress(None)
                    self._buttons(True)
                    messagebox.showerror(APP, f"Ошибка: {msg}\n\nПодробности — на вкладке «Журнал».")
                self.ui(show)
        threading.Thread(target=run, daemon=True).start()

    # ---- запуск: адрес сервера, ключ, привязка
    def start(self) -> None:
        if not self.cfg.server:
            s = ask_text(self.root, APP, "Адрес галереи (как в браузере), например https://photos.example.com:")
            if not s:
                self.root.destroy()
                return
            s = s.strip().rstrip("/")
            if not valid_server(s):
                messagebox.showerror(APP, "Нужен адрес вида https://домен")
                self.root.after(10, self.start)
                return
            self.cfg.server = s
            self.cfg.save()
        try:
            self.key = self._open_key()
        except KeyError_ as e:
            messagebox.showerror(APP, f"Ключ входа недоступен: {e}")
            self.root.destroy()
            return
        if self.key is None:
            self.root.destroy()
            return
        self.api = Api(self.cfg, self.key)
        if self.cfg.updates and "--no-update" not in sys.argv:
            self.root.after(1500, lambda: self.check_update(quiet=True))
        if not self.cfg.client_id:
            self.bg(self._pair)
        else:
            self.load()

    def _open_key(self):
        kind = self.cfg.key_type or "tpm"
        try:
            return open_key(kind, create=True)
        except KeyError_ as e:
            if kind != "tpm" or self.cfg.client_id:
                raise
            log.warning("TPM: %s", e)
            if not messagebox.askyesno(APP, f"Ключ в TPM создать не получилось:\n{e}\n\nСоздать программный ключ? Он тоже "
                                            "не извлекается штатно, но хранится в профиле Windows, а не в чипе — защита слабее."):
                return None
            self.cfg.key_type = "software"
            self.cfg.save()
            return open_key("software", create=True)

    def _pair(self) -> None:
        pub = b64e(self.key.public_raw())
        self.ui(lambda: self.say("Привязка к серверу…"))
        r = self.api.c.post("/api/pc/pair/start", json={"pub": pub, "name": socket.gethostname()[:60],
                                                         "key_type": getattr(self.key, "kind", "tpm")})
        if r.status_code != 200:
            err = _err(r)
            self.ui(lambda: self._pair_failed(err))
            return
        d = r.json()
        root = self.cfg.root
        if not root:
            found = share_path(d.get("share") or "")
            if found and d.get("subdir"):
                found = str(Path(found).joinpath(*d["subdir"].replace("\\", "/").split("/")))
            box: dict = {}
            ev = threading.Event()
            self.ui(lambda: (box.update(root=self._ask_root(found, d.get("share") or "")), ev.set()))
            ev.wait()
            root = box.get("root") or ""
            if not root:
                self.ui(self.root.destroy)
                return
        rootp = Path(root)
        folder = rootp / ".photocloud"
        folder.mkdir(exist_ok=True)
        set_hidden(folder)
        f = rootp.joinpath(*d["file"].split("/"))
        f.write_text(json.dumps({"nonce": d["nonce"], "pub": pub,
                                 "sig": b64e(self.key.sign(pair_message(d["nonce"], pub)))}), encoding="utf-8")
        try:
            r = self.api.c.post("/api/pc/pair/finish", json={"nonce": d["nonce"]})
        finally:
            try:
                f.unlink()
            except OSError:
                pass
        if r.status_code != 200:
            err = _err(r)
            self.ui(lambda: self._pair_failed(err))
            return
        res = r.json()
        self.cfg.client_id, self.cfg.root, self.cfg.fp = res["id"], str(rootp), res["fp"]
        self.cfg.key_type = getattr(self.key, "kind", "tpm")
        self.cfg.save()
        self.ui(lambda: (self.v_root.set(self.cfg.root), self._key_text()))
        log.info("привязан: ключ %s, папка %s", res["fp"], rootp)
        self.ui(lambda: messagebox.showinfo(APP, f"Привязано.\n\nОтпечаток ключа: {res['fp']}\nСверьте его с панелью администратора "
                                                 "(«Клиенты» → «Агент основного ПК»)."))
        self.ui(self.load)

    def _pair_failed(self, err: str) -> None:
        log.warning("привязка: %s", err)
        if messagebox.askretrycancel(APP, f"Привязка не удалась:\n{err}\n\nВ админке: «Клиенты» → «Агент основного ПК» → "
                                          "«Привязать», затем «Повторить»."):
            self.bg(self._pair)
        else:
            self.root.destroy()

    def _ask_root(self, found: str, share: str) -> str:
        if found and Path(found).is_dir():
            if messagebox.askyesno(APP, f"Папка галереи (общая папка «{share}»):\n{found}\n\nВерно?"):
                return found
        messagebox.showinfo(APP, f"Укажите папку галереи на этом ПК — ту, что открыта по сети как «{share}».")
        return filedialog.askdirectory(title="Папка галереи") or ""

    # ---- список
    def load(self) -> None:
        if self.busy or not self.api or not self.cfg.client_id:
            return
        self.refresh_uploads()
        if self._marks_refreshing:
            return
        self._marks_refreshing = True
        self._buttons(False)
        self.say("Обновляю списки…")

        def worker():
            try:
                self._load()
            finally:
                self.ui(lambda: setattr(self, "_marks_refreshing", False))
        self.bg(worker)

    def _load(self) -> None:
        try:
            r = self.api.call("GET", "/api/pc/marks")
        except NotPaired as e:
            log.warning("не привязан: %s", e)
            self.cfg.client_id = ""
            self.cfg.save()
            self.ui(lambda: messagebox.showwarning(APP, "Сервер не знает этот ключ (отвязан или привязан другой). "
                                                        "Привяжите клиент заново: в панели администратора нажмите «Привязать»."))
            self._pair()
            return
        if r.status_code != 200:
            raise ServerError(f"сервер: {_err(r)}")
        items = r.json()["items"]
        marks = {it["path"]: it for it in items}
        root = Path(self.cfg.root)
        if self.cfg.root and root.is_dir():
            missing, obsolete, confirmed = [], [], set()
            def same_mark(item, current):
                return current is not None and all(
                    current.get(k) == item.get(k) for k in ("at", "size", "mtime", "sha"))
            for item in self._pending_deletions():
                if not same_mark(item, marks.get(item["path"])):
                    obsolete.append(item)
                    continue
                state, _, _ = check_file(root, item)
                if state == "missing":
                    missing.append(item)
                elif state in ("ok", "changed"):
                    obsolete.append(item)
            if obsolete:
                self._journal(obsolete, remove=True)
            uncertain = []
            for start in range(0, len(missing), 50):
                batch = missing[start:start + 50]
                try:
                    count = self._report(batch)
                except Exception:
                    # Lost ACK: the server may have committed this batch.
                    # Keep all unconfirmed records and avoid more requests
                    # until the connection recovers.
                    log.warning("не удалось повторно отправить отчёт об удалении", exc_info=True)
                    uncertain.extend(batch)
                    break
                if count == len(batch):
                    self._journal(batch, remove=True)
                    confirmed.update(it["path"] for it in batch)
                else:
                    # A count alone cannot identify individual accepted files.
                    uncertain.extend(batch)
            if uncertain:
                try:
                    fresh = self.api.call("GET", "/api/pc/marks")
                    if fresh.status_code != 200:
                        raise ServerError(_err(fresh))
                    items = fresh.json()["items"]
                    latest = {it["path"]: it for it in items}
                    obsolete = [it for it in uncertain
                                if not same_mark(it, latest.get(it["path"]))]
                    if obsolete:
                        self._journal(obsolete, remove=True)
                    # Use the refreshed list, including any newly created marks.
                    confirmed.clear()
                except Exception:
                    log.warning("не удалось сверить частично подтверждённые удаления", exc_info=True)
            if confirmed:
                items = [it for it in items if it["path"] not in confirmed]
        for it in items:
            it["state"], it["file"], it["note"], it["pick"] = "checking", None, "проверяю…", False
        self.ui(lambda: self._show(items))

    def _show(self, items: list[dict]) -> None:
        self.gen += 1
        self.items, self.index = items, {it["path"]: i for i, it in enumerate(items)}
        self._update_delete_tabs()
        self.asked, self.want = set(), set()
        self.canvas.yview_moveto(0)
        self._layout()
        self._buttons(True)
        self._count()
        self.say("Список загружен")
        root, gen = Path(self.cfg.root), self.gen
        for it in items:
            self.check_pool.submit(self._check, root, it, gen)
        if not self._restore_startup_checked:
            self._restore_startup_checked = True
            self.bg(self._check_startup_restores)

    def _check_startup_restores(self) -> None:
        """После первой загрузки проверяем только объявленные сервером и целые копии."""
        api, folder = self.api, self.cfg.root
        if not api or not folder or not Path(folder).is_dir():
            return
        try:
            response = api.call("GET", "/api/pc/restored")
            if response.status_code != 200:
                log.warning("проверка восстановленных копий: %s", _err(response))
                return
            items = response.json().get("items", [])
            if not isinstance(items, list):
                raise ValueError("неверный список восстановленных копий")
            verified = []
            for item in items:
                try:
                    # Файл в Restored сам по себе не даёт права на запись.
                    # Перед предложением сверяем его с записью сервера и SHA-256.
                    src = restore_path(Path(folder), item["restored"], restored=True)
                    if src.stat().st_size == item["size"] and restore_digest(src) == item["sha_good"]:
                        verified.append(item["path"])
                except (OSError, ValueError, KeyError, TypeError):
                    log.warning("восстановленная копия не прошла проверку: %s", item.get("path") if isinstance(item, dict) else "<unknown>")
            if verified:
                self.ui(lambda: self._offer_startup_restores(api, folder, tuple(verified)))
        except Exception:
            log.warning("не удалось проверить восстановленные копии при запуске", exc_info=True)

    def _offer_startup_restores(self, api: Api, folder: str, paths: tuple[str, ...]) -> None:
        if self.api is not api or self.cfg.root != folder:
            return
        if self.busy:
            self.root.after(500, lambda: self._offer_startup_restores(api, folder, paths))
            return
        n = len(paths)
        if messagebox.askyesno(
            APP, f"При запуске обнаружены восстановленные файлы: {n}.\n"
                 "Копии находятся в Restored и проверены по SHA-256.\n\n"
                 "Посмотрите вкладку «Восстановленные».\n"
                 "Применить восстановление сейчас? Перед заменой оригиналы "
                 "будут сохранены отдельно."
        ):
            self.apply_restores(only_paths=set(paths))

    def _check(self, root: Path, it: dict, gen: int) -> None:
        if gen != self.gen:
            return
        try:
            it["state"], it["file"], it["note"] = check_file(root, it)
        except OSError as e:
            it["state"], it["note"] = "bad", f"не читается: {e}"
        self.ui(lambda: (self._redraw(it), self._count()))

    def _thumb(self, it: dict, gen: int) -> None:
        path = it["path"]
        if gen != self.gen or path not in self.want:      # пока ждали очереди, уже пролистали
            self.asked.discard(path)
            return
        try:
            r = self.api.call("GET", f"/api/pc/preview/{it['id']}?k=s")
            if r.status_code == 200:
                self.thumbs[path] = r.content
            else:
                it["nothumb"] = True
        except Exception as e:  # noqa: BLE001
            log.info("превью %s: %s", path, e)
            self.asked.discard(path)
            return
        self.ui(lambda: self._redraw(it))

    # ---- сетка на холсте
    def _layout(self) -> None:
        w, h = max(1, self.canvas.winfo_width()), max(1, self.canvas.winfo_height())
        self.cols = max(1, (w - GAP) // (CARD_W + GAP))
        rows = -(-len(self.items) // self.cols)
        self.canvas.configure(scrollregion=(0, 0, w, max(h, rows * (CARD_H + GAP) + GAP)))
        self.canvas.delete("all")
        self.drawn = {}
        if not self.items:
            self.canvas.create_text(w // 2, 60, text="Ничего не помечено на удаление.", fill=DIM, font=("Segoe UI", 12))
            return
        self._render()

    def _soon(self) -> None:
        if not self._pending:
            self._pending = True
            self.root.after_idle(self._render)

    def _render(self) -> None:
        self._pending = False
        if not self.items:
            return
        top, h, rh = self.canvas.canvasy(0), self.canvas.winfo_height(), CARD_H + GAP
        r0, r1 = max(0, int((top - h) // rh)), int((top + 2 * h) // rh) + 1     # экран и по экрану сверху и снизу
        want = set(range(r0 * self.cols, min(len(self.items), r1 * self.cols)))
        for i in [i for i in self.drawn if i not in want]:
            self.canvas.delete(f"c{i}")
            del self.drawn[i]
        for i in sorted(want - self.drawn.keys()):
            self._card(i)
        self.want = {self.items[i]["path"] for i in want}
        v0, v1 = int(top // rh) * self.cols, (int((top + h) // rh) + 1) * self.cols       # сперва видимые
        for i in sorted(want, key=lambda i: (not v0 <= i < v1, i)):
            it = self.items[i]
            if it.get("id") and not it.get("nothumb") and it["path"] not in self.thumbs and it["path"] not in self.asked:
                self.asked.add(it["path"])
                self.thumb_pool.submit(self._thumb, it, self.gen)

    def _card(self, i: int) -> None:
        it, c, t = self.items[i], self.canvas, f"c{i}"
        x, y = GAP + (i % self.cols) * (CARD_W + GAP), GAP + (i // self.cols) * (CARD_H + GAP)
        pick = it["pick"]
        c.create_rectangle(x, y, x + CARD_W, y + CARD_H, fill=CARD, outline=ACCENT if pick else "#d6d6d6",
                           width=3 if pick else 1, tags=(t, "card"))
        ix, iy = x + (CARD_W - THUMB) // 2, y + 8
        c.create_rectangle(ix, iy, ix + THUMB, iy + THUMB, fill=IMGBG, outline="", tags=(t, "card", "img"))
        ph = None
        if data := self.thumbs.get(it["path"]):
            try:
                im = Image.open(io.BytesIO(data))
                im.thumbnail((THUMB, THUMB))
                ph = ImageTk.PhotoImage(im)
            except Exception:  # noqa: BLE001
                ph = None
        if ph is not None:
            c.create_image(ix + THUMB // 2, iy + THUMB // 2, image=ph, tags=(t, "card", "img"))
        else:
            c.create_text(ix + THUMB // 2, iy + THUMB // 2, fill=DIM, font=("Segoe UI", 9), tags=(t, "card", "img"),
                          text="нет превью" if not it.get("id") or it.get("nothumb") else "▶ видео…" if it["video"] else "…")
        ty = iy + THUMB + 6
        c.create_text(x + 8, ty, anchor="nw", text="☑" if pick else "☐", font=("Segoe UI Symbol", 14),
                      fill=TEXT if it["state"] != "checking" else "#bbbbbb", tags=(t, "card"))
        sym, color = STATE[it["state"]]
        c.create_text(x + 32, ty + 3, anchor="nw", text=sym, fill=color, font=("Segoe UI", 11, "bold"), tags=(t, "card"))
        name = it["path"].rsplit("/", 1)[-1]
        c.create_text(x + 52, ty + 5, anchor="nw", text=name if len(name) < 26 else name[:24] + "…", fill=TEXT,
                      font=("Segoe UI", 9), tags=(t, "card"))
        when = datetime.datetime.fromtimestamp(it["mtime"]).strftime("%d.%m.%Y") if it["mtime"] > 0 else "—"
        info = f"{human(it['size'])} · {when} · пометил {it['by']}" + (" · ролик живого фото" if it["live"] else "")
        note = it["note"]
        if it["state"] != "ok":
            note += "\n" + (it["path"] if len(it["path"]) <= 70 else "…" + it["path"][-69:])
        c.create_text(x + 8, ty + 30, anchor="nw", width=CARD_W - 16, text=info + "\n" + note, fill=DIM,
                      font=("Segoe UI", 8), tags=(t, "card"))
        self.drawn[i] = ph                          # держим ссылку, иначе картинка пропадёт

    def _redraw(self, it: dict) -> None:
        i = self.index.get(it["path"])
        if i is None or self.items[i] is not it or i not in self.drawn:
            return
        self.canvas.delete(f"c{i}")
        self._card(i)

    def _hit(self) -> dict | None:
        for tag in self.canvas.gettags("current"):
            if tag.startswith("c") and tag[1:].isdigit() and int(tag[1:]) < len(self.items):
                return self.items[int(tag[1:])]
        return None

    def _click(self, _e) -> None:
        it = self._hit()
        if it is None or it["state"] == "checking":
            return
        it["pick"] = not it["pick"]
        self._redraw(it)
        self._count()

    def _dbl(self, _e) -> None:
        if (it := self._hit()) is not None:
            self._big(it)

    def _big(self, it: dict) -> None:
        if not it.get("id"):
            return
        w = tk.Toplevel(self.root)
        w.title(it["path"])
        w.configure(bg="#000")
        lab = tk.Label(w, text="Загружаю…", fg="#ccc", bg="#000")
        lab.pack(fill="both", expand=True)

        def get():
            r = self.api.call("GET", f"/api/pc/preview/{it['id']}?k=p")
            if r.status_code == 200:
                im = Image.open(io.BytesIO(r.content))
                sw, sh = self.root.winfo_screenwidth() - 80, self.root.winfo_screenheight() - 160
                im.thumbnail((sw, sh))

                def show():
                    try:
                        ph = ImageTk.PhotoImage(im)
                        lab.configure(image=ph, text="")
                        lab.image = ph
                    except tk.TclError:
                        pass                        # окно уже закрыли
                self.ui(show)
        self.bg(get)

    def _select(self, on: bool) -> None:
        for it in self.items:
            it["pick"] = on and it["state"] != "checking"       # кроме ещё не проверенных
        self._layout()
        self._count()

    def _count(self) -> None:
        picked = [it for it in self.items if it["pick"]]
        ok = sum(1 for it in self.items if it["state"] == "ok")
        wait = sum(1 for it in self.items if it["state"] == "checking")
        if not self.busy:
            n = len(self.items)
            self._progress(f"Проверяю файлы на диске: {n - wait} из {n}" if wait else None, n - wait, n)
        self.summary.configure(text=f"Помечено: {len(self.items)} · проверены: {ok}" + (f" · проверяю: {wait}" if wait else "")
                                    + f" · выбрано: {len(picked)} ({human(sum(max(0, it['size']) for it in picked))})"
                                    + "\nЩелчок по карточке — выбрать, двойной щелчок по эскизу — открыть крупно")
        if not wait and self._sorted_checks_gen != self.gen:
            self._sorted_checks_gen = self.gen
            # Стабильная сортировка: не прошедшие проверку в начале.
            self.items.sort(key=lambda item: item["state"] == "ok")
            self.index = {item["path"]: i for i, item in enumerate(self.items)}
            self.canvas.yview_moveto(0)
            self._layout()

    # ---- действия
    def delete(self) -> None:
        if self.busy:
            return
        picked = [it for it in self.items if it["pick"] and it["state"] == "ok"]
        skip = sum(1 for it in self.items if it["pick"] and it["state"] != "ok")
        if not picked:
            messagebox.showinfo(APP, "Ничего не выбрано (удалить можно только проверенные — с ✔).")
            return
        if not messagebox.askyesno(APP, f"Отправить в корзину {len(picked)} файл(ов), "
                                        f"{human(sum(it['size'] for it in picked))}?\n\nИз корзины их можно восстановить."
                                        + (f"\n\nНе проверенные ({skip}) удалены не будут." if skip else "")):
            return
        self._buttons(False)
        self.busy, self.stop = True, False
        self.b_stop.state(["!disabled"])
        self.b_stop.pack(side="right", padx=(10, 0))
        self._progress(f"Удаляю в корзину: 0 из {len(picked)}", 0, len(picked))
        self.bg(lambda: self._delete(picked))

    def _delete(self, picked: list[dict]) -> None:
        """Пачками до 50: если Windows отказала, неудачные повторяются
        половинами и по одному (не больше 3 вызовов на файл). Серверу
        подтверждаем только действительно удалённые файлы."""
        total, done, reported, failed, rep_err = len(picked), 0, 0, [], ""
        root = Path(self.cfg.root)
        for k in range(0, total, 50):
            if self.stop:
                break
            ready = []
            for it in picked[k:k + 50]:
                state, p, _n = check_file(root, it)      # перепроверка прямо перед удалением
                if state == "ok":
                    ready.append((it, p))
                else:
                    failed.append((it["path"], "изменился после проверки"))
            if ready:
                self._journal([it for it, _ in ready])
                gone, errs = recycle_with_fallback(
                    ready, to_recycle_bin, lambda item: check_file(root, item),
                    lambda: self.stop
                )
                failed.extend(errs)
                for name, why in errs:
                    log.error("не удалён %s: %s", name, why)
                for it in gone:
                    log.info("в корзину: %s", it["path"])
                if gone:
                    done += len(gone)
                    try:
                        accepted = self._report(gone)
                        reported += accepted
                        if accepted == len(gone):
                            self._journal(gone, remove=True)
                    except Exception as e:  # noqa: BLE001
                        rep_err = str(e)
                        log.error("отчёт об удалении не принят: %s", e)
                    self.ui(lambda g=gone: self._drop(g))
            n = min(total, k + 50)
            self.ui(lambda n=n: self._progress(f"Удаляю в корзину: {n} из {total}", n, total))
        msg = f"В корзине: {done} из {total}." + (" Остановлено." if self.stop and done + len(failed) < total else "")
        if done:
            msg += f" Сервер отметил: {reported}."
        if rep_err:
            msg += f"\n\nСервер не принял отчёт ({rep_err}) — у удалённых останется пометка, в списке они будут " \
                   "«файла уже нет». Клиент повторит сверку при загрузке списка."
        if failed:
            msg += f"\n\nНе удалены ({len(failed)}):\n" + "\n".join(f"{p} — {why}" for p, why in failed[:15])
        log.info("удаление: %s", msg.replace("\n", " "))

        def finish():
            self.busy = False
            self.b_stop.pack_forget()
            self._progress(None)
            messagebox.showinfo(APP, msg)
            self.load()
        self.ui(finish)

    def _journal(self, items=(), remove=False):
        scope = json.dumps([self.cfg.server, self.cfg.client_id, self.cfg.root])
        with closing(sqlite3.connect(app_dir() / "deletions.db")) as con, con:
            con.execute("CREATE TABLE IF NOT EXISTS pending(scope TEXT, path TEXT, item TEXT, PRIMARY KEY(scope,path))")
            for it in items:
                if remove:
                    con.execute("DELETE FROM pending WHERE scope=? AND path=?", (scope, it["path"]))
                else:
                    data = {k: it.get(k) for k in ("path", "size", "mtime", "sha", "at")}
                    con.execute("INSERT OR REPLACE INTO pending VALUES(?,?,?)", (scope, it["path"], json.dumps(data)))
            if items:
                return []  # write-only callers do not need a full journal scan
            return [json.loads(row[0]) for row in con.execute("SELECT item FROM pending WHERE scope=?", (scope,))]

    def _pending_deletions(self):
        return self._journal()

    def _report(self, gone: list[dict]) -> int:
        items = [{"path": it["path"], "sha": it.get("sha"), "size": it["size"], "at": it["at"], "mtime": it["mtime"]} for it in gone]
        def sign(sid):
            ts = int(time.time())
            sig = b64e(self.key.sign(delete_message(sid, ts, items)))
            return {"items": items, "ts": ts, "sig": sig}
        r = self.api.call("POST", "/api/pc/deleted", sign_body=sign)
        if r.status_code != 200:
            raise ServerError(_err(r))
        return int(r.json().get("count", 0))

    def _drop(self, gone: list[dict]) -> None:
        """Удалённое — сразу из сетки."""
        g = {it["path"] for it in gone}
        self.items = [it for it in self.items if it["path"] not in g]
        self._update_delete_tabs()
        self.index = {it["path"]: i for i, it in enumerate(self.items)}
        self._layout()
        self._count()

    def _stop(self) -> None:
        self.stop = True
        self.b_stop.state(["disabled"])
        self.prog_text.configure(text="Останавливаю после текущей пачки…")

    def _progress(self, text: str | None, done: int = 0, total: int = 1) -> None:
        if text is None:
            self.prog.pack_forget()
            return
        if not self.prog.winfo_ismapped():
            self.prog.pack(fill="x", before=self._wrap)
        self.prog_text.configure(text=text)
        self.prog_bar.configure(maximum=max(1, total), value=done)

    def unmark(self) -> None:
        self._send("/api/pc/unmark", "Снять пометку «на удаление» с {n} файл(ов)? Файлы останутся на месте "
                                     "и в скрытых — их можно будет пометить снова.")

    def apply_restores(self, only_paths: set[str] | None = None) -> None:
        if self.busy:
            return
        if not self.api or not self.cfg.root:
            messagebox.showerror(APP, "Сначала привяжите клиент и укажите папку галереи.")
            return
        from urllib.parse import urlsplit
        url = urlsplit(self.cfg.server)
        if url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1", "localhost")):
            messagebox.showerror(APP, "Для замены файлов нужен HTTPS с проверенным сертификатом сервера.")
            return
        self.busy = True
        self._buttons(False)
        def go():
            def request(method, path, body=None):
                r = self.api.call(method, path, body)
                if r.status_code != 200:
                    raise ServerError(_err(r))
                return r.json()
            items = request("GET", "/api/pc/restored")["items"]
            if only_paths is not None:
                items = [it for it in items if it["path"] in only_paths]
            done, errors = 0, []
            manual = [it["path"] for it in items if not it.get("sha_bad")]
            for it in items:
                if not it.get("sha_bad"):
                    continue
                try:
                    body = {"path": it["path"], "revision": it["revision"]}
                    fresh = request("POST", "/api/pc/restored/check", body)
                    apply_restored(Path(self.cfg.root), fresh)
                    request("POST", "/api/pc/restored/complete", body)
                    done += 1
                except Exception as e:
                    log.exception("применение восстановленной копии %s", it.get("path"))
                    errors.append(f"{it.get('path')}: {e}")
            def show():
                self.busy = False
                self._buttons(True)
                self.load()
                messagebox.showinfo(APP, f"Подтверждено сервером: {done} из {len(items)}.\n"
                    + ("\n".join(errors[:10]) if errors else "")
                    + (f"\nТребуют ручной проверки: {len(manual)}. Копии сохранены в Restored.\n"
                       + "\n".join(manual[:10]) if manual else "")
                    + ("\nПри обрыве связи нажмите кнопку повторно: уже исправленные файлы не перезаписываются." if errors else ""))
            self.ui(show)
        self.bg(go)

    def restore(self) -> None:
        self._send("/api/pc/restore", "Вернуть {n} файл(ов) в галерею? Снимется пометка «на удаление» и «скрыто» "
                                      "у всех, кто их скрыл, — файлы снова появятся в ленте.")

    def _send(self, url: str, question: str) -> None:
        if self.busy:
            return
        picked = [it["path"] for it in self.items if it["pick"]]
        if not picked:
            messagebox.showinfo(APP, "Ничего не выбрано.")
            return
        if not messagebox.askyesno(APP, question.format(n=len(picked))):
            return
        self._buttons(False)

        def go():
            r = self.api.call("POST", url, {"paths": picked})
            if r.status_code == 404:
                raise ServerError("Сервер не распознал команду — обновите сервер")
            if r.status_code != 200:
                raise ServerError(_err(r))
            self.ui(self.load)
        self.bg(go)

    # ---- настройки
    def _pick_root(self) -> None:
        d = filedialog.askdirectory(title="Папка галереи", initialdir=self.v_root.get() or None)
        if d:
            self.v_root.set(str(Path(d)))

    def save_settings(self) -> None:
        if self.busy:
            messagebox.showinfo(APP, "Дождитесь завершения операции.")
            return
        srv = self.v_server.get().strip().rstrip("/")
        if not valid_server(srv):
            self.v_setmsg.set("Нужен адрес вида https://домен")
            return
        root = self.v_root.get().strip()
        if not root or not Path(root).is_dir():
            self.v_setmsg.set("Такой папки нет")
            return
        moved = srv != self.cfg.server
        self.cfg.server, self.cfg.root = srv, str(Path(root))
        if moved:                                        # другой сервер — другая привязка
            self.cfg.client_id = self.cfg.fp = ""
        self.cfg.save()
        log.info("настройки: сервер %s, папка %s", self.cfg.server, self.cfg.root)
        self.v_setmsg.set("Сохранено.")
        self._key_text()
        if self.api is None:
            return
        if moved:
            self.api.close()
            self.api = Api(self.cfg, self.key)
            self.v_setmsg.set("Сохранено. Новый адрес — нужна привязка: в админке «Привязать».")
            self.bg(self._pair)
        else:
            self.load()

    def repair(self) -> None:
        if self.busy or self.api is None:
            return
        if not messagebox.askyesno(APP, "Привязать этот ПК заново?\n\nСначала в панели администратора: «Клиенты» → «Агент основного ПК» → "
                                        "«Привязать заново», затем нажмите «Да» здесь."):
            return
        self.cfg.client_id = self.cfg.fp = ""
        self.cfg.save()
        self._key_text()
        self.bg(self._pair)

    def _save_upd(self) -> None:
        self.cfg.updates = bool(self.v_upd.get())
        self.cfg.save()

    def check_update(self, quiet: bool = False) -> None:
        """quiet — сама при запуске: спрашивает, только если есть новая версия."""
        self.v_updmsg.set("Проверяю…")

        def run():
            try:
                u = fetch_update()
            except Exception as e:  # noqa: BLE001
                log.warning("проверка обновлений: %s", e)
                self.ui(lambda: self.v_updmsg.set(f"Не удалось проверить: {e}"))
                return
            self.ui(lambda: self._update_found(u))
        threading.Thread(target=run, daemon=True).start()

    def _update_found(self, u) -> None:
        if not u:
            self.v_updmsg.set(f"Установлена последняя версия {VERSION}.")
            return
        ver, text, sha = u
        self.v_updmsg.set(f"Доступна версия {ver} (сейчас {VERSION}).")
        if self.busy:
            return
        if not messagebox.askyesno(APP, f"Доступно обновление: {ver} (сейчас {VERSION}).\n\nОбновить сейчас? "
                                        "Программа перезапустится."):
            return
        try:
            install(text)
        except Exception as e:  # noqa: BLE001
            log.exception("обновление не удалось")
            messagebox.showerror(APP, f"Обновление не удалось: {e}")
            return
        log.info("обновлено до %s (коммит %s), перезапуск", ver, sha[:10])
        restart()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()
        self.check_pool.shutdown(wait=False, cancel_futures=True)
        self.thumb_pool.shutdown(wait=False, cancel_futures=True)
        if self.api:
            self.api.close()


class _UiLog(logging.Handler):
    """Журнал — и во вкладку «Журнал» (через очередь окна: из рабочих потоков в tk нельзя)."""

    def __init__(self, app: "App"):
        super().__init__(logging.INFO)
        self.app = app
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))

    def emit(self, record) -> None:
        try:
            line = self.format(record).split("\n", 1)[0]
        except Exception:  # noqa: BLE001
            return
        self.app.ui(lambda: self.app._log_line(line))


def valid_server(s: str) -> bool:
    return bool(re.match(r"^https://[^/\s]+$", s) or re.match(r"^http://(localhost|127\.0\.0\.1)(:\d+)?$", s))


def ask_text(parent, title: str, prompt: str) -> str:
    from tkinter import simpledialog
    return simpledialog.askstring(title, prompt, parent=parent) or ""


def _ensure_deps() -> bool:
    global httpx, Image, ImageTk, ec, hashes, serialization, decode_dss_signature, HKDF
    missing = [pip for mod, pip in DEPS if importlib.util.find_spec(mod) is None]
    if missing:
        root = tk.Tk()
        root.withdraw()
        py = Path(sys.executable)
        py = py.with_name("python.exe") if py.name.lower() == "pythonw.exe" and py.with_name("python.exe").exists() else py
        cmd = [str(py), "-m", "pip", "install", *missing]
        if not messagebox.askyesno(APP, "Для работы нужны библиотеки: " + ", ".join(missing) +
                                   f".\n\nУстановить их сейчас в этот Python?\n{py}"):
            root.destroy()
            return False
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=900, creationflags=0x08000000 if IS_WIN else 0)
            log.info("pip install %s: %s\n%s", " ".join(missing), r.returncode, (r.stdout + r.stderr)[-3000:])
            ok = r.returncode == 0
        except Exception as e:  # noqa: BLE001
            log.error("pip install: %s", e)
            ok = False
        if not ok:
            messagebox.showerror(APP, "Не получилось установить. Выполните в командной строке:\n" + " ".join(cmd))
            root.destroy()
            return False
        root.destroy()
        importlib.invalidate_caches()
    try:
        import httpx as _h
        from PIL import Image as _i, ImageTk as _t
        from cryptography.hazmat.primitives import hashes as _hs, serialization as _se
        from cryptography.hazmat.primitives.asymmetric import ec as _ec
        from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature as _dd
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF as _hk
    except ImportError as e:
        log.error("нет библиотеки %s", e.name)
        return False
    httpx, Image, ImageTk, hashes, serialization, ec, decode_dss_signature, HKDF = _h, _i, _t, _hs, _se, _ec, _dd, _hk
    return True


def main() -> None:
    h = logging.handlers.RotatingFileHandler(app_dir() / "pc.log", maxBytes=1_000_000, backupCount=2, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[h], format="%(asctime)s %(levelname)s %(message)s")
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    log.info("старт %s: %s", VERSION, SCRIPT)
    if not _ensure_deps():
        return
    App(Config()).run()


if __name__ == "__main__":
    main()
