"""Cookies, proxy y circuito de YouTube. Sin red salvo el archivo de cookies en disco.

El proveedor de PO tokens no vive aquí: lo arranca el entrypoint del contenedor
en 127.0.0.1:4416 y el plugin de yt-dlp lo usa solo.
"""

from __future__ import annotations

import base64
import logging
import os
import re
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger("sesame.youtube")

YT_LIMIT_MESSAGE = "YouTube está limitando al bot, intenta en unos minutos."
MAX_COOKIE_BYTES = 100 * 1024
_NETSCAPE_HEADER = re.compile(r"(?im)^\s*#\s*(?:netscape http cookie file|http cookie file)\b")
_COOKIE_ROW = re.compile(r"^[^\s#][^\t]*\t(?:TRUE|FALSE)\t/[^\t]*\t(?:TRUE|FALSE)\t\d+\t[^\t]+\t.+$")
_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks5h"})
_BLOCK_MARKERS = (
    "sign in to confirm",
    "not a bot",
    "confirm you're not a bot",
    "confirm you’re not a bot",
    "http error 403",
    "http error 429",
    "403: forbidden",
    "429: too many",
    "too many requests",
)


class YoutubeBreaker:
    """Abre el circuito tras N bloqueos seguidos de YouTube. No cuenta 'no encontrado'."""

    def __init__(
        self,
        failures: int = 3,
        cooldown: float = 600,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failures = max(1, failures)
        self.cooldown = cooldown
        self._clock = clock
        self._lock = threading.Lock()
        self._consecutive = 0
        self._open_until = 0.0

    def blocked_message(self) -> str | None:
        with self._lock:
            if self._open_until <= 0:
                return None
            now = self._clock()
            if now < self._open_until:
                return YT_LIMIT_MESSAGE
            log.info("Circuito de YouTube cerrado tras el enfriamiento")
            self._open_until = 0.0
            self._consecutive = 0
            return None

    def success(self) -> None:
        with self._lock:
            self._consecutive = 0

    def failure(self, exc: BaseException) -> bool:
        """True si este error es un bloqueo de YouTube (y puede haber abierto el circuito)."""
        if not is_youtube_block(exc):
            return False
        with self._lock:
            self._consecutive += 1
            now = self._clock()
            if self._consecutive >= self.failures and self._open_until <= now:
                self._open_until = now + self.cooldown
                log.warning(
                    "Circuito de YouTube abierto %ss tras %s bloqueos seguidos",
                    int(self.cooldown),
                    self._consecutive,
                )
            return True

    def is_open(self) -> bool:
        return self.blocked_message() is not None


def is_youtube_block(exc: BaseException) -> bool:
    text = str(exc).lower()
    return any(marker in text for marker in _BLOCK_MARKERS)


def clean_proxy(raw: str) -> str:
    """http(s) o socks5. Vacío si no sirve. Nunca registra el valor."""
    raw = raw.strip()
    if not raw:
        return ""
    if any(char in raw for char in "\r\n\t "):
        log.warning("YT_PROXY ignorado: formato no válido")
        return ""
    parts = urlsplit(raw)
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme not in _PROXY_SCHEMES or not host:
        log.warning("YT_PROXY ignorado: esquema no permitido")
        return ""
    return raw


def _netscape_ok(text: str) -> bool:
    if "\x00" in text:
        return False
    lines = [line.rstrip("\r") for line in text.splitlines() if line.strip()]
    rows = [line for line in lines if not line.startswith("#")]
    if not rows:
        return False
    if not all(_COOKIE_ROW.match(line) for line in rows):
        return False
    return bool(_NETSCAPE_HEADER.search(text) or rows)


def install_cookies(raw_b64: str, directory: Path | None = None) -> Path | None:
    """Decodifica cookies.txt (Netscape, base64). Si no valen, avisa y sigue sin ellas."""
    raw_b64 = raw_b64.strip()
    if not raw_b64:
        return None
    try:
        data = base64.b64decode(raw_b64, validate=True)
    except Exception:
        log.warning("YT_COOKIES no es base64 válido; sigo sin cookies")
        return None
    if len(data) > MAX_COOKIE_BYTES:
        log.warning("YT_COOKIES supera 100 KB; sigo sin cookies")
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        log.warning("YT_COOKIES no es texto UTF-8; sigo sin cookies")
        return None
    if not _netscape_ok(text):
        log.warning("YT_COOKIES no tiene formato Netscape; sigo sin cookies")
        return None
    folder = directory or (Path(os.environ.get("HOME") or str(Path.home())) / ".cache" / "sesame")
    try:
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "cookies.txt"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text if text.endswith("\n") else text + "\n")
        remember_secret(text)
    except OSError as exc:
        log.warning("No pude guardar las cookies de YouTube (%s); sigo sin ellas", type(exc).__name__)
        return None
    log.info("Cookies de YouTube cargadas (%s bytes)", len(data))
    return path


def remember_secret(secret: str) -> None:
    """Añade un secreto a los filtros de log ya instalados, sin escribirlo."""
    if not secret:
        return
    from .logging_setup import RedactSecrets

    for handler in logging.getLogger().handlers:
        for filt in handler.filters:
            if isinstance(filt, RedactSecrets) and secret not in filt.secrets:
                filt.secrets.append(secret)
