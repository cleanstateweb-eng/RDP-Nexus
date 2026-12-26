"""The remote PC's password for auto-unlock, kept encrypted for your Windows account.

* Stored in %APPDATA%\\RDP Nexus\\unlock.dat, never in settings.json.
* Encrypted with Windows' Data Protection API (CryptProtectData, per user): the file
  can only be decrypted by your Windows account on this PC.  Copied to another
  account or PC it is useless.
* The plain text only exists in memory while it is being saved or typed.  It is
  never logged, never shown, and RDP Nexus never sends it anywhere except as key
  presses into the selected RDP window's lock screen.
* Uninstalling RDP Nexus deletes the file (installer/setup.iss).
"""

from __future__ import annotations

import ctypes
import logging
import os
import tempfile
import threading
from ctypes import wintypes

import app_info

log = logging.getLogger(__name__)

MAX_PASSWORD_LEN = 256
_MAGIC = b"RNXU1"                       # file format marker + version
_ENTROPY = b"RDP Nexus remote unlock v1"  # ties the blob to this purpose
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


class _Blob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> tuple[_Blob, ctypes.Array]:
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _crypt(fn_name: str, data: bytes) -> bytes:
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = getattr(crypt32, fn_name)
    fn.restype = wintypes.BOOL
    fn.argtypes = [ctypes.POINTER(_Blob), ctypes.c_void_p, ctypes.POINTER(_Blob), ctypes.c_void_p,
                   ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_Blob)]
    kernel32.LocalFree.restype = ctypes.c_void_p
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    src, _keep_src = _blob(data)
    ent, _keep_ent = _blob(_ENTROPY)
    out = _Blob()
    if not fn(ctypes.byref(src), None, ctypes.byref(ent), None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out)):
        raise OSError(ctypes.get_last_error(), f"{fn_name} failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(out.pbData, ctypes.c_void_p))


def protect(data: bytes) -> bytes:
    return _crypt("CryptProtectData", data)


def unprotect(blob: bytes) -> bytes:
    return _crypt("CryptUnprotectData", blob)


def default_path() -> str:
    return os.path.join(app_info.roaming_data_dir(), "unlock.dat")


class CredentialStore:
    """Save / load / forget the one password auto-unlock types.  Thread-safe."""

    def __init__(self, path: str | None = None, protect=protect, unprotect=unprotect):
        self.path = path or default_path()
        self._protect = protect
        self._unprotect = unprotect
        self._lock = threading.Lock()

    def has_password(self) -> bool:
        return os.path.isfile(self.path)

    def save(self, password: str) -> None:
        """Encrypt and store `password`.  Raises ValueError (bad input) or OSError (could not save)."""
        if not isinstance(password, str) or not password:
            raise ValueError("The password is empty")
        if len(password) > MAX_PASSWORD_LEN:
            raise ValueError(f"The password is longer than {MAX_PASSWORD_LEN} characters")
        if any(ch in "\r\n" for ch in password):
            raise ValueError("The password contains a line break")
        blob = _MAGIC + self._protect(password.encode("utf-8"))
        folder = os.path.dirname(self.path)
        with self._lock:
            os.makedirs(folder, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix="unlock.", suffix=".tmp", dir=folder)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(blob)
                os.replace(tmp, self.path)
            except BaseException:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise
        log.info("Remote unlock password saved (encrypted for this Windows account)")

    def load(self) -> str | None:
        """The password, or None when none is saved or the file cannot be decrypted."""
        with self._lock:
            try:
                with open(self.path, "rb") as fh:
                    raw = fh.read()
            except FileNotFoundError:
                return None
            except OSError as exc:
                log.warning("Could not read the saved unlock password: %s", exc.strerror or exc)
                return None
        if not raw.startswith(_MAGIC):
            log.warning("The saved unlock password file is not in a known format; ignoring it")
            return None
        try:
            return self._unprotect(raw[len(_MAGIC):]).decode("utf-8")
        except (OSError, UnicodeDecodeError):
            log.warning("The saved unlock password could not be decrypted (another Windows account or PC?)")
            return None

    def clear(self) -> None:
        with self._lock:
            try:
                os.remove(self.path)
            except FileNotFoundError:
                pass
        log.info("Remote unlock password forgotten")
