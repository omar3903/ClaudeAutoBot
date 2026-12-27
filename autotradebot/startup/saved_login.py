"""The paper login the start button fills in, kept where Windows keeps passwords.

It lives in the Windows Credential Manager (Control Panel -> Credential Manager -> Windows Credentials), encrypted
by Windows for this Windows user: not in the project, not in .env, never in a log or on a command line. Any program
this user runs can ask Windows for it, as with every saved password - which is why it should only ever be the
PAPER username's. ``python scripts/start.py --save-login`` writes it, ``--forget-login`` deletes it.
"""

from __future__ import annotations

import sys
from typing import NamedTuple, Optional

NAME = "AutoTradeBot: IB Gateway paper login"


class Login(NamedTuple):
    username: str
    password: str

    def __repr__(self) -> str:                                 # an error report or a log line never shows it
        return "Login(hidden)"


def supported() -> bool:
    return sys.platform == "win32"


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes as W

    _GENERIC, _THIS_COMPUTER, _NOT_FOUND = 1, 2, 1168

    class _Credential(ctypes.Structure):
        _fields_ = [("Flags", W.DWORD), ("Type", W.DWORD), ("TargetName", W.LPWSTR), ("Comment", W.LPWSTR),
                    ("LastWritten", W.FILETIME), ("CredentialBlobSize", W.DWORD),
                    ("CredentialBlob", ctypes.POINTER(ctypes.c_char)), ("Persist", W.DWORD),
                    ("AttributeCount", W.DWORD), ("Attributes", ctypes.c_void_p), ("TargetAlias", W.LPWSTR),
                    ("UserName", W.LPWSTR)]

    _api = ctypes.WinDLL("advapi32", use_last_error=True)
    _api.CredWriteW.argtypes = [ctypes.POINTER(_Credential), W.DWORD]
    _api.CredReadW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, ctypes.POINTER(ctypes.POINTER(_Credential))]
    _api.CredDeleteW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD]
    _api.CredFree.argtypes = [ctypes.c_void_p]

    def save(login: Login, name: str = NAME) -> None:
        secret = login.password.encode("utf-16-le")
        blob = ctypes.create_string_buffer(secret, len(secret))
        entry = _Credential(Type=_GENERIC, TargetName=name, CredentialBlobSize=len(secret),
                            CredentialBlob=ctypes.cast(blob, ctypes.POINTER(ctypes.c_char)),
                            Persist=_THIS_COMPUTER, UserName=login.username)
        if not _api.CredWriteW(ctypes.byref(entry), 0):
            raise ctypes.WinError(ctypes.get_last_error())

    def load(name: str = NAME) -> Optional[Login]:
        found = ctypes.POINTER(_Credential)()
        if not _api.CredReadW(name, _GENERIC, 0, ctypes.byref(found)):
            if ctypes.get_last_error() == _NOT_FOUND:
                return None
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            entry = found.contents
            secret = ctypes.string_at(entry.CredentialBlob, entry.CredentialBlobSize)
            return Login(entry.UserName or "", secret.decode("utf-16-le"))
        finally:
            _api.CredFree(found)

    def saved_at(name: str = NAME) -> Optional[int]:
        """When it was saved, as Windows counts time: tells one saved login from the next without either. None: none."""
        found = ctypes.POINTER(_Credential)()
        if not _api.CredReadW(name, _GENERIC, 0, ctypes.byref(found)):
            if ctypes.get_last_error() == _NOT_FOUND:
                return None
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            written = found.contents.LastWritten
            return written.dwHighDateTime << 32 | written.dwLowDateTime
        finally:
            _api.CredFree(found)

    def forget(name: str = NAME) -> bool:
        """Delete it. False when there was none."""
        if _api.CredDeleteW(name, _GENERIC, 0):
            return True
        if ctypes.get_last_error() == _NOT_FOUND:
            return False
        raise ctypes.WinError(ctypes.get_last_error())
else:
    def save(login: Login, name: str = NAME) -> None:
        raise OSError("saving the login needs Windows")

    def load(name: str = NAME) -> Optional[Login]:
        return None

    def saved_at(name: str = NAME) -> Optional[int]:
        return None

    def forget(name: str = NAME) -> bool:
        return False
