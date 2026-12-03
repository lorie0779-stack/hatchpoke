"""Family-passcode sessions for the public Hatchpoke frontend.

GitHub Pages cannot hold a secret. The browser proves the parent knows
FAMILY_PASSCODE; this module turns that into a short-lived HMAC session.
If the passcode or SESSION_SECRET is missing or too short, callers must
fail closed and must not call Anthropic.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass

logger = logging.getLogger("hatchpoke.auth")

COOKIE_NAME = "hatchpoke_session"
PAGES_ORIGIN = "https://lorie0779-stack.github.io"
# Starlette matches this with re.fullmatch. Anchors keep a sloppy match
# from accepting localhost.evil.example.
LOCAL_ORIGIN_REGEX = r"^https?://(localhost|127\.0\.0\.1|\[::1\])(:\d+)?$"
_LOCAL_ORIGIN = re.compile(LOCAL_ORIGIN_REGEX)

MIN_PASSCODE_LEN = 4
MIN_SECRET_LEN = 16
MAX_SESSION_TTL = 7 * 24 * 60 * 60
DEFAULT_SESSION_TTL = 12 * 60 * 60
MAX_TOKEN_LEN = 512

NOT_CONFIGURED_DETAIL = "出題服務尚未完成安全設定"
QUIZ_UNAUTHORIZED_DETAIL = "請先由家長解鎖"
UNLOCK_UNAUTHORIZED_DETAIL = "密碼不對"
ORIGIN_FORBIDDEN_DETAIL = "這個網站不能使用出題服務"
QUIZ_RATE_LIMIT_DETAIL = "出題太頻繁，請稍後再試"
UNLOCK_RATE_LIMIT_DETAIL = "密碼試太多次了，請稍後再試"

# Caps stop a bad env value from turning the limiter off or storing a huge window.
_QUIZ_LIMIT_MAX = 100
_QUIZ_GLOBAL_MAX = 500
_UNLOCK_LIMIT_MAX = 30
_WINDOW_MIN = 10
_WINDOW_MAX = 24 * 60 * 60

_IP_RE = re.compile(r"^[0-9A-Fa-f:.]+$")
_warned: set[str] = set()
_warn_lock = threading.Lock()


def warn_once(code: str, message: str) -> None:
    with _warn_lock:
        if code in _warned:
            return
        _warned.add(code)
    logger.warning(message)


def _bounded_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    """Parse a positive int. Out of range or garbage keeps `default` (limit stays on)."""
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    if value < minimum:
        return default
    return min(value, maximum)


@dataclass(frozen=True)
class Settings:
    family_passcode: str
    session_secret: str
    session_ttl: int
    quiz_limit: int
    quiz_window: int
    quiz_global_limit: int
    quiz_global_window: int
    unlock_limit: int
    unlock_window: int

    @property
    def configured(self) -> bool:
        return self.configuration_problem() is None

    def configuration_problem(self) -> str | None:
        if len(self.family_passcode) < MIN_PASSCODE_LEN:
            return "FAMILY_PASSCODE missing or shorter than 4"
        if len(self.session_secret) < MIN_SECRET_LEN:
            return "SESSION_SECRET missing or shorter than 16"
        return None


def load_settings() -> Settings:
    # Read on each request so a missing secret fails closed immediately,
    # including in tests that toggle the environment.
    return Settings(
        family_passcode=os.getenv("FAMILY_PASSCODE", "").strip(),
        session_secret=os.getenv("SESSION_SECRET", "").strip(),
        session_ttl=_bounded_int(
            "SESSION_TTL_SECONDS",
            DEFAULT_SESSION_TTL,
            minimum=60,
            maximum=MAX_SESSION_TTL,
        ),
        quiz_limit=_bounded_int(
            "QUIZ_RATE_LIMIT_COUNT", 8, minimum=1, maximum=_QUIZ_LIMIT_MAX
        ),
        quiz_window=_bounded_int(
            "QUIZ_RATE_LIMIT_WINDOW", 600, minimum=_WINDOW_MIN, maximum=_WINDOW_MAX
        ),
        quiz_global_limit=_bounded_int(
            "QUIZ_GLOBAL_LIMIT_COUNT", 30, minimum=1, maximum=_QUIZ_GLOBAL_MAX
        ),
        quiz_global_window=_bounded_int(
            "QUIZ_GLOBAL_LIMIT_WINDOW",
            3600,
            minimum=_WINDOW_MIN,
            maximum=_WINDOW_MAX,
        ),
        unlock_limit=_bounded_int(
            "UNLOCK_RATE_LIMIT_COUNT", 8, minimum=1, maximum=_UNLOCK_LIMIT_MAX
        ),
        unlock_window=_bounded_int(
            "UNLOCK_RATE_LIMIT_WINDOW", 900, minimum=_WINDOW_MIN, maximum=_WINDOW_MAX
        ),
    )


def is_allowed_origin(origin: str | None) -> bool:
    if not origin:
        return False
    if origin == PAGES_ORIGIN:
        return True
    return _LOCAL_ORIGIN.fullmatch(origin) is not None


def passcode_tag(passcode: str) -> str:
    return hashlib.sha256(passcode.encode("utf-8")).hexdigest()[:32]


def passcode_matches(submitted: str, expected: str) -> bool:
    # Hash both sides so different lengths still compare in constant time.
    left = hashlib.sha256(submitted.encode("utf-8")).digest()
    right = hashlib.sha256(expected.encode("utf-8")).digest()
    return hmac.compare_digest(left, right)


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(text: str) -> bytes:
    if not text or any(ch.isspace() for ch in text):
        raise ValueError("blank")
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def issue_session_token(
    secret: str,
    passcode: str,
    ttl_seconds: int,
    now: int | None = None,
) -> str:
    if ttl_seconds <= 0:
        raise ValueError("ttl must be positive")
    issued = int(time.time()) if now is None else int(now)
    payload = {
        "v": 1,
        "exp": issued + int(ttl_seconds),
        "pc": passcode_tag(passcode),
    }
    body = _b64e(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    sig = hmac.new(secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256).digest()
    return f"{body}.{_b64e(sig)}"


def verify_session_token(
    token: str,
    secret: str,
    passcode: str,
    now: int | None = None,
) -> bool:
    if not secret or not passcode or not token or len(token) > MAX_TOKEN_LEN:
        return False
    if token.count(".") != 1:
        return False
    body, sig = token.split(".", 1)
    try:
        expected = hmac.new(
            secret.encode("utf-8"), body.encode("ascii"), hashlib.sha256
        ).digest()
        got = _b64d(sig)
    except Exception:
        return False
    if not hmac.compare_digest(expected, got):
        return False
    try:
        payload = json.loads(_b64d(body))
    except Exception:
        return False
    if not isinstance(payload, dict) or payload.get("v") != 1:
        return False
    exp = payload.get("exp")
    pc = payload.get("pc")
    if isinstance(exp, bool) or not isinstance(exp, int) or not isinstance(pc, str):
        return False
    current = int(time.time()) if now is None else int(now)
    # Cap lifetime even if a bug (or a stolen signer) stamps a far-future exp.
    if exp <= current or exp > current + MAX_SESSION_TTL + 60:
        return False
    return hmac.compare_digest(pc, passcode_tag(passcode))


def session_is_valid(
    authorization: str | None,
    cookie_token: str | None,
    settings: Settings,
) -> bool:
    """Accept a valid bearer or the HttpOnly cookie. A stale bearer must not hide a good cookie."""
    if not settings.configured:
        return False
    candidates: list[str] = []
    header = authorization or ""
    if header.lower().startswith("bearer "):
        bearer = header[7:].strip()
        if bearer:
            candidates.append(bearer)
    cookie = (cookie_token or "").strip()
    if cookie and cookie not in candidates:
        candidates.append(cookie)
    for token in candidates:
        if verify_session_token(token, settings.session_secret, settings.family_passcode):
            return True
    return False


def _usable_ip(value: str) -> bool:
    return bool(value) and len(value) <= 64 and _IP_RE.fullmatch(value) is not None


def client_ip(headers: Mapping[str, str], direct_host: str | None) -> str:
    """Prefer Fly's edge header only when we are actually on Fly.

    Off Fly, clients can spoof Fly-Client-IP and walk around a per-IP limit.
    Fly overwrites that header at the proxy; FLY_APP_NAME is set by the platform.
    """
    if os.getenv("FLY_APP_NAME", "").strip():
        fly_ip = str(headers.get("fly-client-ip", "")).strip()
        if _usable_ip(fly_ip):
            return fly_ip
    host = (direct_host or "").strip()
    if host:
        return host
    return "unknown"


class SlidingWindowLimiter:
    """In-process sliding window. One Fly machine does not share another's counters."""

    def __init__(self) -> None:
        self._events: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def reset(self) -> None:
        with self._lock:
            self._events.clear()

    def clear_key(self, key: str) -> None:
        with self._lock:
            self._events.pop(key, None)

    def _prune(self, now: float) -> None:
        stale: list[str] = []
        for key, hits in self._events.items():
            fresh = [stamp for stamp in hits if now - stamp < _WINDOW_MAX]
            if fresh:
                self._events[key] = fresh
            else:
                stale.append(key)
        for key in stale:
            del self._events[key]
        if len(self._events) > 4096:
            ordered = sorted(
                self._events.items(),
                key=lambda item: item[1][-1] if item[1] else 0,
            )
            for key, _hits in ordered[: len(self._events) - 4096]:
                del self._events[key]

    def allow(self, checks: list[tuple[str, int, float]]) -> bool:
        """Record every bucket, or none of them, so a global reject does not burn the IP bucket."""
        now = time.monotonic()
        with self._lock:
            self._prune(now)
            fresh: list[tuple[str, list[float]]] = []
            for key, limit, window in checks:
                hits = [stamp for stamp in self._events.get(key, []) if now - stamp < window]
                if limit < 1 or window <= 0 or len(hits) >= limit:
                    self._events[key] = hits
                    return False
                fresh.append((key, hits))
            for key, hits in fresh:
                hits.append(now)
                self._events[key] = hits
            return True

    def retry_after(self, checks: list[tuple[str, int, float]]) -> int:
        now = time.monotonic()
        wait = 1
        with self._lock:
            for key, limit, window in checks:
                hits = [stamp for stamp in self._events.get(key, []) if now - stamp < window]
                if hits and len(hits) >= limit:
                    wait = max(wait, int(window - (now - hits[0])) + 1)
        return wait


quiz_limiter = SlidingWindowLimiter()
unlock_limiter = SlidingWindowLimiter()
