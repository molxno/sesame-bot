"""Metadatos canónicos {título, artista, duración, ISRC} antes de buscar audio.

Orden: Spotify Web API (si hay credenciales) → iTunes → Deezer.
Spotify (Development Mode, febrero 2026): GET /search con limit máximo 10,
GET /tracks/{id} y, solo si la playlist es del usuario autenticado,
GET /playlists/{id}/items. Client credentials no es un usuario: si /items
responde 401/403, el caller usa el embed público. No se llama a /playlists/{id}/tracks.
"""

from __future__ import annotations

import base64
import json
import logging
import re
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

from .matching import TrackMeta, query_coverage, score
from .net import DEFAULT_LIMIT, DEFAULT_TIMEOUT, NetError, fetch as default_fetch

log = logging.getLogger("sesame.metadata")

CACHE_TTL = 6 * 3600
MIN_QUERY_COVERAGE = 0.75  # el resultado debe contener ~todas las palabras pedidas (incluido el artista)
CACHE_MAX = 500
SPOTIFY_SEARCH = "https://api.spotify.com/v1/search"
SPOTIFY_TRACK = "https://api.spotify.com/v1/tracks/{id}"
SPOTIFY_PLAYLIST = "https://api.spotify.com/v1/playlists/{id}"
SPOTIFY_PLAYLIST_ITEMS = "https://api.spotify.com/v1/playlists/{id}/items"
SPOTIFY_TOKEN = "https://accounts.spotify.com/api/token"
_ISRC = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}\d{7}$")
ITUNES_SEARCH = "https://itunes.apple.com/search"
DEEZER_SEARCH = "https://api.deezer.com/search"


class TtlCache:
    """Caché en memoria con TTL y tope de entradas (las más antiguas salen primero)."""

    def __init__(
        self,
        maxsize: int = CACHE_MAX,
        ttl: float = CACHE_TTL,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.maxsize = maxsize
        self.ttl = ttl
        self._clock = clock
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: str) -> Any | None:
        now = self._clock()
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            expires, value = item
            if expires <= now:
                del self._data[key]
                return None
            self._data.move_to_end(key)
            return value

    def set(self, key: str, value: Any) -> None:
        now = self._clock()
        with self._lock:
            stale = [k for k, (exp, _) in self._data.items() if exp <= now]
            for k in stale:
                del self._data[k]
            self._data[key] = (now + self.ttl, value)
            self._data.move_to_end(key)
            while len(self._data) > self.maxsize:
                self._data.popitem(last=False)

    def __len__(self) -> int:
        return len(self._data)


def _isrc(value: object) -> str:
    text = str(value or "").strip().upper()
    return text if _ISRC.fullmatch(text) else ""


def _as_seconds(value: Any, *, millis: bool = False) -> int | None:
    try:
        n = int(value)
    except (TypeError, ValueError):
        return None
    if millis:
        n //= 1000
    return n if n > 0 else None


def _candidate(title: str, artist: str, duration: int | None) -> dict:
    return {"title": title, "uploader": artist, "duration": duration}


class MetadataLookup:
    """Busca título/artista/duración. Fallos de Spotify no interrumpen al usuario."""

    def __init__(
        self,
        *,
        client_id: str = "",
        client_secret: str = "",
        min_score: float = 55.0,
        fetch: Callable[..., bytes] = default_fetch,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        cache: TtlCache | None = None,
    ) -> None:
        self.client_id = client_id.strip()
        self.client_secret = client_secret.strip()
        self.min_score = min_score
        self._fetch = fetch
        self._sleep = sleep
        self._clock = clock
        self._cache = cache or TtlCache(clock=clock)
        self._token: str | None = None
        self._token_until = 0.0
        self._token_lock = threading.Lock()
        self._spotify_warned = False
        self._spotify_disabled = False

    @property
    def spotify_enabled(self) -> bool:
        return bool(self.client_id and self.client_secret) and not self._spotify_disabled

    def search(self, query: str) -> TrackMeta | None:
        query = " ".join(query.split())
        if not query:
            return None
        cached = self._cache.get(f"q:{query.lower()}")
        if cached is not None:
            return cached
        wanted = TrackMeta.from_query(query)
        found = None
        if self.spotify_enabled:
            found = self._spotify_search(query, wanted)
        if found is None:
            found = self._itunes(query, wanted)
        if found is None:
            found = self._deezer(query, wanted)
        if found is not None:
            self._cache.set(f"q:{query.lower()}", found)
        return found

    def by_spotify_id(self, track_id: str) -> TrackMeta | None:
        track_id = track_id.strip()
        if not track_id:
            return None
        cached = self._cache.get(f"id:{track_id}")
        if cached is not None:
            return cached
        if not self.spotify_enabled:
            return None
        try:
            data = self._spotify_json(SPOTIFY_TRACK.format(id=quote(track_id, safe="")))
        except NetError as exc:
            self._handle_spotify_status(exc)
            return None
        except Exception as exc:
            log.info("Spotify tracks falló: %s", str(exc)[:120])
            return None
        meta = self._from_spotify_track(data)
        if meta is not None:
            self._cache.set(f"id:{track_id}", meta)
        return meta

    def playlist_items(self, playlist_id: str, *, max_tracks: int) -> tuple[str, list[TrackMeta], int] | None:
        """(nombre, pistas, total) si la API entrega el contenido. None si hay que usar el embed.

        Development Mode solo devuelve ítems de playlists del usuario autenticado.
        Con client credentials Spotify responde 401: no es un fallo de la app, es el embed.
        """
        playlist_id = playlist_id.strip()
        if not playlist_id or not self.spotify_enabled:
            return None
        cap = max(1, min(int(max_tracks), 500))
        tracks: list[TrackMeta] = []
        name = "playlist"
        total = 0
        url: str | None = f"{SPOTIFY_PLAYLIST_ITEMS.format(id=quote(playlist_id, safe=''))}?limit=50&offset=0"
        pages = 0
        try:
            info = self._spotify_json(f"{SPOTIFY_PLAYLIST.format(id=quote(playlist_id, safe=''))}?fields=name")
            name = str(info.get("name") or "playlist").strip()[:120] or "playlist"
        except NetError as exc:
            if exc.status in {401, 403, 404}:
                log.info("Playlist de Spotify no accesible por API (HTTP %s); uso el embed", exc.status)
                return None
            if exc.status == 429:
                self._handle_spotify_status(exc)
                return None
            log.info("Spotify playlist falló: HTTP %s", exc.status)
            return None
        except Exception as exc:
            log.info("Spotify playlist falló: %s", str(exc)[:120])
            return None
        while url and len(tracks) < cap and pages < 10:
            pages += 1
            host = (urlsplit(url).hostname or "").lower()
            if host != "api.spotify.com":
                break
            try:
                data = self._spotify_json(url)
            except NetError as exc:
                if exc.status in {401, 403, 404}:
                    log.info("Ítems de playlist no accesibles por API (HTTP %s); uso el embed", exc.status)
                    return None
                if exc.status == 429:
                    self._handle_spotify_status(exc)
                return None
            except Exception as exc:
                log.info("Spotify playlist items falló: %s", str(exc)[:120])
                return None
            try:
                total = int(data.get("total") or total)
            except (TypeError, ValueError):
                total = len(tracks)
            for row in data.get("items") or []:
                if len(tracks) >= cap:
                    break
                item = row.get("item") if isinstance(row, dict) else None
                if item is None and isinstance(row, dict):
                    item = row.get("track")
                if not isinstance(item, dict) or item.get("type") not in (None, "track"):
                    continue
                meta = self._from_spotify_track(item)
                if meta is not None:
                    tracks.append(meta)
            nxt = data.get("next")
            url = nxt if isinstance(nxt, str) and nxt.startswith("https://api.spotify.com/") else None
        if not tracks and total > 0:
            return None
        return name, tracks, total or len(tracks)

    def _pick(self, wanted: TrackMeta, options: list[TrackMeta]) -> TrackMeta | None:
        """Mejor opción que cubra lo que escribió el usuario; si ninguna lo cubre, None (se usa su texto)."""
        if not options:
            return None
        asked = wanted.query or wanted.title
        ranked: list[tuple[float, float, int, TrackMeta]] = []
        for index, meta in enumerate(options):
            coverage = query_coverage(asked, meta.title, meta.artist)
            if coverage < MIN_QUERY_COVERAGE:
                continue
            points = score(wanted, _candidate(meta.title, meta.artist, meta.duration))
            if points < min(40.0, self.min_score):
                continue
            ranked.append((coverage, points, -index, meta))
        if not ranked:
            return None
        ranked.sort(key=lambda item: item[:3], reverse=True)
        return ranked[0][3]

    def _itunes(self, query: str, wanted: TrackMeta) -> TrackMeta | None:
        url = (
            f"{ITUNES_SEARCH}?term={quote(query)}&media=music&entity=song&limit=10"
        )
        try:
            data = json.loads(self._get(url).decode("utf-8", errors="replace"))
        except Exception as exc:
            log.info("iTunes falló: %s", str(exc)[:120])
            return None
        options: list[TrackMeta] = []
        for item in data.get("results") or []:
            title = str(item.get("trackName") or "").strip()
            artist = str(item.get("artistName") or "").strip()
            duration = _as_seconds(item.get("trackTimeMillis"), millis=True)
            if title:
                options.append(TrackMeta(title=title, artist=artist, duration=duration, query=query, source="itunes"))
        return self._pick(wanted, options)

    def _deezer(self, query: str, wanted: TrackMeta) -> TrackMeta | None:
        url = f"{DEEZER_SEARCH}?q={quote(query)}&limit=10"
        try:
            data = json.loads(self._get(url).decode("utf-8", errors="replace"))
        except Exception as exc:
            log.info("Deezer falló: %s", str(exc)[:120])
            return None
        options: list[TrackMeta] = []
        for item in data.get("data") or []:
            title = str(item.get("title") or "").strip()
            artist = str((item.get("artist") or {}).get("name") or "").strip()
            duration = _as_seconds(item.get("duration"))
            if title:
                options.append(TrackMeta(title=title, artist=artist, duration=duration, query=query, source="deezer"))
        return self._pick(wanted, options)

    def _spotify_search(self, query: str, wanted: TrackMeta) -> TrackMeta | None:
        url = f"{SPOTIFY_SEARCH}?q={quote(query)}&type=track&limit=10"
        try:
            data = self._spotify_json(url)
        except NetError as exc:
            self._handle_spotify_status(exc)
            return None
        except Exception as exc:
            log.info("Spotify search falló: %s", str(exc)[:120])
            return None
        options: list[TrackMeta] = []
        for item in ((data.get("tracks") or {}).get("items") or []):
            meta = self._from_spotify_track(item, query=query)
            if meta is not None:
                options.append(meta)
        return self._pick(wanted, options)

    def _from_spotify_track(self, data: dict | None, query: str = "") -> TrackMeta | None:
        if not data:
            return None
        title = str(data.get("name") or "").strip()
        artists = data.get("artists") or []
        artist = ", ".join(str(a.get("name") or "").strip() for a in artists if a.get("name"))
        duration = _as_seconds(data.get("duration_ms"), millis=True)
        if not title:
            return None
        return TrackMeta(
            title=title,
            artist=artist,
            duration=duration,
            query=query,
            source="spotify",
            isrc=_isrc((data.get("external_ids") or {}).get("isrc")),
        )


    def _spotify_json(self, url: str) -> dict:
        token = self._spotify_token()
        if not token:
            raise NetError(401, reason="no token")
        body = self._get(url, headers={"Authorization": f"Bearer {token}"})
        return json.loads(body.decode("utf-8", errors="replace"))

    def _spotify_token(self) -> str | None:
        if not self.spotify_enabled:
            return None
        now = self._clock()
        with self._token_lock:
            if self._token and self._token_until > now:
                return self._token
            raw = f"{self.client_id}:{self.client_secret}".encode()
            basic = base64.b64encode(raw).decode("ascii")
            try:
                body = self._fetch(
                    SPOTIFY_TOKEN,
                    method="POST",
                    data=urlencode({"grant_type": "client_credentials"}).encode(),
                    headers={
                        "Authorization": f"Basic {basic}",
                        "Content-Type": "application/x-www-form-urlencoded",
                    },
                    timeout=DEFAULT_TIMEOUT,
                    limit=DEFAULT_LIMIT,
                    retries=1,
                    sleep=self._sleep,
                )
                data = json.loads(body.decode("utf-8", errors="replace"))
            except NetError as exc:
                self._handle_spotify_status(exc)
                return None
            except Exception as exc:
                log.info("Spotify token falló: %s", str(exc)[:120])
                return None
            token = str(data.get("access_token") or "")
            expires = float(data.get("expires_in") or 3600)
            if not token:
                return None
            self._token = token
            self._token_until = now + max(30.0, expires - 30.0)
            return token

    def _handle_spotify_status(self, exc: NetError) -> None:
        if exc.status == 429:
            self._warn_spotify("429 (límite de peticiones)")
            return
        if exc.status in {401, 403}:
            self._spotify_disabled = True
            self._warn_spotify(str(exc.status))
            return
        log.info("Spotify HTTP %s", exc.status)

    def _warn_spotify(self, reason: str) -> None:
        if self._spotify_warned:
            return
        self._spotify_warned = True
        log.warning(
            "Spotify Web API no disponible (%s); uso iTunes/Deezer. El aviso no se repetirá hasta reiniciar.",
            reason,
        )

    def _get(self, url: str, headers: dict[str, str] | None = None) -> bytes:
        return self._fetch(
            url,
            method="GET",
            headers=headers,
            timeout=DEFAULT_TIMEOUT,
            limit=DEFAULT_LIMIT,
            retries=1,
            sleep=self._sleep,
        )
