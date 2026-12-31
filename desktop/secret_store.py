# -*- coding: utf-8 -*-
"""Small Windows DPAPI-backed secret store for manually entered API keys.

Keys are never written to config.json or to job files.  Each entry is encrypted
with the current Windows user's DPAPI key and kept in %APPDATA%\\ZoteroBaihua\\
secrets.dat.  If DPAPI is unavailable the caller gets an empty store and can
fall back to DSH's existing credentials.
"""
from __future__ import annotations

import ctypes
import json
import os
from ctypes import wintypes
from pathlib import Path
from typing import Any

CONFIG_DIR = Path(os.environ.get("APPDATA") or Path.home()) / "ZoteroBaihua"
SECRETS_FILE = CONFIG_DIR / "secrets.dat"
_CRYPTPROTECT_UI_FORBIDDEN = 0x01


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data: bytes) -> _DATA_BLOB:
    buf = ctypes.create_string_buffer(data, len(data))
    return _DATA_BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))


def _protect(data: bytes) -> bytes:
    if os.name != "nt":
        raise OSError("DPAPI is only available on Windows")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    blob_in = _blob(data)
    blob_out = _DATA_BLOB()
    ok = crypt32.CryptProtectData(
        ctypes.byref(blob_in), "ZoteroBaihua",
        None, None, None, _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _unprotect(data: bytes) -> bytes:
    if os.name != "nt":
        raise OSError("DPAPI is only available on Windows")
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    blob_in = _blob(data)
    blob_out = _DATA_BLOB()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None,
        _CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out),
    )
    if not ok:
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _load() -> dict[str, str]:
    try:
        raw = SECRETS_FILE.read_bytes()
        data: Any = json.loads(_unprotect(raw).decode("utf-8"))
        if isinstance(data, dict):
            return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
    except Exception:
        pass
    return {}


def _save(data: dict[str, str]) -> None:
    SECRETS_FILE.parent.mkdir(parents=True, exist_ok=True)
    raw = _protect(json.dumps(data, ensure_ascii=False).encode("utf-8"))
    tmp = SECRETS_FILE.with_suffix(".tmp")
    tmp.write_bytes(raw)
    os.replace(tmp, SECRETS_FILE)


def get_secret(provider_id: str) -> str:
    return _load().get(provider_id, "")


def set_secret(provider_id: str, value: str) -> None:
    data = _load()
    data[provider_id] = value
    _save(data)


def clear_secret(provider_id: str) -> None:
    data = _load()
    if provider_id in data:
        data.pop(provider_id, None)
        _save(data)


def all_secrets() -> dict[str, str]:
    return _load()
