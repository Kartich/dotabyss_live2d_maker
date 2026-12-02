# -*- coding: utf-8 -*-
"""Browser-fingerprint HTTP layer for the Dot CDN.

The asset CDN (api.abyss-prod-r18.dotabyss.dmmgames.com, fronted by CloudFront)
rejects requests by **TLS ClientHello fingerprint**, not by proxy, cookie or
header.  Measured on the live endpoint:

    Python urllib (OpenSSL default)  -> 403
    curl.exe (Schannel)              -> 403
    curl_cffi impersonate=chrome131  -> 403
    curl_cffi impersonate=safari17_0 -> 200
    curl_cffi impersonate=firefox133 -> 200

So every download must go through curl_cffi with a *working* impersonation
profile.  This module owns that decision: it probes candidates once, caches the
winner per process/per thread, and transparently falls back to urllib when
curl_cffi is unavailable (so the tool still runs, only slower/less compatible).

Proxy handling is explicit and independent of the impersonation issue:
    DOT_HTTP_PROXY env  >  settings.json "proxy"  >  Windows system proxy
Because the CDN check is fingerprint-based, the proxy is *optional* -- it only
matters when the local network cannot reach CloudFront at all.
"""
from __future__ import annotations

import json
import os
import re
import threading
import urllib.error
import urllib.request
from pathlib import Path

# settings.json lives at the project root, one level above core/.
TOOL_DIR = Path(__file__).resolve().parent.parent

# Ordered by measured reliability.  chrome131 is kept last: it is blocked today,
# but the block list is server-side and may shift, so we still try it as a
# last resort instead of hardcoding "never use Chrome".
IMPERSONATE_CANDIDATES = ('safari17_0', 'firefox133', 'chrome124', 'chrome131')

DEFAULT_TIMEOUT = 90
CHUNK = 1024 * 1024

_thread_local = threading.local()
_active_lock = threading.Lock()
_active_impersonate: str | None = None
_override_proxy: str | None = None
_curl_cffi = None
_curl_cffi_checked = False


def set_proxy(value: str | None) -> None:
    """Pin the proxy explicitly ('' = direct).  None clears the override."""
    global _override_proxy
    _override_proxy = None if value is None else str(value).strip()


# --------------------------------------------------------------------------- #
# curl_cffi discovery
# --------------------------------------------------------------------------- #
def _load_curl_cffi():
    global _curl_cffi, _curl_cffi_checked
    if _curl_cffi_checked:
        return _curl_cffi
    with _active_lock:
        if _curl_cffi_checked:
            return _curl_cffi
        try:
            from curl_cffi import requests as creq  # type: ignore
            _curl_cffi = creq
        except Exception:
            _curl_cffi = None
        _curl_cffi_checked = True
    return _curl_cffi


def have_browser_tls() -> bool:
    return _load_curl_cffi() is not None


# --------------------------------------------------------------------------- #
# Proxy resolution
# --------------------------------------------------------------------------- #
def _settings_proxy() -> str:
    try:
        data = json.loads((TOOL_DIR / 'settings.json').read_text(encoding='utf-8'))
    except Exception:
        return ''
    for key in ('proxy', 'http_proxy', 'https_proxy'):
        value = str(data.get(key) or '').strip()
        if value:
            return value
    return ''


def _windows_proxy() -> str:
    if os.name != 'nt':
        return ''
    raw = ''
    try:
        import winreg  # type: ignore
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r'Software\Microsoft\Windows\CurrentVersion\Internet Settings')
        try:
            enabled = int(winreg.QueryValueEx(key, 'ProxyEnable')[0] or 0)
            if enabled:
                raw = str(winreg.QueryValueEx(key, 'ProxyServer')[0] or '')
        finally:
            winreg.CloseKey(key)
    except Exception:
        return ''
    if not raw:
        return ''
    # "host:port" or "http=h:p;https=h:p"
    if '=' in raw:
        for part in raw.split(';'):
            if part.lower().startswith('https='):
                return part.split('=', 1)[1].strip()
        for part in raw.split(';'):
            if part.lower().startswith('http='):
                return part.split('=', 1)[1].strip()
        return ''
    return raw.strip()


def system_proxy() -> str:
    """Return a proxy URL like http://127.0.0.1:7890, or '' for direct."""
    if _override_proxy is not None:
        candidate = _override_proxy
        if not candidate:
            return ''
        if '://' not in candidate:
            candidate = 'http://' + candidate
        return candidate
    for candidate in (os.environ.get('DOT_HTTP_PROXY', '').strip(),
                      _settings_proxy(),
                      _windows_proxy()):
        if candidate:
            if '://' not in candidate:
                candidate = 'http://' + candidate
            return candidate
    return ''


def _proxies(proxy: str) -> dict | None:
    if not proxy:
        return None
    return {'http': proxy, 'https': proxy}


# --------------------------------------------------------------------------- #
# Sessions
# --------------------------------------------------------------------------- #
def _session(proxy: str, impersonate: str):
    creq = _load_curl_cffi()
    if creq is None:
        return None
    cache = getattr(_thread_local, 'sessions', None)
    if cache is None:
        cache = {}
        _thread_local.sessions = cache
    key = (proxy or '', impersonate)
    sess = cache.get(key)
    if sess is None:
        sess = creq.Session(proxies=_proxies(proxy), impersonate=impersonate,
                            timeout=DEFAULT_TIMEOUT, verify=False,
                            allow_redirects=True)
        cache[key] = sess
    return sess


def _candidate_order() -> list[str]:
    with _active_lock:
        winner = _active_impersonate
    if winner:
        return [winner] + [c for c in IMPERSONATE_CANDIDATES if c != winner]
    return list(IMPERSONATE_CANDIDATES)


def _remember(impersonate: str) -> None:
    global _active_impersonate
    with _active_lock:
        if _active_impersonate != impersonate:
            _active_impersonate = impersonate


def active_impersonate() -> str:
    with _active_lock:
        return _active_impersonate or ''


class _UrllibResponse:
    """Minimal adapter so callers can treat urllib the same as curl_cffi."""

    def __init__(self, resp):
        self._resp = resp
        self.status_code = getattr(resp, 'status', None) or resp.getcode()
        self.headers = dict(resp.headers)

    def iter_content(self, chunk_size: int = CHUNK):
        while True:
            block = self._resp.read(chunk_size)
            if not block:
                break
            yield block

    def close(self):
        try:
            self._resp.close()
        except Exception:
            pass


def open_stream(url: str, headers: dict | None = None, timeout: int = DEFAULT_TIMEOUT,
                pinned_profile: bool = False):
    """Open `url` and return a streaming response.

    Tries browser-impersonated TLS first, retrying across profiles whenever the
    CDN answers 403 (the fingerprint-rejection status).  The first profile that
    is not rejected becomes the process-wide default for every later call.

    ``pinned_profile=True`` sends exactly one request with the profile that is
    already known to work (falling back to the first candidate when nothing is
    learned yet) and never walks the rest.  Probing uses it so a single version
    check costs one request instead of four — the CDN answers 403 both for a
    rejected fingerprint and for a missing object, and cycling profiles would
    multiply our request count for nothing.
    """
    headers = dict(headers or {})
    proxy = system_proxy()
    creq = _load_curl_cffi()
    last_error = None

    if creq is not None:
        order = _candidate_order()
        if pinned_profile:
            order = order[:1]
        for impersonate in order:
            try:
                sess = _session(proxy, impersonate)
                resp = sess.get(url, headers=headers, stream=True, timeout=timeout,
                                impersonate=impersonate)
            except Exception as exc:
                last_error = exc
                continue
            if resp.status_code in (403, 405, 406):
                # Fingerprint rejected: discard and try the next profile.
                last_error = urllib.error.HTTPError(
                    url, resp.status_code, f'blocked by CDN for TLS profile {impersonate}',
                    None, None)
                try:
                    resp.close()
                except Exception:
                    pass
                if pinned_profile:
                    # Caller asked for exactly one attempt; report the status.
                    raise last_error
                continue
            if resp.status_code >= 400:
                body = b''
                try:
                    body = next(iter(resp.iter_content(4096)), b'')
                except Exception:
                    pass
                try:
                    resp.close()
                except Exception:
                    pass
                raise urllib.error.HTTPError(url, resp.status_code, str(resp.status_code),
                                             dict(resp.headers or {}), None)
            _remember(impersonate)
            return resp

    # Fallback: plain urllib.  Works only if the CDN stops fingerprinting.
    opener = urllib.request.build_opener()
    if proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler(_proxies(proxy)))
    req = urllib.request.Request(url, headers=headers)
    with opener.open(req, timeout=timeout) as resp:
        return _UrllibResponse(resp)


def fetch_bytes(url: str, headers: dict | None = None, timeout: int = DEFAULT_TIMEOUT) -> bytes:
    """GET a small resource fully into memory."""
    resp = open_stream(url, headers=headers, timeout=timeout)
    try:
        parts = []
        for block in resp.iter_content(CHUNK):
            parts.append(block)
        return b''.join(parts)
    finally:
        try:
            resp.close()
        except Exception:
            pass


def describe() -> str:
    proxy = system_proxy() or '直连'
    tls = active_impersonate() or '未探测'
    engine = 'curl_cffi' if have_browser_tls() else 'urllib(降级)'
    return f'TLS={engine}/{tls} 代理={proxy}'
