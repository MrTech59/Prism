"""In-memory login throttling (per account+IP and per IP).

A small fixed-window counter is enough for a single-process Prism server and
keeps the database untouched on failed logins. Secrets are never stored; the
key includes only a hash of the username so memory dumps don't reveal names.
"""

from __future__ import annotations

import hashlib
import threading
import time

_lock = threading.Lock()
# key -> (window_started_at, failures, blocked_until)
_buckets: dict[str, tuple[float, int, float]] = {}


def _key(kind: str, value: str) -> str:
    digest = hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()[:24]
    return f"{kind}:{digest}"


def _check(key: str, now: float) -> float:
    """Return seconds until this key may retry (0 = allowed)."""
    with _lock:
        entry = _buckets.get(key)
        if not entry:
            return 0.0
        started, _, blocked_until = entry
        if blocked_until > now:
            return blocked_until - now
        if blocked_until and blocked_until <= now:
            _buckets.pop(key, None)
        return 0.0


def _record_failure(key: str, window: int, max_attempts: int, lockout: int, now: float) -> None:
    with _lock:
        started, count, blocked_until = _buckets.get(key, (now, 0, 0.0))
        if now - started > window and blocked_until <= now:
            started, count = now, 0
        count += 1
        if count >= max_attempts:
            blocked_until = now + lockout
        _buckets[key] = (started, count, blocked_until)


def login_blocked(ip: str, username: str, *, max_attempts: int, window_seconds: int,
                  ip_max_attempts: int | None = None) -> float:
    """Seconds until login from this IP/account may be retried (0 = allowed)."""
    now = time.monotonic()
    user_key = _key("user", f"{ip}|{username.lower()}")
    ip_key = _key("ip", ip)
    retry = _check(user_key, now)
    if retry <= 0 and ip_max_attempts:
        retry = _check(ip_key, now)
    return max(0.0, retry)


def record_login_failure(ip: str, username: str, *, max_attempts: int, window_seconds: int,
                         lockout_seconds: int, ip_max_attempts: int | None = None) -> None:
    now = time.monotonic()
    user_key = _key("user", f"{ip}|{username.lower()}")
    _record_failure(user_key, window_seconds, max_attempts, lockout_seconds, now)
    if ip_max_attempts:
        ip_key = _key("ip", ip)
        _record_failure(ip_key, window_seconds, ip_max_attempts, lockout_seconds, now)


def clear_login_failures(ip: str, username: str) -> None:
    now = time.monotonic()
    user_key = _key("user", f"{ip}|{username.lower()}")
    with _lock:
        entry = _buckets.get(user_key)
        if entry and entry[2] <= now:
            _buckets.pop(user_key, None)


def reset_all() -> None:
    """Testing helper: clear all throttle state."""
    with _lock:
        _buckets.clear()
