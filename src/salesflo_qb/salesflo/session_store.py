"""Only Salesflo session cookies are persisted; Windows DPAPI protects the export."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
from pathlib import Path
import tempfile
import time
from urllib.parse import urlsplit

from ..domain import DataError
from .. import paths

MAGIC = b'SFSESSION1\x00'


def session_path(config_file):
    return paths.data_dir() / 'sessions' / (paths.profile_id(config_file) + '.salesflo-session')


def _dpapi(data, decrypt=False):
    if os.name != 'nt':
        raise DataError('Protected Salesflo sessions require Windows. Reconnect on the target Windows computer.')
    class Blob(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('data', ctypes.POINTER(ctypes.c_ubyte))]
    buffer = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    crypt = ctypes.WinDLL('crypt32', use_last_error=True)
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    function = crypt.CryptUnprotectData if decrypt else crypt.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                         ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    try:
        # UI_FORBIDDEN, current Windows user; never LOCAL_MACHINE protection.
        if not function(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(output)):
            raise DataError('The protected Salesflo session could not be opened or saved. Use Reconnect Salesflo on this computer.')
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.memset(buffer, 0, len(data))
        if output.data:
            ctypes.memset(output.data, 0, output.size)
            kernel.LocalFree(ctypes.cast(output.data, ctypes.c_void_p))


def protect(data):
    return _dpapi(data)


def unprotect(data):
    return _dpapi(data, decrypt=True)


def scoped_cookies(cookies, origin):
    host = urlsplit(origin).hostname
    targets = ('/OB/grid/', '/OB/invoice_reports/')
    result = []
    for cookie in cookies:
        try:
            name, value, domain, path = (cookie[key] for key in ('name', 'value', 'domain', 'path'))
            if any(not isinstance(v, str) or '\r' in v or '\n' in v for v in (name, value, domain, path)):
                raise ValueError()
            if not name or any(character in name for character in ';=, \t') or not path.startswith('/'):
                raise ValueError()
            scope = domain.lstrip('.').lower()
            if not scope or not (host == scope or host.endswith('.' + scope)):
                continue
            if not any(target == path or (target.startswith(path) and (path.endswith('/') or target[len(path):].startswith('/'))) for target in targets):
                continue
            expires = float(cookie.get('expires', -1))
            if expires != expires or expires == float('inf') or expires == -float('inf'):
                raise ValueError()
            if expires >= 0 and expires <= time.time():
                continue
            result.append({'name': name, 'value': value, 'domain': domain, 'path': path,
                           'secure': bool(cookie.get('secure', False)), 'httpOnly': bool(cookie.get('httpOnly', False)),
                           'expires': expires})
        except (KeyError, TypeError, ValueError):
            raise DataError('Invalid Salesflo session cookie data; reconnect to refresh it') from None
    if not result:
        raise DataError('No usable Salesflo session cookies were found. Complete sign-in in the browser.')
    return result


def save_session(config_file, origin, cookies, *, protector=None):
    cookies = scoped_cookies(cookies, origin)
    body = json.dumps({'version': 1, 'origin': origin, 'cookies': cookies}, ensure_ascii=True).encode('utf-8')
    encrypted = MAGIC + (protector or protect)(body)
    path = session_path(config_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        fd, filename = tempfile.mkstemp(prefix='.salesflo-session-', dir=path.parent)
        temporary = Path(filename)
        with os.fdopen(fd, 'wb') as output:
            output.write(encrypted)
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(path)
    except OSError:
        raise DataError('Could not save the new Salesflo session. The previous saved session was kept.') from None
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def load_session(config_file, origin, *, unprotector=None):
    path = session_path(config_file)
    try:
        encrypted = path.read_bytes()
        if not encrypted.startswith(MAGIC):
            raise ValueError()
        value = json.loads((unprotector or unprotect)(encrypted[len(MAGIC):]).decode('utf-8'))
        if value['version'] != 1 or value['origin'] != origin:
            raise ValueError()
        return scoped_cookies(value['cookies'], origin)
    except (OSError, ValueError, KeyError, TypeError, UnicodeError):
        raise DataError('The saved Salesflo session is unavailable or expired. Use Connect / Reconnect Salesflo.') from None
