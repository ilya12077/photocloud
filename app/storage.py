"""Доступ к фотографиям: SMB-шара Windows (боевой режим) или локальная папка (разработка).

Наружу (в браузер) пути не отдаются и обратно не принимаются: клиент знает
только непрозрачные id из индекса. Поэтому path traversal невозможен
по построению; проверки здесь — второй рубеж."""
from __future__ import annotations

import uuid
import errno
import logging
import re
import os
import threading
import time
import stat as statmod
from pathlib import Path
from typing import BinaryIO, Iterator

try:
    from smbprotocol.exceptions import SMBConnectionClosed
except ImportError:
    SMBConnectionClosed = ()

log = logging.getLogger("photocloud.storage")

IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".heic", ".heif", ".dng"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".3gp", ".webm", ".mts", ".m2ts", ".avi", ".mpg", ".mpeg", ".vob"}
# браузер умеет играть только эти; остальные (видеокамеры AVCHD, старые AVI) — эскиз + скачать
PLAYABLE_EXT = {".mp4", ".mov", ".m4v", ".3gp", ".webm"}
MEDIA_EXT = IMAGE_EXT | VIDEO_EXT
SKIP_NAMES = {"$recycle.bin", "system volume information", "thumbs.db", "desktop.ini", "@eadir", ".thumbnails"}
FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_REPARSE_POINT = 0x400

# (относительный путь через '/', размер, mtime)
Item = tuple[str, int, float]


_FATAL_ERRNO = {errno.ENOENT, errno.EACCES, errno.EPERM, errno.ENOTDIR, errno.EISDIR}
# OSError(EHOSTUNREACH), например, не является подклассом ConnectionError.
_NETWORK_ERRNO = {getattr(errno, name) for name in (
    "EHOSTUNREACH", "EHOSTDOWN", "ENETUNREACH", "ENETDOWN", "ENETRESET",
    "ECONNRESET", "ECONNABORTED", "ECONNREFUSED", "ETIMEDOUT", "EPIPE", "ENOTCONN",
) if hasattr(errno, name)}


def _is_socket_disconnect(e: BaseException) -> bool:
    return (isinstance(e, (ConnectionError, TimeoutError))
            or isinstance(e, OSError) and e.errno in _NETWORK_ERRNO)


def _expected_disconnect(e: BaseException) -> bool:
    if isinstance(e, SMBConnectionClosed):
        return e.__cause__ is None or _is_socket_disconnect(e.__cause__)
    return _is_socket_disconnect(e)


class _ExpectedSMBDisconnect(logging.Filter):
    """Поток smbprotocol логирует отключение ПК с traceback; приложение обрабатывает его само."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not (record.name == "smbprotocol.connection"
                    and record.getMessage().startswith("SMB receive worker died")
                    and exc is not None and _expected_disconnect(exc))


_smb_disconnect_filter = _ExpectedSMBDisconnect()


# NtStatus, при которых соединение/сессия действительно умерли — тогда переподключаемся
_RECONNECT_NT = {
    0xC0000203,  # STATUS_USER_SESSION_DELETED
    0xC000035C,  # STATUS_NETWORK_SESSION_EXPIRED
    0xC00000C9,  # STATUS_NETWORK_NAME_DELETED
    0xC000020C,  # STATUS_CONNECTION_DISCONNECTED
    0xC000013B,  # STATUS_LOCAL_DISCONNECT
    0xC000013C,  # STATUS_REMOTE_DISCONNECT
    0xC0000241,  # STATUS_CONNECTION_ABORTED
    0xC0000236,  # STATUS_CONNECTION_REFUSED
    0xC00000B5,  # STATUS_IO_TIMEOUT
    0xC00000C4,  # STATUS_UNEXPECTED_NETWORK_ERROR
    0xC00000D6,  # STATUS_VIRTUAL_CIRCUIT_CLOSED
}
NT_REQUEST_NOT_ACCEPTED = 0xC00000D0   # Windows: исчерпан лимит входящих SMB-подключений


def _ntstatus(e: BaseException) -> int | None:
    v = getattr(e, "ntstatus", None)
    if v is None and e.__cause__ is not None:
        v = getattr(e.__cause__, "status", None)
    return v


def is_connection_error(e: BaseException) -> bool:
    """Разрыв связи или временная перегрузка SMB: не удаляем прежний индекс."""
    return (_is_socket_disconnect(e)
            or isinstance(e, SMBConnectionClosed)
            or _is_credit_error(e)
            or _ntstatus(e) in _RECONNECT_NT
            or _ntstatus(e) == NT_REQUEST_NOT_ACCEPTED
            or (isinstance(e, ValueError) and isinstance(e.__cause__, OSError)))


def _not_connection_error(e: BaseException) -> bool:
    """Ошибки, которые НЕ лечатся переподключением: нет файла, нет прав, нет шары,
    файл занят и т.п. Раньше любой такой ответ Windows вызывал полное переподключение —
    при параллельных запросах это плодило сессии до лимита Windows («REQUEST_NOT_ACCEPTED»)."""
    if isinstance(e, ValueError) or getattr(e, "errno", None) in _FATAL_ERRNO:
        return True
    nt = _ntstatus(e)
    return nt is not None and nt not in _RECONNECT_NT


RESTORED = "Restored"     # папка в корне шары для восстановленных копий: не индексируется, пишет только сервер
# NtStatus «файл не читается» — сбойный сектор, ошибка контрольной суммы диска и т.п.
_READ_ERROR_NT = {0xC000009C, 0xC000003F, 0xC0000102, 0xC0000032, 0xC0000185, 0xC000016A, 0xC0000483}


def is_read_error(e: BaseException) -> bool:
    """Файл есть, но диск не может его прочитать (порча на ПК) — не путать с обрывом связи."""
    if getattr(e, "errno", None) == errno.EIO:
        return True
    return _ntstatus(e) in _READ_ERROR_NT


_MISSING_NT = {0xC0000034, 0xC000003A, 0xC000000F, 0xC0000056, 0xC0000033}   # нет файла/пути, удаляется, плохое имя


def is_missing(e: BaseException) -> bool:
    """Файла больше нет (удалили или переименовали на ПК) — это не «ПК недоступен»."""
    if isinstance(e, FileNotFoundError) or getattr(e, "errno", None) in (errno.ENOENT, errno.ENOTDIR):
        return True
    return _ntstatus(e) in _MISSING_NT


def _skip(name: str) -> bool:
    return name.startswith(".") or name.lower() in SKIP_NAMES


def _is_media(name: str) -> bool:
    return os.path.splitext(name)[1].lower() in MEDIA_EXT


def _check_rel(rel: str) -> list[str]:
    parts = rel.split("/")
    if not rel or any(p in ("", ".", "..") or "\\" in p or "\x00" in p or ":" in p for p in parts):
        raise ValueError("bad path")
    return parts


class LocalStorage:
    """ТОЛЬКО ДЛЯ ТЕСТОВ: фото из локальной папки. В проде будет удалено."""

    def __init__(self, root: str):
        self.root = Path(root).resolve()

    def reachable(self) -> bool:
        return self.root.is_dir()

    skipped = 0          # папок, которые не прочитались при последнем обходе

    index_checkpoint = None

    def walk(self) -> Iterator[Item]:
        stack = [("", self.root)]
        self.skipped = 0
        while stack:
            if self.index_checkpoint:
                self.index_checkpoint()
            prefix, d = stack.pop()
            try:
                it = os.scandir(d)
            except OSError as e:
                log.warning("scandir %s: %s", prefix or "/", e)
                self.skipped += 1
                continue
            with it:
                for e in it:
                    if _skip(e.name) or e.is_symlink() or (hasattr(e, "is_junction") and e.is_junction()):
                        continue
                    if not prefix and e.name.lower() == RESTORED.lower():
                        continue                  # восстановленные копии — не в галерею и не в бэкап
                    rel = f"{prefix}/{e.name}" if prefix else e.name
                    try:
                        st = e.stat(follow_symlinks=False)
                    except OSError:
                        self.skipped += 1
                        continue
                    # Windows: скрытые, системные и точки повторной обработки пропускаем
                    if getattr(st, "st_file_attributes", 0) & (
                            FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM | FILE_ATTRIBUTE_REPARSE_POINT):
                        continue
                    if statmod.S_ISDIR(st.st_mode):
                        stack.append((rel, e.path))
                    elif statmod.S_ISREG(st.st_mode) and _is_media(e.name):
                        yield rel, st.st_size, st.st_mtime

    def local_path(self, rel: str) -> Path:
        rp = self.root.joinpath(*_check_rel(rel)).resolve()
        if self.root not in rp.parents:
            raise PermissionError("outside root")
        return rp

    def open(self, rel: str) -> BinaryIO:
        return open(self.local_path(rel), "rb")

    def file_size(self, rel: str) -> int | None:
        stamp = self.file_stamp(rel)
        return stamp[0] if stamp is not None else None

    def file_stamp(self, rel: str) -> tuple[int, float] | None:
        """Актуальные размер и mtime файла без чтения содержимого."""
        try:
            path = self.local_path(rel)
            st = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            return None
        if not statmod.S_ISREG(st.st_mode) or getattr(st, "st_file_attributes", 0) & FILE_ATTRIBUTE_REPARSE_POINT:
            return None
        return st.st_size, st.st_mtime


# Одно SMB-соединение обслуживает все потоки. Windows выдаёт ему ограниченное число
# «кредитов» на одновременные запросы; если запросов больше, smbprotocol не ждёт, а
# падает с «Request requires 1 credits but only 0 credits are available». Поэтому
# одновременных сетевых операций — не больше SMB_PARALLEL, а нехватку кредитов
# пережидаем с уменьшением параллелизма (это не разрыв связи: переподключаться нельзя).
SMB_PARALLEL = 6
SMB_BACKGROUND = 4     # верхний предел; при дефиците кредитов временно ниже
SMB_CREDIT_RETRIES = 9
SMB_CREDIT_COOLDOWN = 15.0


class GateBusy(TimeoutError):
    """Все слоты заняты дольше GATE_WAIT. Это перегрузка, а не обрыв: переподключаться нельзя."""


class _Gate:
    """Слоты для сетевых операций с приоритетом: эскизы и просмотр (то, что ждёт человек)
    всегда проходят первыми, а фоновое чтение дат занимает не больше SMB_BACKGROUND слотов
    и уступает, пока кто-то из «живых» запросов ждёт."""

    def __init__(self, n: int, bg_max: int):
        self.n, self.bg_max = n, bg_max
        self.used = self.bg_used = self.fg_waiting = 0
        self.credit_limited_until = 0.0
        self.limit = n
        self.cooldown = SMB_CREDIT_COOLDOWN
        self.successes = 0
        self.cv = threading.Condition()

    def credit_shortage(self) -> int:
        with self.cv:
            now = time.monotonic()
            if self.limit < self.n:
                self.cooldown = min(120.0, self.cooldown * 2)
            else:
                self.cooldown = SMB_CREDIT_COOLDOWN
            self.limit = max(1, min(2, self.limit // 2))
            self.credit_limited_until = now + self.cooldown
            self.successes = 0
            self.cv.notify_all()
            return self.limit

    def success(self):
        # Idle time alone is not evidence that the connection has recovered.
        with self.cv:
            if self.limit >= self.n:
                return
            self.successes += 1
            now = time.monotonic()
            if self.successes >= 8 and now >= self.credit_limited_until:
                self.limit += 1
                self.cooldown = max(SMB_CREDIT_COOLDOWN, self.cooldown / 2)
                self.credit_limited_until = now + self.cooldown
                self.successes = 0
                self.cv.notify_all()

    def block_size(self):
        with self.cv:
            return 64 * 1024 if self.limit < self.n else 256 * 1024

    def acquire(self, bg: bool, timeout: float) -> bool:
        end = time.monotonic() + timeout
        with self.cv:
            if not bg:
                self.fg_waiting += 1
            try:
                while True:
                    now = time.monotonic()
                    cap = self.limit
                    bg_cap = min(self.bg_max, max(1, cap - 1))
                    if self.used < cap and (not bg or (self.bg_used < bg_cap and not self.fg_waiting)):
                        self.used += 1
                        self.bg_used += bg
                        return True
                    left = end - now
                    if left <= 0:
                        return False
                    self.cv.wait(left)
            finally:
                if not bg:
                    self.fg_waiting -= 1
                    if not self.fg_waiting:
                        self.cv.notify_all()

    def release(self, bg: bool) -> None:
        with self.cv:
            self.used -= 1
            self.bg_used -= bg
            self.cv.notify_all()


_gate = _Gate(SMB_PARALLEL, SMB_BACKGROUND)


def _background() -> bool:
    # потоки индексации: обход папок («index») и чтение дат съёмки («meta…»)
    return threading.current_thread().name.startswith(("index", "meta"))


class _EmptyWrite(OSError):
    """The SMB server explicitly acknowledged zero bytes."""


def _is_credit_error(e: BaseException) -> bool:
    message = str(e).lower()
    return isinstance(e, _EmptyWrite) or ("credit" in message and "available" in message)


_active: dict[int, float] = {}          # операция -> к какому моменту должна закончиться (для сторожа)
_active_mu = threading.Lock()
GATE_WAIT = 30                          # дольше не ждём свободного слота — отдаём ошибку, клиент повторит
HANG_AFTER = 40                         # сетевая операция дольше — считаем, что SMB завис


def _gated(fn, *a, retry_credits=True, operation=None, **kw):
    bg = _background()
    attempts = SMB_CREDIT_RETRIES if retry_credits else 1
    for attempt in range(attempts):
        if not _gate.acquire(bg, GATE_WAIT * (4 if bg else 1)):
            raise GateBusy("SMB: все слоты заняты")
        key = id(threading.current_thread()) ^ int(time.monotonic() * 1e6)
        with _active_mu:
            _active[key] = time.monotonic() + HANG_AFTER
        try:
            result = fn(*a, **kw)
        except Exception as e:  # noqa: BLE001
            if not _is_credit_error(e):
                raise
            # Не сбрасываем сессию: это перегрузка доступных credits.
            # Ограничиваем новые операции, чтобы credits успели вернуться.
            limit = _gate.credit_shortage()
            retry = attempt + 1 < attempts
            if callable(retry_credits):
                retry = retry and retry_credits(e)
            if attempt == 0 or not retry:
                log.warning("SMB: %s · операция=%s · фон=%s · лимит=%d · попытка=%d · %s",
                            "записано 0 байт" if isinstance(e, _EmptyWrite) else "закончились credits",
                            operation or getattr(fn, "__name__", "SMB"), "да" if bg else "нет",
                            limit, attempt + 1, "повтор" if retry else "отказ")
            if not retry:
                raise
        else:
            _gate.success()
            return result
        finally:
            with _active_mu:
                _active.pop(key, None)
            _gate.release(bg)
        time.sleep(min(2.0, 0.2 * (2 ** attempt)))


def _write_smb_block(stream, data, offset):
    """Only for unbuffered SMBFileIO. One write issues one offset-based request."""
    from smbprotocol.exceptions import SMBException

    def safe_to_retry(exc):
        # smbprotocol checks the sequence window before sending a single WRITE.
        # A timeout or generic SMB error is never replayed.
        rejected = type(exc) is SMBException and re.fullmatch(
            r"Request requires [0-9]+ credits but only [0-9]+ credits are available", str(exc))
        return (isinstance(exc, _EmptyWrite) or rejected) and stream.tell() == offset + done

    def write_part():
        part = data[done:done + _gate.block_size()]
        written = stream.write(part)
        if type(written) is not int or not 0 <= written <= len(part):
            raise OSError("неверный размер записи на ПК")
        if not written:
            raise _EmptyWrite("ПК подтвердил запись 0 байт")
        return written

    done = 0
    while done < len(data):
        done += _gated(write_part, retry_credits=safe_to_retry, operation="запись загрузки")
    # No buffered bytes remain. FLUSH can be repeated without reissuing WRITE.
    _gated(stream.flush, operation="сброс буфера загрузки")
    return done


class _SMBFile:
    """Файл с шары: каждое чтение и закрытие проходит через общий «шлюз»."""

    def __init__(self, f):
        self._f = f

    def read(self, n: int = -1) -> bytes:
        return _gated(self._f.read, n, operation="чтение оригинала")

    def seek(self, *a):
        return self._f.seek(*a)            # локальная операция, сеть не трогает

    def tell(self) -> int:
        return self._f.tell()

    def close(self) -> None:
        try:
            _gated(self._f.close)
        except Exception:  # noqa: BLE001 — закрытие после обрыва связи не должно ронять запрос
            pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.close()
        return False


class SMBStorage:
    def __init__(self, s):
        import smbclient  # noqa: импорт здесь, чтобы локальный режим не требовал библиотеку
        self._smb = smbclient
        logging.getLogger("smbprotocol.connection").addFilter(_smb_disconnect_filter)
        self.host, self.port = s.smb_host, s.smb_port
        self.base = f"\\\\{s.smb_host}\\{s.smb_share}"
        if s.smb_subdir:
            self.base += "\\" + s.smb_subdir.replace("/", "\\")
        self._creds = dict(username=s.smb_user, password=s.smb_password, port=s.smb_port,
                           encrypt=s.smb_encrypt, connection_timeout=5, require_signing=True)
        self._registered = False
        self._mu = threading.RLock()        # только регистрация сессии
        self._reset_mu = threading.Lock()   # сброс: короткий, без сети — не ждёт регистрацию
        self._reset_at = 0.0
        self._down_until = 0.0
        self._warned = 0.0
        threading.Thread(target=self._watchdog, name="smb-watchdog", daemon=True).start()

    def _watchdog(self) -> None:
        """Если Windows перестала отвечать посреди запроса, smbprotocol ждёт ответа вечно,
        и занятые слоты блокируют всё приложение. Сторож рвёт такое соединение — зависшие
        вызовы получают ошибку, клиенты повторяют запрос уже по новому подключению."""
        while True:
            time.sleep(2)
            with _active_mu:
                due = min(_active.values(), default=None)
            if due is not None and time.monotonic() > due:
                log.warning("SMB: компьютер не отвечает на запрос — сбрасываю соединение")
                self._reset_locked()
                with _active_mu:
                    _active.clear()

    def reset(self) -> None:
        """После сна ПК соединение мёртвое — сбрасываем кэш подключений."""
        self._reset_locked()

    def _reset_locked(self) -> None:
        """Рвём соединения без вежливого «выхода»: штатный reset_connection_cache()
        сначала закрывает файлы и сессию и ждёт ответа сервера — у выключенного ПК
        это ожидание бесконечное, и вместе с ним зависало всё приложение.
        Закрытие сокета будит все потоки, ждущие ответа, — они сразу получают ошибку."""
        with self._reset_mu:
            self._reset_now()

    def _reset_now(self) -> None:
        try:
            from smbclient import _pool
            cache = _pool._SMB_CONNECTIONS
            for name in list(cache.keys()):
                conn = cache.pop(name, None)
                if conn is not None:
                    try:
                        conn.disconnect(close=False)
                    except Exception:  # noqa: BLE001
                        pass
        except Exception:  # noqa: BLE001
            pass
        self._registered = False
        self._reset_at = time.time()

    def _session(self) -> None:
        if self._registered:
            return
        if time.monotonic() < self._down_until:
            # только что не смогли подключиться — не стучимся снова каждым потоком по 5 с
            raise ConnectionError("SMB: компьютер недоступен")
        # Вход на ПК: если тот выключился посреди рукопожатия, smbprotocol ждёт ответа
        # вечно — раньше это держало замок, и вставало всё приложение. Теперь ждём замок
        # ограниченно, а само рукопожатие стережёт сторож (сброс будит ждущий поток).
        if not self._mu.acquire(timeout=15):
            raise ConnectionError("SMB: подключение к компьютеру не устанавливается")
        try:
            if self._registered:
                return
            key = id(threading.current_thread()) ^ int(time.monotonic() * 1e6) ^ 1
            with _active_mu:
                _active[key] = time.monotonic() + 15
            try:
                self._smb.register_session(self.host, **self._creds)
            except ValueError as e:
                # smbprotocol сообщает «не удалось подключиться» как ValueError — для остального
                # кода это обрыв связи, а не битый файл (иначе эскиз попал бы в «не декодируется»)
                if isinstance(e.__cause__, OSError):
                    self._down_until = time.monotonic() + 5
                    raise ConnectionError(f"SMB: компьютер недоступен ({e.__cause__})") from e
                raise
            except (OSError, TimeoutError) as e:
                if not _not_connection_error(e):
                    self._down_until = time.monotonic() + 5
                raise
            finally:
                with _active_mu:
                    _active.pop(key, None)
            self._registered = True
        finally:
            self._mu.release()

    def _retry(self, fn):
        try:
            return self._retry_inner(fn)
        except ValueError as e:
            # smbclient сам переподключается внутри вызова и сообщает «не удалось
            # подключиться» как ValueError — для нас это недоступный ПК, а не битый файл
            if isinstance(e.__cause__, OSError):
                self._down_until = time.monotonic() + 5
                raise ConnectionError(f"SMB: компьютер недоступен ({e.__cause__})") from e
            raise

    def _retry_inner(self, fn):
        self._session()
        try:
            return fn()
        except Exception as e:  # noqa: BLE001 — smbprotocol кидает свои исключения
            if _ntstatus(e) == NT_REQUEST_NOT_ACCEPTED:
                now = time.time()
                if now - self._warned > 60:
                    self._warned = now
                    log.warning("SMB: компьютер не принимает новые подключения (REQUEST_NOT_ACCEPTED). "
                                "Windows 10/11 допускает ~20 входящих SMB-сессий — закрой лишние "
                                "подключения к шаре или перезагрузи ПК")
                raise
            if _is_credit_error(e):
                with self._reset_mu:
                    if time.time() - self._reset_at < 60:
                        raise
                    log.warning("SMB: повторное чтение архива после исчерпания credits — переподключение")
                    self._reset_now()
                self._session()
                return fn()
            if isinstance(e, GateBusy) or _not_connection_error(e):
                raise
            # При NETWORK_NAME_DELETED прежний tree/session handle невалиден.
            # Если соединение недавно сбрасывали, не повторяем запрос по тому же
            # сломанному подключению и не создаём шторм SMB-сессий.
            delay = 2 if _ntstatus(e) in _RECONNECT_NT else 10
            if time.time() - self._reset_at <= delay:
                raise
            log.info("SMB: переподключение (%s)", type(e).__name__)
            self._reset_locked()
            self._session()
            return fn()

    skipped = 0          # папок, которые не прочитались при последнем обходе

    index_checkpoint = None

    # Число найденных медиа и признак завершённого обхода для /api/status.
    walk_progress = None

    def walk(self) -> Iterator[Item]:
        # собираем список целиком внутри _retry, чтобы переподключение было атомарным
        def run() -> list[Item]:
            out: list[Item] = []
            self.walk_progress = (0, False)
            stack = [("", self.base)]
            self.skipped = 0
            while stack:
                if self.index_checkpoint:
                    self.index_checkpoint()
                prefix, d = stack.pop()
                # Повтор чтения папки не должен дублировать файлы и подпапки.
                def read_directory():
                    files, children = [], []
                    self.walk_progress = (len(out), False)
                    for e in self._smb.scandir(d, **self._creds):
                        if _skip(e.name):
                            continue
                        if not prefix and e.name.lower() == RESTORED.lower():
                            continue                  # восстановленные копии — не в галерею и не в бэкап
                        info = e.smb_info
                        attrs = info.file_attributes
                        # точки повторной обработки (junction/symlink) пропускаем:
                        # они могут вести за пределы шары на стороне Windows
                        if attrs & (FILE_ATTRIBUTE_REPARSE_POINT | FILE_ATTRIBUTE_SYSTEM):
                            continue
                        rel = f"{prefix}/{e.name}" if prefix else e.name
                        if e.is_dir():
                            children.append((rel, f"{d}\\{e.name}"))
                        elif _is_media(e.name) and not attrs & FILE_ATTRIBUTE_HIDDEN:
                            mtime = info.last_write_time.timestamp()
                            files.append((rel, int(info.end_of_file), mtime))
                            self.walk_progress = (len(out) + len(files), False)
                    return files, children

                try:
                    files, children = _gated(read_directory, operation="обход папок")
                except OSError as e:
                    # корень шары недоступен (нет шары, нет прав, лимит подключений) — это ошибка
                    # индексации целиком; недоступная подпапка — просто пропускаем её
                    if not prefix or not _not_connection_error(e) or _ntstatus(e) == NT_REQUEST_NOT_ACCEPTED:
                        raise
                    log.warning("scandir %s: %s", prefix, type(e).__name__)
                    self.walk_progress = (len(out), False)
                    self.skipped += 1
                    continue
                out.extend(files)
                stack.extend(children)
            return out

        try:
            entries = self._retry(run)
            self.walk_progress = (len(entries), True)
            yield from entries
        finally:
            self.walk_progress = None

    def open(self, rel: str) -> BinaryIO:
        path = self.base + "\\" + "\\".join(_check_rel(rel))
        return _SMBFile(self._retry(
            lambda: _gated(self._smb.open_file, path, mode="rb", share_access="rw", operation="открытие оригинала", **self._creds)))

    def file_size(self, rel: str) -> int | None:
        stamp = self.file_stamp(rel)
        return stamp[0] if stamp is not None else None

    def file_stamp(self, rel: str) -> tuple[int, float] | None:
        """SMB stat без чтения медиа."""
        path = self.base + "\\" + "\\".join(_check_rel(rel))
        try:
            info = self._retry(lambda: _gated(self._smb.stat, path, **self._creds))
        except OSError as exc:
            if is_missing(exc):
                return None
            raise
        attrs = getattr(info, "st_file_attributes", 0)
        if not statmod.S_ISREG(info.st_mode) or attrs & FILE_ATTRIBUTE_REPARSE_POINT:
            return None
        return int(info.st_size), float(info.st_mtime)


class RestoreWriter:
    """Запись восстановленной копии в Restored\\<тот же путь>. Единственное место, где сервер
    пишет на ПК. SMB — под отдельным пользователем (SMB_RESTORE_USER), которому на ПК разрешена
    запись только в папку Restored; своё соединение, не общее с чтением.
    Ничего не перезаписывает и не удаляет: занятое имя — «имя (2).ext»."""

    CHUNK = 1024 * 1024

    def __init__(self, s, storage):
        self.storage = storage
        self.local = s.storage == "local"
        self.enabled = self.local or bool(s.smb_restore_user and s.smb_restore_password)
        if not self.local:
            import smbclient
            self._smb = smbclient
            self.host = s.smb_host
            # отдельная шара, которая указывает прямо на папку Restored: у пользователя записи
            # нет доступа к основной шаре вообще — выйти за Restored он не может по построению
            self.root = (f"\\\\{s.smb_host}\\{s.smb_restore_share}" if s.smb_restore_share
                         else storage.base + "\\" + RESTORED)
            self._kw = dict(username=s.smb_restore_user, password=s.smb_restore_password, port=s.smb_port,
                            encrypt=s.smb_encrypt, connection_timeout=10, connection_cache={})
        self._mu = threading.Lock()
        self._last_credit_reset = float("-inf")

    def reconnect_uploads(self):
        """Called under the upload queue lock, with no active uploads."""
        if self.local or not self._mu.acquire(blocking=False):
            return False
        try:
            now = time.monotonic()
            cache = self._kw["connection_cache"]
            if not cache or now - self._last_credit_reset < 60:
                return False
            self._last_credit_reset = now
            for key in list(cache):
                conn = cache.pop(key, None)
                if conn is not None:
                    conn.disconnect(close=False)
            log.warning("SMB: исчерпаны повторы чтения Restored — переподключение")
            return True
        finally:
            self._mu.release()

    # пути
    def _parts(self, rel: str) -> list[str]:
        return _check_rel(rel)

    def _final_names(self, rel: str):
        parts = self._parts(rel)
        stem, dot, ext = parts[-1].rpartition(".")
        if not dot:
            stem, ext = parts[-1], ""
        yield parts
        for n in range(2, 100):
            yield parts[:-1] + [f"{stem} ({n}){dot}{ext}"]

    def write(self, rel: str, src: Path, mtime: float, sha: str) -> str:
        """Записать файл src (уже проверенный по хешу) в Restored. Возвращает путь копии
        внутри Restored (через '/'). После записи перечитывает её с ПК и сверяет хеш."""
        with self._mu:
            return self._write_local(rel, src, mtime, sha) if self.local else self._write_smb(rel, src, mtime, sha)

    def _write_local(self, rel, src, mtime, sha) -> str:
        root = self.storage.root / RESTORED
        for parts in self._final_names(rel):
            dst = root.joinpath(*parts)
            if root not in dst.resolve().parents:
                raise PermissionError("outside Restored")
            if dst.exists():
                if _sha_local(dst) == sha:
                    return "/".join(parts)              # уже восстановлен
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            tmp = dst.with_name(dst.name + ".photocloud-part")
            with open(src, "rb") as a, open(tmp, "xb") as b:
                for chunk in iter(lambda: a.read(self.CHUNK), b""):
                    b.write(chunk)
            os.rename(tmp, dst)
            os.utime(dst, (mtime, mtime))
            if _sha_local(dst) != sha:
                raise OSError("восстановленная копия не совпала по хешу после записи")
            return "/".join(parts)
        raise OSError("слишком много копий с таким именем в Restored")

    def _write_smb(self, rel, src, mtime, sha) -> str:
        smb, kw = self._smb, self._kw
        smb.register_session(self.host, **{k: v for k, v in kw.items()})
        root = self.root
        for parts in self._final_names(rel):
            dst = root + "\\" + "\\".join(parts)
            try:
                smb.stat(dst, **kw)
                exists = True
            except OSError as e:
                if not is_missing(e):
                    raise
                exists = False
            if exists:
                if self._sha_smb(dst) == sha:
                    return "/".join(parts)
                continue
            self._mkdirs(root, parts[:-1])
            tmp = dst + "." + uuid.uuid4().hex + ".photocloud-part"
            created = False
            try:
                with open(src, "rb") as a, smb.open_file(tmp, mode="xb", **kw) as b:
                    created = True
                    for chunk in iter(lambda: a.read(self.CHUNK), b""):
                        b.write(chunk)
                smb.utime(tmp, times=(mtime, mtime), **kw)
                if self._sha_smb(tmp) != sha:
                    raise OSError("восстановленная копия не совпала по хешу после записи")
                smb.rename(tmp, dst, **kw)
                created = False
            finally:
                if created:
                    try:
                        smb.remove(tmp, **kw)
                    except OSError:
                        pass
            return "/".join(parts)
        raise OSError("слишком много копий с таким именем в Restored")

    def _mkdirs(self, root: str, parts: list[str]) -> None:
        """Папки по одной: Restored, затем путь внутри. (makedirs у некоторых серверов SMB
        не создаёт промежуточные папки, получив «нет доступа» вместо «нет пути».)"""
        smb, kw = self._smb, self._kw
        path = root
        for name in [None] + parts:
            if name is not None:
                path += "\\" + name
            try:
                _gated(smb.mkdir, path, **kw)
            except OSError:
                _gated(smb.stat, path, **kw)               # уже есть — дальше; нет и не создаётся — ошибка
    def _sha_smb(self, path: str) -> str:
        import hashlib
        h = hashlib.sha256()
        with self._smb.open_file(path, mode="rb", share_access="rw", **self._kw) as f:
            for chunk in iter(lambda: f.read(self.CHUNK), b""):
                h.update(chunk)
        return h.hexdigest()


def _sha_local(p: Path) -> str:
    import hashlib
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def make_storage(s):
    if s.storage == "local":
        return LocalStorage(s.local_root)
    return SMBStorage(s)
