"""Prueba en vivo dentro del contenedor, sin cookies. Imprime una tabla y la RSS.

No registra secretos ni URLs de stream. YouTube puede bloquear igual: el resultado se imprime tal cual.
Si el entrypoint no arrancó el proveedor (este script no es el comando `bot`), lo levanta en 127.0.0.1:4416.
"""

from __future__ import annotations

import os
import subprocess
import time
import urllib.request
from pathlib import Path

QUERIES = [
    "bby wow karol g",
    "neo roneo rusowsky",
    "no es casualidad willie gonzalez",
    "una aventura grupo niche",
    "salsa y control lebron brothers",
    "siempre sere tito rojas",
    "despacito",
    "hace calor plan b",
    "lo siento roberto lugo",
    "https://open.spotify.com/track/5RZprMdOg19eOPzP1Sr460",
]
# All Out 2010s, editorial pública de Spotify (alrededor de 100 canciones).
SPOTIFY_PLAYLIST = "https://open.spotify.com/playlist/37i9dQZF1DX5Ejj0EkURtP"
APPLE_PLAYLIST = "https://music.apple.com/us/playlist/todays-hits/pl.f4d106fed2bd4118b1aa1f2e9d0c23c8"
YOUTUBE_PLAYLIST = "https://www.youtube.com/playlist?list=PLFgquLnL59alCl_2TQvOiD5Vgm1hCaGSI"


def _rss(pid: int | None = None) -> int:
    target = pid or os.getpid()
    try:
        text = Path(f"/proc/{target}/status").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1])
    return 0


def _named_rss(fragment: str) -> int:
    total = 0
    proc = Path("/proc")
    if not proc.is_dir():
        return 0
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace")
        except OSError:
            continue
        if fragment in cmd:
            total += _rss(int(entry.name))
    return total


def _ping() -> bool:
    try:
        with urllib.request.urlopen("http://127.0.0.1:4416/ping", timeout=1.5) as response:
            return 200 <= getattr(response, "status", 200) < 300
    except Exception:
        return False


def _ensure_provider() -> subprocess.Popen | None:
    if _ping():
        print("Proveedor ya escuchaba en 127.0.0.1:4416")
        return None
    binary = os.environ.get("BGUTIL_BIN", "/usr/local/libexec/bgutil-pot")
    if not os.path.isfile(binary):
        print("SIN PROVEEDOR: no está el binario")
        return None
    proc = subprocess.Popen(
        [binary, "server", "--host", "127.0.0.1", "--port", "4416"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    for _ in range(40):
        if _ping():
            print("Proveedor listo en 127.0.0.1:4416")
            return proc
        if proc.poll() is not None:
            print(f"Proveedor terminó al arrancar (código {proc.returncode})")
            return proc
        time.sleep(0.5)
    print("Proveedor no respondió a /ping")
    return proc


def _stop_proc(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def _playback_rss(track) -> None:
    """Mide la RSS con yt-dlp escribiendo el audio y FFmpeg leyendo la tubería. No imprime URLs."""
    from sesame.audio import write_info_json, ytdlp_stream_args

    info = getattr(track, "info", None)
    if getattr(track, "source", "") != "YouTube" or not info:
        print("RSS reproduciendo: la pista no trae info de YouTube")
        return
    path = write_info_json(info)
    cmd = ytdlp_stream_args(
        info_json=path,
        format_id=getattr(track, "format_id", "") or "bestaudio/best",
        cookiefile=None,
        proxy=None,
    )
    limit_kb = 512 * 1024
    try:
        ytdlp = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
    except OSError as exc:
        print(f"RSS reproduciendo: yt-dlp no arrancó ({type(exc).__name__})")
        os.remove(path)
        return
    assert ytdlp.stdout is not None
    ffmpeg = subprocess.Popen(
        ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-t", "3", "-f", "null", "-"],
        stdin=ytdlp.stdout,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    ytdlp.stdout.close()
    time.sleep(1.5)
    parts = {
        "python": _rss(),
        "yt-dlp": _rss(ytdlp.pid),
        "ffmpeg": _rss(ffmpeg.pid),
        "proveedor": _provider_rss(),
        "deno": _named_rss("deno"),
    }
    total = sum(parts.values())
    detail = " ".join(f"{name}={value} kB" for name, value in parts.items())
    print(f"RSS reproduciendo {detail} total={total} kB ({total / 1024:.0f} MB) límite=512 MB")
    if total > limit_kb:
        print(f"RSS por encima del límite del contenedor ({total} kB > {limit_kb} kB)")
    _stop_proc(ytdlp)
    _stop_proc(ffmpeg)
    try:
        os.remove(path)
    except OSError:
        pass


def _provider_rss() -> int:
    total = 0
    proc = Path("/proc")
    if not proc.is_dir():
        return 0
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmd = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", errors="replace")
        except OSError:
            continue
        if "bgutil-pot" in cmd:
            total += _rss(int(entry.name))
    return total


def main() -> int:
    from dotenv import load_dotenv

    from sesame.config import Settings
    from sesame.metadata import MetadataLookup
    from sesame.playlists import load_playlist
    from sesame.resolver import AudioResolver, Kind, ResolveError

    root = Path(__file__).resolve().parents[1]
    load_dotenv(root / ".env")
    os.environ.pop("YT_COOKIES", None)
    settings = Settings.from_env()
    lookup = MetadataLookup(
        client_id=settings.spotify_client_id,
        client_secret=settings.spotify_client_secret,
        min_score=settings.match_min_score,
    )
    provider = _ensure_provider()
    resolver = AudioResolver(
        settings.max_track_seconds,
        settings.max_query_chars,
        match_min_score=settings.match_min_score,
        metadata=lookup,
        official_only=settings.official_only,
        official_min_score=settings.official_min_score,
        duration_tolerance=settings.duration_tolerance,
        youtube_search_results=settings.youtube_search_results,
        breaker=None,
    )
    print(f"RSS reposo python={_rss()} kB proveedor={_provider_rss()} kB deno={_named_rss('deno')} kB")
    print("| consulta YouTube | canal | título | duración | oficial | ISRC | PO token | s |")
    print("| --- | --- | --- | --- | --- | --- | --- | --- |")
    played = False
    for raw in QUERIES:
        started = time.perf_counter()
        try:
            track = resolver.resolve(raw)
            trace = resolver.last_trace
            sent = trace.get("accepted_query") or " | ".join(trace.get("queries") or [])
            official = trace.get("official_duration")
            delta = ""
            if official and track.duration:
                delta = f"{track.duration}s vs {official}s"
            else:
                delta = f"{track.duration}s"
            print(
                "| "
                + " | ".join(
                    [
                        str(sent).replace("|", "/"),
                        str(trace.get("channel") or "").replace("|", "/"),
                        track.title.replace("|", "/"),
                        delta,
                        str(official or ""),
                        "sí" if trace.get("isrc_used") else "no",
                        "sí" if trace.get("po_token") else "no",
                        f"{time.perf_counter() - started:.1f}",
                    ]
                )
                + " |"
            )
            print(
                f"RSS tras '{raw}' python={_rss()} kB proveedor={_provider_rss()} kB deno={_named_rss('deno')} kB",
                flush=True,
            )
            if not played and track.source == "YouTube" and track.info:
                played = True
                _playback_rss(track)
        except ResolveError as exc:
            print(f"| {raw} | ERROR | {exc.user_message.replace('|', '/')} | | | | | {time.perf_counter() - started:.1f} |")
        except Exception as exc:
            print(f"| {raw} | ERROR | {type(exc).__name__}: {str(exc)[:180].replace('|', '/')} | | | | | {time.perf_counter() - started:.1f} |")

    for label, kind, url in (
        ("spotify", Kind.SPOTIFY_PLAYLIST, SPOTIFY_PLAYLIST),
        ("apple", Kind.APPLE_PLAYLIST, APPLE_PLAYLIST),
        ("youtube", Kind.YOUTUBE_PLAYLIST, YOUTUBE_PLAYLIST),
    ):
        started = time.perf_counter()
        try:
            playlist = load_playlist(
                kind,
                url,
                metadata=lookup,
                extract=resolver.extract_playlist,
                max_tracks=settings.max_playlist_tracks,
            )
            print(
                f"PLAYLIST {label}: nombre={playlist.name!r} leidas={len(playlist.tracks)} "
                f"total={playlist.total} tope={settings.max_playlist_tracks} "
                f"{time.perf_counter() - started:.1f}s"
            )
        except Exception as exc:
            print(f"PLAYLIST {label}: ERROR {type(exc).__name__}: {str(exc)[:200]}")
    print(f"RSS final python={_rss()} kB proveedor={_provider_rss()} kB deno={_named_rss('deno')} kB")
    if provider is not None and provider.poll() is None:
        provider.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
