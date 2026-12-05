"""HTTP mínimo para APIs públicas: timeout, un reintento, tope de tamaño y hosts fijos."""

from __future__ import annotations

import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

USER_AGENT = "SesameBot/1 (+https://github.com/molxno/sesame-bot)"
DEFAULT_TIMEOUT = 8.0
DEFAULT_LIMIT = 200_000
MAX_RETRY_AFTER = 5.0

# Solo estos hosts: las URLs las construye el bot, nunca un enlace arbitrario del usuario
# (salvo music.apple.com / open.spotify.com ya validados en classify).
ALLOWED_FETCH_HOSTS = frozenset(
    {
        "open.spotify.com",
        "accounts.spotify.com",
        "api.spotify.com",
        "itunes.apple.com",
        "api.deezer.com",
        "music.apple.com",
        "www.youtube.com",
    }
)


class NetError(Exception):
    def __init__(self, status: int, *, retry_after: float | None = None, reason: str = "") -> None:
        super().__init__(reason or f"HTTP {status}")
        self.status = status
        self.retry_after = retry_after
        self.reason = reason or f"HTTP {status}"


class _HostLimitedRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        host = (urlsplit(newurl).hostname or "").lower().rstrip(".")
        if host not in ALLOWED_FETCH_HOSTS:
            raise NetError(code, reason="redirect blocked")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_opener = build_opener(_HostLimitedRedirect)


def _retry_after(headers) -> float | None:
    raw = headers.get("Retry-After") if headers is not None else None
    if not raw:
        return None
    try:
        return min(float(raw), MAX_RETRY_AFTER)
    except (TypeError, ValueError):
        return 1.0


def _read_limited(resp, limit: int) -> bytes:
    chunks: list[bytes] = []
    n = 0
    while n <= limit:
        chunk = resp.read(min(65_536, limit - n + 1))
        if not chunk:
            break
        n += len(chunk)
        if n > limit:
            extra = n - limit
            chunks.append(chunk[: len(chunk) - extra] if extra < len(chunk) else b"")
            break
        chunks.append(chunk)
    return b"".join(chunks)


def fetch(
    url: str,
    *,
    method: str = "GET",
    data: bytes | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    limit: int = DEFAULT_LIMIT,
    retries: int = 1,
    sleep=time.sleep,
) -> bytes:
    """GET/POST a un host de la allowlist. `retries` es el número de reintentos (máximo 1 en producción)."""
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    if host not in ALLOWED_FETCH_HOSTS:
        raise NetError(400, reason="host not allowed")
    if urlsplit(url).scheme not in {"https", "http"}:
        raise NetError(400, reason="scheme not allowed")

    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json, text/html;q=0.9, */*;q=0.1"}
    if headers:
        hdrs.update(headers)
    last_error: Exception | None = None
    attempts = max(1, retries + 1)
    for attempt in range(attempts):
        req = Request(url, data=data, headers=hdrs, method=method)
        try:
            with _opener.open(req, timeout=timeout) as resp:  # noqa: S310 - host allowlist + sin redirect interno
                return _read_limited(resp, limit)
        except HTTPError as exc:
            retry_after = _retry_after(exc.headers)
            last_error = NetError(exc.code, retry_after=retry_after, reason=f"HTTP {exc.code}")
            try:
                exc.close()
            except Exception:
                pass
            if exc.code in {401, 403}:
                raise last_error from None
            if attempt + 1 >= attempts:
                raise last_error from None
            wait = retry_after if exc.code == 429 and retry_after is not None else 0.4
            if wait:
                sleep(wait)
        except (URLError, TimeoutError, OSError) as exc:
            last_error = NetError(0, reason=str(exc)[:120])
            if attempt + 1 >= attempts:
                raise last_error from None
            sleep(0.4)
    raise last_error or NetError(0, reason="fetch failed")
