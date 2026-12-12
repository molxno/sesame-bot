"""Playlists públicas de Spotify (embed) y Apple Music (HTML/JSON-LD). Sin APIs de pago."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from html import unescape
from urllib.parse import urlsplit

from .matching import TrackMeta
from .net import NetError, fetch as default_fetch
from .resolver import Kind, ResolveError, clean_text, spotify_playlist_id, _VIDEO_ID

log = logging.getLogger("sesame.playlists")

PLAYLIST_PAGE_LIMIT = 800_000
_ISO_DURATION = re.compile(r"^PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?$", re.IGNORECASE)
_JSON_LD = re.compile(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.IGNORECASE | re.DOTALL)
_NEXT_DATA = re.compile(
    r'<script[^>]*id=["\']__NEXT_DATA__["\'][^>]*>(.*?)</script>',
    re.IGNORECASE | re.DOTALL,
)
_APPLE_SERVER_DATA = re.compile(
    r'<script[^>]*id=["\']serialized-server-data["\'][^>]*>(.*?)</script>', re.IGNORECASE | re.DOTALL
)
_ANY_JSON_SCRIPT = re.compile(r"<script[^>]*>(.*?)</script>", re.IGNORECASE | re.DOTALL)
_OG_TITLE = re.compile(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']*)["\']', re.IGNORECASE)
_OG_TITLE_REV = re.compile(r'<meta[^>]+content=["\']([^"\']*)["\'][^>]+property=["\']og:title["\']', re.IGNORECASE)


class PlaylistError(ResolveError):
    pass


@dataclass
class Playlist:
    name: str
    tracks: list[TrackMeta] = field(default_factory=list)
    total: int = 0


def _og_title(html: str) -> str:
    m = _OG_TITLE.search(html) or _OG_TITLE_REV.search(html)
    return clean_text(unescape(m.group(1)), 120) if m else ""


def _iso_seconds(value: str) -> int | None:
    m = _ISO_DURATION.match(value.strip())
    if not m:
        return None
    hours = int(m.group(1) or 0)
    minutes = int(m.group(2) or 0)
    seconds = float(m.group(3) or 0)
    total = int(hours * 3600 + minutes * 60 + seconds)
    return total if total > 0 else None


def _ms_or_s(value: object, *, millis_keys: bool) -> int | None:
    try:
        n = int(float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if millis_keys:
        n //= 1000
    return n if n > 0 else None


def _json_blobs(html: str) -> list[object]:
    blobs: list[object] = []
    for pattern in (_NEXT_DATA, _JSON_LD):
        for match in pattern.finditer(html):
            raw = match.group(1).strip()
            if not raw:
                continue
            try:
                blobs.append(json.loads(raw))
            except json.JSONDecodeError:
                continue
    if blobs:
        return blobs
    for match in _ANY_JSON_SCRIPT.finditer(html):
        raw = match.group(1).strip()
        if len(raw) < 20 or raw[0] not in "{[":
            continue
        try:
            blobs.append(json.loads(raw))
        except json.JSONDecodeError:
            continue
    return blobs


def _artist_from(obj: dict) -> str:
    if obj.get("subtitle"):
        return str(obj["subtitle"])
    if obj.get("artistName"):
        return str(obj["artistName"])
    artists = obj.get("artists") or obj.get("byArtist")
    if isinstance(artists, dict):
        return str(artists.get("name") or "")
    if isinstance(artists, list):
        names = []
        for item in artists:
            if isinstance(item, dict) and item.get("name"):
                names.append(str(item["name"]))
            elif isinstance(item, str):
                names.append(item)
        return ", ".join(names)
    if isinstance(obj.get("artist"), dict):
        return str(obj["artist"].get("name") or "")
    if obj.get("artist"):
        return str(obj["artist"])
    return ""


def _duration_from(obj: dict) -> int | None:
    if obj.get("duration_ms") is not None:
        return _ms_or_s(obj["duration_ms"], millis_keys=True)
    if obj.get("durationInMillis") is not None:
        return _ms_or_s(obj["durationInMillis"], millis_keys=True)
    if obj.get("durationMs") is not None:
        return _ms_or_s(obj["durationMs"], millis_keys=True)
    duration = obj.get("duration")
    if isinstance(duration, str) and duration.upper().startswith("PT"):
        return _iso_seconds(duration)
    if duration is not None:
        try:
            n = int(float(duration))
        except (TypeError, ValueError):
            return None
        # Embed de Spotify usa milisegundos (>= 1000). Deezer-like usa segundos.
        if n >= 1000:
            n //= 1000
        return n if n > 0 else None
    return None


def _looks_like_track(obj: dict) -> bool:
    title = obj.get("title") or obj.get("trackName") or obj.get("name")
    if not title or not isinstance(title, str):
        return False
    if obj.get("trackList") or obj.get("tracks") or obj.get("numTracks"):
        return False
    artist = _artist_from(obj)
    duration = _duration_from(obj)
    type_name = str(obj.get("@type") or obj.get("type") or "").lower()
    if "playlist" in type_name or "album" in type_name:
        return False
    if type_name in {"musicrecording", "song", "track"}:
        return True
    if obj.get("duration_ms") is not None or obj.get("durationInMillis") is not None:
        return True
    if artist and duration:
        return True
    if obj.get("subtitle") and duration:
        return True
    return False


def _walk_tracks(obj: object, found: list[TrackMeta], seen: set[tuple[str, str]]) -> None:
    if isinstance(obj, dict):
        if _looks_like_track(obj):
            title = clean_text(str(obj.get("title") or obj.get("trackName") or obj.get("name") or ""), 100)
            artist = clean_text(_artist_from(obj), 80)
            duration = _duration_from(obj)
            key = (title.lower(), artist.lower())
            if title and key not in seen:
                seen.add(key)
                found.append(TrackMeta(title=title, artist=artist, duration=duration, source="playlist"))
        for key, value in obj.items():
            if key in {"trackList", "tracks", "items", "track", "itemListElement", "data", "songs"}:
                _walk_tracks(value, found, seen)
            elif isinstance(value, (dict, list)):
                _walk_tracks(value, found, seen)
    elif isinstance(obj, list):
        for item in obj:
            _walk_tracks(item, found, seen)


def _playlist_name(obj: object, html: str) -> str:
    names: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, dict):
            type_name = str(node.get("@type") or node.get("type") or "").lower()
            if "playlist" in type_name and node.get("name"):
                names.append(str(node["name"]))
            if node.get("name") and (node.get("trackList") or node.get("tracks") or node.get("numTracks")):
                names.append(str(node["name"]))
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for blob in _json_blobs(html) if obj is None else [obj]:
        walk(blob)
    if names:
        return clean_text(names[0], 120)
    return _og_title(html) or "playlist"


def parse_spotify_embed(html: str) -> Playlist:
    """Lista título/artista/duración desde el HTML del embed público de Spotify."""
    try:
        tracks: list[TrackMeta] = []
        seen: set[tuple[str, str]] = set()
        blobs = _json_blobs(html)
        for blob in blobs:
            _walk_tracks(blob, tracks, seen)
        name = _playlist_name(blobs[0] if blobs else None, html)
        if not tracks:
            raise PlaylistError(
                "No pude leer esa playlist de Spotify. ¿Es pública? Si Spotify cambió su página, inténtalo más tarde."
            )
        return Playlist(name=name or "playlist", tracks=tracks, total=len(tracks))
    except PlaylistError:
        raise
    except Exception:
        log.info("Parser de embed de Spotify falló", exc_info=True)
        raise PlaylistError(
            "No pude leer esa playlist de Spotify. ¿Es pública? Si Spotify cambió su página, inténtalo más tarde."
        ) from None


def _artist_index(obj: object, index: dict[str, str]) -> None:
    """Título normalizado -> artista, desde cualquier objeto con title/name + artistName."""
    if isinstance(obj, dict):
        title = obj.get("title") or obj.get("name")
        artist = obj.get("artistName")
        if isinstance(title, str) and isinstance(artist, str) and title and artist:
            index.setdefault(clean_text(title, 100).lower(), clean_text(artist, 80))
        for value in obj.values():
            if isinstance(value, (dict, list)):
                _artist_index(value, index)
    elif isinstance(obj, list):
        for item in obj:
            _artist_index(item, index)


def _fill_apple_artists(html: str, tracks: list[TrackMeta]) -> list[TrackMeta]:
    """El JSON-LD de Apple no trae artistas; están en el JSON 'serialized-server-data'."""
    if all(t.artist for t in tracks):
        return tracks
    index: dict[str, str] = {}
    for match in _APPLE_SERVER_DATA.finditer(html):
        try:
            _artist_index(json.loads(match.group(1)), index)
        except (json.JSONDecodeError, RecursionError):
            continue
    if not index:
        return tracks
    return [
        t if t.artist else TrackMeta(t.title, index.get(t.title.lower(), ""), t.duration, t.query, t.source)
        for t in tracks
    ]


def parse_apple_playlist(html: str) -> Playlist:
    """Lista título/artista/duración desde JSON-LD o JSON embebido de music.apple.com."""
    try:
        tracks: list[TrackMeta] = []
        seen: set[tuple[str, str]] = set()
        blobs = _json_blobs(html)
        for blob in blobs:
            _walk_tracks(blob, tracks, seen)
        name = _playlist_name(blobs[0] if blobs else None, html)
        if not tracks:
            raise PlaylistError(
                "No pude leer esa playlist de Apple Music. ¿Es pública? Si Apple cambió su página, inténtalo más tarde."
            )
        tracks = _fill_apple_artists(html, tracks)
        return Playlist(name=name or "playlist", tracks=tracks, total=len(tracks))
    except PlaylistError:
        raise
    except Exception:
        log.info("Parser de Apple Music falló", exc_info=True)
        raise PlaylistError(
            "No pude leer esa playlist de Apple Music. ¿Es pública? Si Apple cambió su página, inténtalo más tarde."
        ) from None


def tracks_from_youtube_flat(info: dict, *, limit: int) -> list[TrackMeta]:
    """Entradas de extract_flat: título y URL, sin abrir el stream de cada video."""
    tracks: list[TrackMeta] = []
    seen: set[str] = set()
    for entry in info.get("entries") or []:
        if not isinstance(entry, dict) or len(tracks) >= limit:
            continue
        video_id = str(entry.get("id") or "")
        url = entry.get("url") or entry.get("webpage_url") or ""
        if not (isinstance(url, str) and url.startswith(("https://", "http://"))):
            if _VIDEO_ID.fullmatch(video_id):
                url = f"https://www.youtube.com/watch?v={video_id}"
            elif isinstance(url, str) and _VIDEO_ID.fullmatch(url):
                video_id = url
                url = f"https://www.youtube.com/watch?v={video_id}"
            else:
                continue
        if url in seen:
            continue
        seen.add(url)
        title = clean_text(str(entry.get("title") or "Sin título"), 100) or "Sin título"
        channel = clean_text(str(entry.get("uploader") or entry.get("channel") or ""), 80)
        if channel.lower().endswith("- topic"):
            channel = channel[: -len("- topic")].strip(" -")
        duration = entry.get("duration")
        try:
            seconds = int(duration) if duration else None
        except (TypeError, ValueError):
            seconds = None
        if seconds is not None and seconds <= 0:
            seconds = None
        tracks.append(
            TrackMeta(title=title, artist=channel, duration=seconds, source="youtube", audio_url=url)
        )
    return tracks


def parse_youtube_playlist(info: dict, *, limit: int) -> Playlist:
    tracks = tracks_from_youtube_flat(info, limit=limit)
    if not tracks:
        raise PlaylistError("No pude leer esa playlist de YouTube. ¿Es pública?")
    name = clean_text(str(info.get("title") or info.get("playlist_title") or "playlist"), 120) or "playlist"
    try:
        total = int(info.get("playlist_count") or len(tracks))
    except (TypeError, ValueError):
        total = len(tracks)
    return Playlist(name=name, tracks=tracks, total=max(total, len(tracks)))


def take_tracks(tracks: list[TrackMeta], *, max_tracks: int, queue_free: int) -> list[TrackMeta]:
    n = max(0, min(max_tracks, queue_free, len(tracks)))
    return tracks[:n]


def _spotify_embed(playlist_id: str, fetch: Callable[..., bytes]) -> Playlist:
    embed = f"https://open.spotify.com/embed/playlist/{playlist_id}"
    html = fetch(embed, timeout=8.0, limit=PLAYLIST_PAGE_LIMIT, retries=1).decode("utf-8", errors="replace")
    return parse_spotify_embed(html)


def load_playlist(
    kind: Kind,
    url: str,
    *,
    fetch: Callable[..., bytes] = default_fetch,
    metadata=None,
    extract: Callable[..., dict] | None = None,
    max_tracks: int = 200,
) -> Playlist:
    """Descarga y parsea una playlist ya clasificada. Nunca deja escapar excepciones crudas."""
    try:
        if kind is Kind.SPOTIFY_PLAYLIST:
            playlist_id = spotify_playlist_id(urlsplit(url).path)
            if not playlist_id:
                raise PlaylistError("Ese enlace de playlist de Spotify no es válido.")
            # /items solo funciona para playlists del usuario autenticado. Client credentials
            # no lo es: si la API no entrega ítems, se usa el embed público.
            if metadata is not None and getattr(metadata, "spotify_enabled", False):
                loaded = metadata.playlist_items(playlist_id, max_tracks=max_tracks)
                if loaded is not None:
                    name, tracks, total = loaded
                    if not tracks:
                        raise PlaylistError("Esa playlist de Spotify no tiene canciones.")
                    return Playlist(name=name or "playlist", tracks=tracks, total=total or len(tracks))
            return _spotify_embed(playlist_id, fetch)
        if kind is Kind.APPLE_PLAYLIST:
            html = fetch(url, timeout=8.0, limit=PLAYLIST_PAGE_LIMIT, retries=1).decode("utf-8", errors="replace")
            return parse_apple_playlist(html)
        if kind is Kind.YOUTUBE_PLAYLIST:
            if extract is None:
                raise PlaylistError("No pude leer esa playlist de YouTube.")
            info = extract(url, limit=max_tracks)
            return parse_youtube_playlist(info, limit=max_tracks)
        raise PlaylistError("Ese tipo de playlist no está soportado.")
    except PlaylistError:
        raise
    except ResolveError as exc:
        raise PlaylistError(exc.user_message) from None
    except NetError:
        raise PlaylistError("No pude abrir esa playlist. Prueba más tarde o con otro enlace.") from None
    except Exception:
        log.info("Carga de playlist falló", exc_info=True)
        raise PlaylistError("No pude leer esa playlist. Prueba más tarde.") from None
