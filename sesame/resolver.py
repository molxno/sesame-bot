"""Convierte lo que escribe el usuario en un stream de audio reproducible.

Seguridad:
- Solo se aceptan enlaces de dominios conocidos (allowlist). Cualquier otra URL se rechaza
  antes de tocar la red: evita SSRF (p. ej. 169.254.169.254, localhost) y el extractor
  genérico de yt-dlp.
- El stream final debe ser http(s); FFmpeg además limita los protocolos (ver audio.py).
- Se rechazan directos (sin duración) y pistas más largas que el máximo configurado.

Diseño: se obtienen metadatos canónicos (Spotify / iTunes / Deezer), se busca en SoundCloud
"artista título", se puntúa con matching.score y se prueban los mejores candidatos (sin
adelantos ni DRM). YouTube queda como último recurso.
"""

from __future__ import annotations

import enum
import html
import json
import logging
import re
from dataclasses import dataclass, field, replace
from urllib.parse import quote, urlsplit

from .matching import TrackMeta, detect_variant, score, is_faithful
from .net import fetch as http_fetch

log = logging.getLogger("sesame.resolver")

YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"})
SPOTIFY_HOSTS = frozenset({"open.spotify.com"})
SOUNDCLOUD_HOSTS = frozenset({"soundcloud.com", "www.soundcloud.com", "m.soundcloud.com", "on.soundcloud.com"})
APPLE_HOSTS = frozenset({"music.apple.com"})
_SPOTIFY_TRACK = re.compile(r"^/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?track/([A-Za-z0-9]{10,40})/?$")
_SPOTIFY_PLAYLIST = re.compile(r"^/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?playlist/([A-Za-z0-9]{10,40})/?$")
_APPLE_PLAYLIST = re.compile(
    r"^/([a-z]{2}(?:-[a-z]{2})?)/playlist/([^/]+)/(pl\.[A-Za-z0-9._-]+)/?$",
    re.IGNORECASE,
)
_WHITESPACE = re.compile(r"\s+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class Kind(enum.Enum):
    TEXT = "texto"
    YOUTUBE = "YouTube"
    SPOTIFY = "Spotify"
    SPOTIFY_PLAYLIST = "Spotify playlist"
    APPLE_PLAYLIST = "Apple Music"
    SOUNDCLOUD = "SoundCloud"
    BANDCAMP = "Bandcamp"


class ResolveError(Exception):
    """Error con un mensaje apto para el usuario."""

    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


class TrackTooLong(ResolveError):
    def __init__(self, seconds: int, limit: int) -> None:
        super().__init__(f"Esa pista dura {seconds // 60} min; el máximo es {limit // 60} min.")
        self.seconds = seconds


@dataclass(frozen=True)
class Attempt:
    source: str           # etiqueta visible: SoundCloud, YouTube...
    target: str           # URL directa o texto de búsqueda
    search: bool = False  # True: `target` es texto de búsqueda


@dataclass(frozen=True)
class ResolvedTrack:
    title: str
    stream_url: str
    source: str
    duration: int
    headers: dict[str, str] = field(default_factory=dict)
    variant: str | None = None
    match_score: float | None = None


def clean_text(text: str, limit: int) -> str:
    text = _CONTROL.sub(" ", text)
    return _WHITESPACE.sub(" ", text).strip()[:limit]


def _host_ok(host: str, allowed: frozenset[str]) -> bool:
    return host in allowed


def spotify_track_id(path: str) -> str | None:
    match = _SPOTIFY_TRACK.match(path)
    return match.group(1) if match else None


def spotify_playlist_id(path: str) -> str | None:
    match = _SPOTIFY_PLAYLIST.match(path)
    return match.group(1) if match else None


def classify(query: str) -> tuple[Kind, str]:
    """Devuelve el tipo de consulta y la consulta normalizada. Lanza ResolveError si no se admite."""
    query = query.strip().strip("<>")  # Discord permite <url> para no generar vista previa
    lowered = query.lower()
    if not lowered.startswith(("http://", "https://")):
        if "://" in lowered or lowered.startswith(("file:", "data:", "javascript:", "spotify:")):
            raise ResolveError("Ese tipo de enlace no está permitido.")
        return Kind.TEXT, query

    try:
        parts = urlsplit(query)
        port = parts.port
    except ValueError:
        raise ResolveError("Ese enlace no es válido.") from None
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.username or parts.password or port not in (None, 80, 443) or not host:
        raise ResolveError("Ese enlace no está permitido.")

    if _host_ok(host, YOUTUBE_HOSTS):
        return Kind.YOUTUBE, query
    if _host_ok(host, SPOTIFY_HOSTS):
        track_id = spotify_track_id(parts.path)
        if track_id:
            return Kind.SPOTIFY, f"https://open.spotify.com/track/{track_id}"
        playlist_id = spotify_playlist_id(parts.path)
        if playlist_id:
            return Kind.SPOTIFY_PLAYLIST, f"https://open.spotify.com/playlist/{playlist_id}"
        raise ResolveError("De Spotify acepto enlaces de **canciones** y **playlists** (no álbumes).")
    if _host_ok(host, SOUNDCLOUD_HOSTS):
        return Kind.SOUNDCLOUD, query
    if _host_ok(host, APPLE_HOSTS):
        match = _APPLE_PLAYLIST.match(parts.path)
        if match:
            country, slug, playlist_id = match.group(1).lower(), match.group(2), match.group(3)
            return Kind.APPLE_PLAYLIST, f"https://music.apple.com/{country}/playlist/{slug}/{playlist_id}"
        raise ResolveError("De Apple Music acepto enlaces de **playlists**.")
    if host.endswith(".bandcamp.com") and host.count(".") == 2:
        return Kind.BANDCAMP, query
    raise ResolveError(
        "Solo acepto enlaces de SoundCloud, YouTube, Spotify, Apple Music o Bandcamp, o el nombre de la canción."
    )


def is_playlist(kind: Kind) -> bool:
    return kind in (Kind.SPOTIFY_PLAYLIST, Kind.APPLE_PLAYLIST)


def plan(kind: Kind, query: str, link_title: str | None) -> list[Attempt]:
    """Orden de fuentes a probar según el tipo de consulta (cadena de estrategias).

    YouTube bloquea los servidores en la nube, así que queda como último recurso.
    """
    if kind is Kind.TEXT:
        return [Attempt("SoundCloud", query, search=True), Attempt("YouTube", query, search=True)]
    if kind is Kind.YOUTUBE:
        attempts = [Attempt("SoundCloud", link_title, search=True)] if link_title else []
        return attempts + [Attempt("YouTube", query)]
    if kind is Kind.SPOTIFY:
        if not link_title:
            return []
        return [Attempt("SoundCloud", link_title, search=True), Attempt("YouTube", link_title, search=True)]
    if kind in (Kind.SPOTIFY_PLAYLIST, Kind.APPLE_PLAYLIST):
        return []
    return [Attempt(kind.value, query)]


# --- Búsqueda y ranking ---

_NOISE = re.compile(
    r"\((?:[^)]*)\)|\[(?:[^\]]*)\]|\b(?:official|oficial|video|videoclip|lyrics?|letra|audio|hd|hq|4k)\b",
    re.IGNORECASE,
)
PREVIEW_SECONDS = 31  # SoundCloud entrega adelantos de 30 s de canciones de pago


def search_terms(title: str) -> str:
    """Limpia títulos de YouTube/Spotify ('Artista - Canción (Video Oficial)') para buscar."""
    return clean_text(_NOISE.sub(" ", title).replace(" - ", " "), 150)


def rank_candidates(
    wanted: TrackMeta,
    entries: list[dict],
    max_seconds: int,
    min_score: float,
) -> list[tuple[float, dict]]:
    """Quita adelantos, demasiado largos y sin URL; ordena por matching.score."""
    usable: list[tuple[float, int, dict]] = []
    for index, entry in enumerate(entries):
        if not entry or not (entry.get("url") or entry.get("webpage_url")):
            continue
        duration = entry.get("duration")
        if duration is not None and (duration <= PREVIEW_SECONDS or duration > max_seconds):
            continue
        points = score(wanted, entry)
        if points >= min_score:
            usable.append((points, index, entry))
    usable.sort(key=lambda item: (-item[0], item[1]))
    return [(points, entry) for points, _, entry in usable]


def validate_info(info: dict | None, source: str, max_seconds: int) -> ResolvedTrack:
    """Comprueba el resultado de yt-dlp y lo convierte en ResolvedTrack."""
    if not info:
        raise ResolveError("sin resultado")
    if "entries" in info:
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise ResolveError("sin resultados")
        info = entries[0]
    if info.get("is_live") or info.get("live_status") in {"is_live", "is_upcoming", "post_live"}:
        raise ResolveError("No reproduzco transmisiones en directo.")
    duration = int(info.get("duration") or 0)
    if duration <= 0:
        raise ResolveError("No pude saber cuánto dura esa pista.")
    if duration > max_seconds:
        raise TrackTooLong(duration, max_seconds)
    stream_url = info.get("url") or ""
    if not stream_url.lower().startswith(("https://", "http://")):
        raise ResolveError("La fuente no devolvió un stream http(s).")
    headers = {
        str(k): str(v)
        for k, v in (info.get("http_headers") or {}).items()
        if "\r" not in str(k) + str(v) and "\n" not in str(k) + str(v)
    }
    title = clean_text(str(info.get("title") or "Sin título"), 100) or "Sin título"
    return ResolvedTrack(title=title, stream_url=stream_url, source=source, duration=duration, headers=headers)


def _http_get(url: str, *, timeout: float, limit: int) -> str:
    return http_fetch(url, timeout=timeout, limit=limit, retries=1).decode("utf-8", errors="replace")


def parse_spotify_page(page: str) -> str | None:
    """'Canción Artista' desde las etiquetas og: de la página pública de una canción."""
    title = re.search(r'<meta property="og:title" content="([^"]*)"', page)
    desc = re.search(r'<meta property="og:description" content="([^"]*)"', page)
    if not title:
        return None
    song = html.unescape(title.group(1))
    artist = html.unescape(desc.group(1)).split("·")[0].strip() if desc else ""
    return clean_text(f"{song} {artist}", 150) or None


def fetch_link_title(kind: Kind, url: str, *, timeout: float = 8.0) -> str | None:
    """Nombre de la canción (y artista) de un enlace de YouTube o Spotify ya validado."""
    try:
        if kind is Kind.SPOTIFY:
            found = parse_spotify_page(_http_get(url, timeout=timeout, limit=600_000))
            if found:
                return found
            endpoint = f"https://open.spotify.com/oembed?url={quote(url, safe='')}"
        elif kind is Kind.YOUTUBE:
            endpoint = f"https://www.youtube.com/oembed?format=json&url={quote(url, safe='')}"
        else:
            return None
        data = json.loads(_http_get(endpoint, timeout=timeout, limit=64_000))
    except Exception as exc:
        log.info("No pude leer el título de %s: %s", kind.value, exc)
        return None
    title = clean_text(str(data.get("title") or ""), 150)
    author = clean_text(str(data.get("author_name") or ""), 60)
    if author and author.lower() not in title.lower() and not author.lower().endswith(" - topic"):
        title = f"{author} {title}"
    return search_terms(title) or None


def ydl_options() -> dict:
    return {
        "format": "bestaudio/best",
        "noplaylist": True,
        "playlistend": 1,
        "quiet": True,
        "no_warnings": True,
        "socket_timeout": 15,
        "cachedir": False,
        "check_formats": False,
        "concurrent_fragment_downloads": 1,
    }


class AudioResolver:
    """Resuelve consultas de forma síncrona (se ejecuta en un hilo acotado)."""

    SEARCH_RESULTS = 10   # resultados que se piden a SoundCloud (búsqueda ligera, sin streams)
    MAX_TRIES = 4         # candidatos que se intentan abrir como máximo

    def __init__(
        self,
        max_track_seconds: int,
        max_query_chars: int,
        *,
        match_min_score: float = 55.0,
        metadata=None,
        official_only: bool = False,
        official_min_score: float = 70.0,
        duration_tolerance: int = 10,
    ) -> None:
        self.max_track_seconds = max_track_seconds
        self.max_query_chars = max_query_chars
        self.match_min_score = match_min_score
        self.metadata = metadata
        self.official_only = official_only
        self.official_min_score = official_min_score
        self.duration_tolerance = duration_tolerance

    def resolve(self, raw_query: str) -> ResolvedTrack:
        query = clean_text(raw_query, self.max_query_chars)
        if not query:
            raise ResolveError("Escribe el nombre de una canción o un enlace.")
        kind, query = classify(query)
        if is_playlist(kind):
            raise ResolveError("Esa playlist se importa con !play; no la trato como una sola canción.")
        if kind in (Kind.SOUNDCLOUD, Kind.BANDCAMP):
            return self._try(Attempt(kind.value, query))
        meta = self._canonical(kind, query)
        if kind is Kind.YOUTUBE:
            return self._with_youtube_url(meta, query)
        return self.resolve_meta(meta)

    def resolve_meta(self, meta: TrackMeta) -> ResolvedTrack:
        """Busca audio a partir de metadatos ya conocidos (p. ej. una pista de playlist)."""
        too_long: TrackTooLong | None = None
        for candidate_meta in self._soundcloud_plan(meta):
            try:
                return self._soundcloud(candidate_meta)
            except TrackTooLong as exc:
                too_long = exc
            except Exception as exc:
                log.info("Fuente SoundCloud falló (%s): %s", candidate_meta.search_query(), str(exc)[:200])
        try:
            return self._checked(
                self._annotate(self._try(Attempt("YouTube", meta.search_query(), search=True)), meta),
                meta,
            )
        except TrackTooLong as exc:
            too_long = exc
        except Exception as exc:
            log.info("Fuente YouTube falló: %s", str(exc)[:200])
        if too_long is not None:
            raise too_long
        raise self._not_found(meta)

    def _not_found(self, meta: TrackMeta) -> ResolveError:
        if self.official_only and meta.source not in ("", "query"):
            name = f"{meta.artist} — {meta.title}" if meta.artist else meta.title
            return ResolveError(
                f"No encontré la versión oficial de **{clean_text(name, 120)}** en una fuente reproducible."
            )
        return ResolveError(
            "No encontré una versión reproducible. Prueba con *canción + artista* o con un enlace de SoundCloud."
        )

    def _checked(self, track: ResolvedTrack, meta: TrackMeta) -> ResolvedTrack:
        """En modo oficial, descarta resultados de búsqueda que no sean la versión original."""
        if not self.official_only:
            return track
        candidate = {"title": track.title, "uploader": "", "duration": track.duration}
        if not is_faithful(
            meta, candidate, track.match_score if track.match_score is not None else 100.0,
            min_score=0.0, duration_tolerance=self.duration_tolerance,
        ):
            raise ResolveError(f"versión no oficial descartada: {track.title}")
        return track

    @staticmethod
    def _soundcloud_plan(meta: TrackMeta) -> list[TrackMeta]:
        """Primero con metadatos canónicos; si no hay versión reproducible, con el texto original."""
        plan = [meta]
        raw = (meta.query or "").strip()
        if raw and meta.source not in ("", "query") and raw.lower() != meta.search_query().lower():
            plan.append(TrackMeta(title=raw, duration=meta.duration, query=raw, source="query"))
        return plan

    def soundcloud_candidates(self, meta: TrackMeta) -> list[tuple[float, dict]]:
        """Candidatos puntuados (sin abrir streams). Para scripts de diagnóstico."""
        query = meta.search_query()
        found = self._extract(f"scsearch{self.SEARCH_RESULTS}:{query}", flat=True) or {}
        return rank_candidates(meta, list(found.get("entries") or []), self.max_track_seconds, min_score=0.0)

    def _canonical(self, kind: Kind, query: str) -> TrackMeta:
        lookup = self.metadata
        if kind is Kind.SPOTIFY:
            track_id = spotify_track_id(urlsplit(query).path)
            if lookup is not None and track_id:
                found = lookup.by_spotify_id(track_id)
                if found is not None:
                    return found
            title = fetch_link_title(kind, query)
            text = title or query
            if lookup is not None:
                return lookup.search(text) or TrackMeta.from_query(text)
            return TrackMeta.from_query(text)
        text = query
        if kind is Kind.YOUTUBE:
            text = fetch_link_title(kind, query) or query
        if lookup is not None:
            return lookup.search(text) or TrackMeta.from_query(text)
        return TrackMeta.from_query(text)

    def _with_youtube_url(self, meta: TrackMeta, url: str) -> ResolvedTrack:
        too_long: TrackTooLong | None = None
        try:
            return self._soundcloud(meta)
        except TrackTooLong as exc:
            too_long = exc
        except Exception as exc:
            log.info("Fuente SoundCloud falló: %s", str(exc)[:200])
        try:
            return self._annotate(self._try(Attempt("YouTube", url)), meta)
        except TrackTooLong:
            raise
        except Exception as exc:
            log.info("Fuente YouTube falló: %s", str(exc)[:200])
        if too_long is not None:
            raise too_long
        raise ResolveError(
            "No encontré una versión reproducible. Prueba con *canción + artista* o con un enlace de SoundCloud."
        )

    def _try(self, attempt: Attempt) -> ResolvedTrack:
        if attempt.search and attempt.source == "SoundCloud":
            return self._soundcloud(TrackMeta.from_query(attempt.target))
        target = f"ytsearch1:{attempt.target}" if attempt.search else attempt.target
        return validate_info(self._extract(target), attempt.source, self.max_track_seconds)

    def _soundcloud(self, meta: TrackMeta) -> ResolvedTrack:
        query = meta.search_query()
        found = self._extract(f"scsearch{self.SEARCH_RESULTS}:{query}", flat=True) or {}
        ranked = rank_candidates(meta, list(found.get("entries") or []), self.max_track_seconds, self.match_min_score)
        if self.official_only:
            ranked = [
                (points, entry)
                for points, entry in ranked
                if is_faithful(
                    meta, entry, points,
                    min_score=self.official_min_score, duration_tolerance=self.duration_tolerance,
                )
            ]
        if not ranked:
            raise ResolveError("sin coincidencias en SoundCloud")
        last_error: Exception | None = None
        for points, entry in ranked[: self.MAX_TRIES]:
            url = entry.get("url") or entry.get("webpage_url")
            try:  # las subidas oficiales suelen tener DRM: se prueba la siguiente
                track = validate_info(self._extract(url), "SoundCloud", self.max_track_seconds)
                return replace(track, variant=detect_variant(meta, entry, points), match_score=points)
            except TrackTooLong:
                raise
            except Exception as exc:
                last_error = exc
                log.debug("Candidato descartado (%s): %s", entry.get("title"), str(exc)[:120])
        raise ResolveError(f"ningún candidato reproducible: {last_error}")

    def _annotate(self, track: ResolvedTrack, meta: TrackMeta) -> ResolvedTrack:
        points = score(meta, {"title": track.title, "uploader": "", "duration": track.duration})
        return replace(track, variant=detect_variant(meta, {"title": track.title}, points), match_score=points)

    @staticmethod
    def _extract(target: str, *, flat: bool = False) -> dict | None:
        import yt_dlp  # importación diferida: los tests no necesitan red

        options = ydl_options()
        if flat:
            options.update(extract_flat="in_playlist", ignoreerrors=True)
            options.pop("playlistend", None)
            options.pop("noplaylist", None)
        with yt_dlp.YoutubeDL(options) as ydl:
            return ydl.extract_info(target, download=False)
