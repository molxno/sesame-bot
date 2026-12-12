"""Convierte lo que escribe el usuario en un stream de audio reproducible.

Seguridad:
- Solo se aceptan enlaces de dominios conocidos (allowlist). Cualquier otra URL se rechaza
  antes de tocar la red: evita SSRF (p. ej. 169.254.169.254, localhost) y el extractor
  genérico de yt-dlp.
- El stream final debe ser http(s). YouTube no se lo abre FFmpeg: yt-dlp lo
  descarga con el info JSON ya resuelto. Bandcamp sí va directo a FFmpeg, que
  limita los protocolos (ver audio.py).
- Se rechazan directos (sin duración) y pistas más largas que el máximo configurado.

Diseño: metadatos oficiales (Spotify, si no iTunes, si no Deezer) y el audio solo en
YouTube. La consulta es «artista principal - título oficial». Si hay ISRC se prueba
primero. Un enlace directo de YouTube o YouTube Music se reproduce tal cual.
"""

from __future__ import annotations

import enum
import html
import json
import logging
import re
import threading
from dataclasses import dataclass, field, replace
from urllib.parse import parse_qs, quote, urlsplit

from .matching import (
    TrackMeta,
    allowed_variant_markers,
    detect_variant,
    is_faithful,
    score,
    variant_markers,
)
from .net import fetch as http_fetch
from .youtube_runtime import YT_LIMIT_MESSAGE, YoutubeBreaker, is_youtube_block

log = logging.getLogger("sesame.resolver")

YOUTUBE_HOSTS = frozenset({"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"})
SPOTIFY_HOSTS = frozenset({"open.spotify.com"})
APPLE_HOSTS = frozenset({"music.apple.com"})
UNSUPPORTED_SOURCE = "Esa fuente no está soportada."
MIX_MESSAGE = (
    "Esa lista es un mix automático de YouTube. "
    "Pega una playlist normal o el enlace del video, sin la radio."
)
_SPOTIFY_TRACK = re.compile(r"^/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?track/([A-Za-z0-9]{10,40})/?$")
_SPOTIFY_PLAYLIST = re.compile(r"^/(?:intl-[a-z]{2}(?:-[a-z]{2})?/)?playlist/([A-Za-z0-9]{10,40})/?$")
_APPLE_PLAYLIST = re.compile(
    r"^/([a-z]{2}(?:-[a-z]{2})?)/playlist/([^/]+)/(pl\.[A-Za-z0-9._-]+)/?$",
    re.IGNORECASE,
)
_VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
_LIST_ID = re.compile(r"^[A-Za-z0-9_-]{13,80}$")
_WHITESPACE = re.compile(r"\s+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


class Kind(enum.Enum):
    TEXT = "texto"
    YOUTUBE = "YouTube"
    YOUTUBE_PLAYLIST = "YouTube playlist"
    SPOTIFY = "Spotify"
    SPOTIFY_PLAYLIST = "Spotify playlist"
    APPLE_PLAYLIST = "Apple Music"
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
    source: str
    target: str
    search: bool = False


@dataclass(frozen=True)
class ResolvedTrack:
    title: str
    stream_url: str
    source: str
    duration: int
    headers: dict[str, str] = field(default_factory=dict)
    variant: str | None = None
    match_score: float | None = None
    format_id: str = ""
    webpage_url: str = ""
    # Info ya resuelta para --load-info-json. No va en repr: trae URLs firmadas.
    info: dict | None = field(default=None, compare=False, repr=False)


def clean_text(text: str, limit: int) -> str:
    text = _CONTROL.sub(" ", text)
    return _WHITESPACE.sub(" ", text).strip()[:limit]


def _host_ok(host: str, allowed: frozenset[str]) -> bool:
    return host in allowed


def _unsupported_host(host: str) -> bool:
    # soundcloud.com y subdominios: ya no hay audio de esa fuente.
    return host == "soundcloud.com" or host.endswith(".soundcloud.com")


def spotify_track_id(path: str) -> str | None:
    match = _SPOTIFY_TRACK.match(path)
    return match.group(1) if match else None


def spotify_playlist_id(path: str) -> str | None:
    match = _SPOTIFY_PLAYLIST.match(path)
    return match.group(1) if match else None


def _is_mix_list(list_id: str) -> bool:
    return list_id.startswith(("RD", "UL"))


def _youtube_ids(host: str, parts) -> tuple[str | None, str | None]:
    query = parse_qs(parts.query, keep_blank_values=False)
    video = (query.get("v") or [None])[0]
    list_id = (query.get("list") or [None])[0]
    if host == "youtu.be":
        candidate = parts.path.strip("/").split("/")[0]
        if candidate:
            video = candidate
    if not isinstance(video, str) or not _VIDEO_ID.fullmatch(video):
        video = None
    if not isinstance(list_id, str) or not _LIST_ID.fullmatch(list_id):
        list_id = None
    return video, list_id


def classify(query: str) -> tuple[Kind, str]:
    """Devuelve el tipo de consulta y la consulta normalizada. Lanza ResolveError si no se admite.

    Un `watch?v=` con `list=PL…` importa la playlist completa. `list=RD…` o `list=UL…`
    es un mix: si el enlace es el de un video, se reproduce solo ese video; si es la
    página del mix, se rechaza.
    """
    query = query.strip().strip("<>")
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
    if _unsupported_host(host):
        raise ResolveError(UNSUPPORTED_SOURCE)

    if _host_ok(host, YOUTUBE_HOSTS):
        video, list_id = _youtube_ids(host, parts)
        path = parts.path.rstrip("/") or "/"
        playlist_page = path == "/playlist" or path.endswith("/playlist")
        if list_id and _is_mix_list(list_id):
            if playlist_page or not video:
                raise ResolveError(MIX_MESSAGE)
            return Kind.YOUTUBE, f"https://www.youtube.com/watch?v={video}"
        if list_id and (playlist_page or video):
            return Kind.YOUTUBE_PLAYLIST, f"https://www.youtube.com/playlist?list={list_id}"
        if playlist_page:
            raise ResolveError("Ese enlace de playlist de YouTube no es válido.")
        return Kind.YOUTUBE, query
    if _host_ok(host, SPOTIFY_HOSTS):
        track_id = spotify_track_id(parts.path)
        if track_id:
            return Kind.SPOTIFY, f"https://open.spotify.com/track/{track_id}"
        playlist_id = spotify_playlist_id(parts.path)
        if playlist_id:
            return Kind.SPOTIFY_PLAYLIST, f"https://open.spotify.com/playlist/{playlist_id}"
        raise ResolveError("De Spotify acepto enlaces de **canciones** y **playlists** (no álbumes).")
    if _host_ok(host, APPLE_HOSTS):
        match = _APPLE_PLAYLIST.match(parts.path)
        if match:
            country, slug, playlist_id = match.group(1).lower(), match.group(2), match.group(3)
            return Kind.APPLE_PLAYLIST, f"https://music.apple.com/{country}/playlist/{slug}/{playlist_id}"
        raise ResolveError("De Apple Music acepto enlaces de **playlists**.")
    if host.endswith(".bandcamp.com") and host.count(".") == 2:
        return Kind.BANDCAMP, query
    raise ResolveError(
        "Solo acepto enlaces de YouTube, Spotify, Apple Music o Bandcamp, o el nombre de la canción."
    )


def is_playlist(kind: Kind) -> bool:
    return kind in (Kind.YOUTUBE_PLAYLIST, Kind.SPOTIFY_PLAYLIST, Kind.APPLE_PLAYLIST)


def plan(kind: Kind, query: str, link_title: str | None) -> list[Attempt]:
    """YouTube es la única fuente de audio de una búsqueda."""
    if kind is Kind.TEXT:
        return [Attempt("YouTube", query, search=True)]
    if kind is Kind.YOUTUBE:
        return [Attempt("YouTube", query)]
    if kind is Kind.SPOTIFY:
        if not link_title:
            return []
        return [Attempt("YouTube", link_title, search=True)]
    if is_playlist(kind):
        return []
    return [Attempt(kind.value, query)]


_NOISE = re.compile(
    r"\((?:[^)]*)\)|\[(?:[^\]]*)\]|\b(?:official|oficial|video|videoclip|lyrics?|letra|audio|hd|hq|4k)\b",
    re.IGNORECASE,
)
PREVIEW_SECONDS = 31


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
        if not entry or not (entry.get("url") or entry.get("webpage_url") or entry.get("id")):
            continue
        duration = entry.get("duration")
        if duration is not None and duration > max_seconds:
            continue
        if duration is not None and duration <= PREVIEW_SECONDS and (not wanted.duration or wanted.duration > PREVIEW_SECONDS):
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
    stored = None
    format_id = ""
    webpage = ""
    if source == "YouTube":
        stored = playback_info(info)
        format_id = str(info.get("format_id") or "bestaudio/best")
        webpage = youtube_page(str(info.get("webpage_url") or info.get("original_url") or ""))
    return ResolvedTrack(
        title=title,
        stream_url=stream_url,
        source=source,
        duration=duration,
        headers=headers,
        format_id=format_id,
        webpage_url=webpage,
        info=stored,
    )


def youtube_page(url: str) -> str:
    """URL de watch/youtu.be ya clasificada. Vacío si no es una página de YouTube."""
    raw = url.strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return ""
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme not in {"http", "https"} or host not in YOUTUBE_HOSTS:
        return ""
    return raw


def playback_info(info: dict) -> dict:
    """Copia JSON del info de yt-dlp, sin cookies. La usa --load-info-json."""
    import yt_dlp

    raw = dict(info)
    if not raw.get("webpage_url") and raw.get("original_url"):
        raw["webpage_url"] = raw["original_url"]
    cleaned = yt_dlp.YoutubeDL.sanitize_info(raw, True)
    headers = {
        str(key): str(value)
        for key, value in (cleaned.get("http_headers") or {}).items()
        if str(key).lower() != "cookie" and "\r" not in f"{key}{value}" and "\n" not in f"{key}{value}"
    }
    if headers:
        cleaned["http_headers"] = headers
    else:
        cleaned.pop("http_headers", None)
    cleaned.pop("cookies", None)
    return cleaned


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


def ydl_options(*, cookiefile: str | None = None, proxy: str | None = None) -> dict:
    """Opciones de yt-dlp. Sin player_client forzado: lo elige yt-dlp y el plugin pone el PO token."""
    options = {
        "format": "bestaudio/best",
        "noplaylist": True,
        "playlistend": 1,
        "quiet": True,
        "no_warnings": True,
        # El logger propio recibe el debug (ahí sale "Generating a … PO Token") y no lo imprime.
        "verbose": True,
        "socket_timeout": 15,
        "cachedir": False,
        "check_formats": False,
        "concurrent_fragment_downloads": 1,
    }
    if cookiefile:
        options["cookiefile"] = cookiefile
    if proxy:
        options["proxy"] = proxy
    return options


class _YdlLogger:
    """Recibe el debug de yt-dlp sin imprimirlo. Solo anota si pidió un PO token."""

    def __init__(self, trace: dict) -> None:
        self._trace = trace

    def _note(self, message: object) -> None:
        text = str(message).lower()
        if "po token" in text or "potoken" in text or ("bgutil" in text and "generat" in text):
            self._trace["po_token"] = True

    def debug(self, message: object) -> None:
        self._note(message)

    info = debug

    def warning(self, message: object) -> None:
        text = str(message)
        if "cookie" in text.lower():
            _warn_once("cookies", "yt-dlp: %s", _short_reason(text))

    def error(self, message: object) -> None:
        return None


_warned: set[str] = set()
_warned_lock = threading.Lock()


def _warn_once(key: str, fmt: str, *args: object) -> None:
    """Un aviso por clave y por proceso: el log no se llena si YouTube insiste."""
    with _warned_lock:
        if key in _warned:
            return
        _warned.add(key)
    log.warning(fmt, *args)


def _short_reason(text: str) -> str:
    """Motivo legible del error de yt-dlp, sin URLs y acotado."""
    text = re.sub(r"https?://\S+", "<url>", str(text))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:240]


class AudioResolver:
    """Resuelve consultas de forma síncrona (se ejecuta en un hilo acotado)."""

    MAX_TRIES = 4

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
        youtube_search_results: int = 5,
        cookiefile: str | None = None,
        proxy: str | None = None,
        breaker: YoutubeBreaker | None = None,
    ) -> None:
        self.max_track_seconds = max_track_seconds
        self.max_query_chars = max_query_chars
        self.match_min_score = match_min_score
        self.metadata = metadata
        self.official_only = official_only
        self.official_min_score = official_min_score
        self.duration_tolerance = duration_tolerance
        self.youtube_search_results = max(1, min(10, int(youtube_search_results)))
        self.cookiefile = cookiefile or None
        self.proxy = proxy or None
        self.breaker = breaker or YoutubeBreaker()
        self._tls = threading.local()

    def refresh(self, track: ResolvedTrack) -> ResolvedTrack:
        """Una extracción nueva de la misma página de YouTube. La usa un audio con URL vencida."""
        page = youtube_page(track.webpage_url)
        if not page:
            raise ResolveError("No pude actualizar el audio de YouTube.")
        return self._play_url(page, "YouTube", youtube=True)

    def resolve(self, raw_query: str) -> ResolvedTrack:
        self._new_job()
        query = clean_text(raw_query, self.max_query_chars)
        if not query:
            raise ResolveError("Escribe el nombre de una canción o un enlace.")
        kind, query = classify(query)
        if is_playlist(kind):
            raise ResolveError("Esa playlist se importa con !play; no la trato como una sola canción.")
        if kind is Kind.YOUTUBE:
            return self._play_url(query, "YouTube", youtube=True)
        if kind is Kind.BANDCAMP:
            return self._play_url(query, "Bandcamp", youtube=False)
        meta = self._canonical(kind, query)
        return self.resolve_meta(meta)

    def _job(self) -> dict:
        job = getattr(self._tls, "job", None)
        if job is None:
            job = {
                "hit_block": False,
                "trace": {
                    "queries": [],
                    "isrc_used": False,
                    "channel": "",
                    "accepted_query": "",
                    "po_token": False,
                    "official_duration": None,
                },
            }
            self._tls.job = job
        return job

    def _new_job(self, official_duration=None) -> dict:
        job = {
            "hit_block": False,
            "trace": {
                "queries": [],
                "isrc_used": False,
                "channel": "",
                "accepted_query": "",
                "po_token": False,
                "official_duration": official_duration,
            },
        }
        self._tls.job = job
        return job

    def _block(self, exc: BaseException) -> bool:
        """¿Es un bloqueo de YouTube? Cuenta para el circuito una sola vez por petición y deja el motivo en el log."""
        if not is_youtube_block(exc):
            return False
        job = self._job()
        if not job["hit_block"]:
            job["hit_block"] = True
            log.warning("YouTube rechazó al bot: %s", _short_reason(exc))
            self.breaker.failure(exc)
        return True

    @property
    def last_trace(self) -> dict:
        return self._job()["trace"]

    def resolve_meta(self, meta: TrackMeta) -> ResolvedTrack:
        """Busca audio en YouTube a partir de metadatos ya conocidos."""
        job = self._new_job(meta.duration)
        blocked = self.breaker.blocked_message()
        if blocked:
            raise ResolveError(blocked)
        meta = self._with_official_metadata(meta)
        job["trace"]["official_duration"] = meta.duration
        if meta.audio_url:
            job["trace"]["accepted_query"] = meta.audio_url
            return self._play_url(meta.audio_url, "YouTube", youtube=True)
        if meta.isrc:
            track = self._search_youtube(meta, meta.isrc)
            if track is not None:
                job["trace"]["isrc_used"] = True
                return track
        if not job["hit_block"]:
            track = self._search_youtube(meta, meta.search_query())
            if track is not None:
                return track
        if job["hit_block"]:
            raise ResolveError(YT_LIMIT_MESSAGE)
        raise self._not_found(meta)

    def extract_playlist(self, url: str, *, limit: int) -> dict:
        """Lista una playlist de YouTube sin resolver cada video."""
        blocked = self.breaker.blocked_message()
        if blocked:
            raise ResolveError(blocked)
        self._new_job()
        try:
            info = self._extract(url, flat=True, playlist_end=limit) or {}
        except ResolveError:
            raise
        except Exception as exc:
            if self._block(exc):
                raise ResolveError(YT_LIMIT_MESSAGE) from exc
            raise
        self.breaker.success()
        return info

    def youtube_candidates(self, meta: TrackMeta) -> list[tuple[float, dict]]:
        """Candidatos puntuados (sin abrir streams). Para scripts de diagnóstico."""
        query = meta.search_query()
        found = self._extract(f"ytsearch{self.youtube_search_results}:{query}", flat=True) or {}
        return rank_candidates(meta, list(found.get("entries") or []), self.max_track_seconds, min_score=0.0)

    def _with_official_metadata(self, meta: TrackMeta) -> TrackMeta:
        if meta.audio_url or self.metadata is None:
            return meta
        if meta.source in {"spotify", "itunes", "deezer"} and meta.artist and meta.title:
            return meta
        text = " ".join(part for part in (meta.artist, meta.title) if part).strip()
        if not text:
            return meta
        found = self.metadata.search(text)
        if found is None:
            return meta
        return replace(found, query=meta.query or text, audio_url="")

    def _canonical(self, kind: Kind, query: str) -> TrackMeta:
        lookup = self.metadata
        if kind is Kind.SPOTIFY:
            track_id = spotify_track_id(urlsplit(query).path)
            if lookup is not None and track_id:
                found = lookup.by_spotify_id(track_id)
                if found is not None:
                    return replace(found, query=query)
            title = fetch_link_title(kind, query)
            text = title or query
            if lookup is not None:
                return lookup.search(text) or TrackMeta.from_query(text)
            return TrackMeta.from_query(text)
        if lookup is not None:
            return lookup.search(query) or TrackMeta.from_query(query)
        return TrackMeta.from_query(query)

    def _not_found(self, meta: TrackMeta) -> ResolveError:
        if self.official_only and meta.source not in ("", "query"):
            name = f"{meta.artist} — {meta.title}" if meta.artist else meta.title
            safe = clean_text(name, 120).replace("*", "").replace("`", "").replace("@", "")
            return ResolveError(f"No encontré la versión oficial de **{safe}**")
        return ResolveError(
            "No encontré una versión reproducible. Prueba con *canción + artista* o con un enlace de YouTube."
        )

    def _checked(self, track: ResolvedTrack, meta: TrackMeta) -> ResolvedTrack:
        """En modo oficial, descarta un resultado ya abierto que no sea la versión original."""
        if not self.official_only:
            return track
        candidate = {"title": track.title, "uploader": "", "duration": track.duration}
        points = track.match_score if track.match_score is not None else score(meta, candidate)
        if not is_faithful(meta, candidate, points, min_score=0.0, duration_tolerance=self.duration_tolerance):
            raise ResolveError(f"versión no oficial descartada: {track.title}")
        return track

    def _play_url(self, url: str, source: str, *, youtube: bool) -> ResolvedTrack:
        if youtube:
            blocked = self.breaker.blocked_message()
            if blocked:
                raise ResolveError(blocked)
        try:
            info = self._extract(url)
        except Exception as exc:
            if youtube and self._block(exc):
                raise ResolveError(YT_LIMIT_MESSAGE) from exc
            raise
        if youtube:
            self.breaker.success()
        if isinstance(info, dict):
            self._job()["trace"]["channel"] = str(info.get("channel") or info.get("uploader") or "")
        return validate_info(info, source, self.max_track_seconds)

    def _search_youtube(self, meta: TrackMeta, query: str) -> ResolvedTrack | None:
        query = query.strip()
        if not query:
            return None
        blocked = self.breaker.blocked_message()
        if blocked:
            raise ResolveError(blocked)
        self._job()["trace"].setdefault("queries", []).append(query)
        try:
            found = self._extract(f"ytsearch{self.youtube_search_results}:{query}", flat=True) or {}
        except Exception as exc:
            if self._block(exc):
                return None
            log.info("Búsqueda de YouTube falló: %s", _short_reason(exc))
            return None
        self.breaker.success()
        floor = self.official_min_score if self.official_only else self.match_min_score
        ranked = rank_candidates(meta, list(found.get("entries") or []), self.max_track_seconds, floor)
        tries = 0
        for points, entry in ranked:
            if tries >= self.MAX_TRIES:
                break
            if self.official_only and not _plausible(meta, entry, self.duration_tolerance):
                continue
            url = _watch_url(entry)
            if not url:
                continue
            tries += 1
            try:
                info = self._extract(url)
            except TrackTooLong:
                raise
            except Exception as exc:
                if self._block(exc):
                    return None
                continue
            self.breaker.success()
            if not info:
                continue
            full_points = score(meta, info)
            if self.official_only and not is_faithful(
                meta,
                info,
                max(points, full_points),
                min_score=self.official_min_score,
                duration_tolerance=self.duration_tolerance,
            ):
                continue
            try:
                track = validate_info(info, "YouTube", self.max_track_seconds)
            except TrackTooLong:
                raise
            except ResolveError:
                continue
            channel = str(info.get("channel") or info.get("uploader") or entry.get("channel") or entry.get("uploader") or "")
            trace = self._job()["trace"]
            trace["channel"] = channel
            trace["accepted_query"] = query
            return replace(track, variant=detect_variant(meta, info, full_points), match_score=full_points)
        return None

    def _extract(self, target: str, *, flat: bool = False, playlist_end: int | None = None) -> dict | None:
        import yt_dlp

        options = ydl_options(cookiefile=self.cookiefile, proxy=self.proxy)
        options["logger"] = _YdlLogger(self._job()["trace"])
        if flat:
            options.update(extract_flat="in_playlist")
            options.pop("noplaylist", None)
            options.pop("playlistend", None)
            if playlist_end:
                options["playlistend"] = int(playlist_end)
                options["ignoreerrors"] = True
        with yt_dlp.YoutubeDL(options) as ydl:
            return ydl.extract_info(target, download=False)


def _plausible(meta: TrackMeta, entry: dict, tolerance: int) -> bool:
    blob = f"{entry.get('title') or ''} {entry.get('uploader') or entry.get('channel') or ''}"
    if variant_markers(blob) - allowed_variant_markers(meta):
        return False
    duration = entry.get("duration")
    if meta.duration and duration and abs(int(duration) - int(meta.duration)) > tolerance:
        return False
    return True


def _watch_url(entry: dict) -> str | None:
    url = entry.get("url") or entry.get("webpage_url") or ""
    if isinstance(url, str) and url.startswith(("https://", "http://")):
        return url
    video_id = entry.get("id") or (url if isinstance(url, str) and _VIDEO_ID.fullmatch(url) else "")
    if isinstance(video_id, str) and _VIDEO_ID.fullmatch(video_id):
        return f"https://www.youtube.com/watch?v={video_id}"
    return None
