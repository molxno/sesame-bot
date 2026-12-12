"""Prueba en vivo dentro del contenedor, sin cookies. Imprime una tabla y la RSS.

No registra secretos ni URLs de stream. YouTube puede bloquear igual: el resultado se imprime tal cual.
Si el entrypoint no arrancó el proveedor (este script no es el comando `bot`), lo levanta en 127.0.0.1:4416.
"""

from __future__ import annotations

import os
import re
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


def _playback_rss(stream_url: str, headers: dict[str, str]) -> None:
    """Lee 3 s con FFmpeg para medir RSS reproduciendo. No imprime la URL."""
    header = "".join(f"{key}: {value}\r\n" for key, value in headers.items())
    cmd = [
        "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
        "-protocol_whitelist", "https,http,tls,tcp,crypto,hls",
    ]
    if header and "\n" not in header.replace("\r\n", ""):
        cmd += ["-headers", header]
    cmd += ["-i", stream_url, "-t", "3", "-f", "null", "-"]
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as exc:
        print(f"RSS reproduciendo: ffmpeg no arrancó ({type(exc).__name__})")
        return
    time.sleep(1.2)
    print(
        f"RSS reproduciendo python={_rss()} kB ffmpeg={_rss(proc.pid)} kB "
        f"proveedor={_named_rss('bgutil-pot')} kB deno={_named_rss('deno')} kB"
    )
    try:
        code = proc.wait(timeout=25)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = -1
    print(f"ffmpeg muestra código {code}")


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


def _sanitize(text: str) -> str:
    text = re.sub(r"https?://\S+", "[url]", text)
    text = re.sub(r"[A-Za-z0-9_\-]{40,}", "[redacted]", text)
    return text.replace("|", "/")[:240]


def _print_pot_providers() -> None:
    try:
        from yt_dlp import YoutubeDL
        from yt_dlp.extractor.youtube.pot._registry import _pot_providers

        notes: list[str] = []

        class _Log:
            def debug(self, message: object) -> None:
                text = str(message).lower()
                if "plugin" in text or "pot" in text or "bgutil" in text:
                    notes.append(_sanitize(str(message)))

            info = warning = error = debug

        with YoutubeDL({"quiet": True, "noprogress": True, "verbose": True, "logger": _Log()}):
            names = sorted(str(name) for name in _pot_providers.value)
        print("PO providers:", ", ".join(names) or "ninguno")
        for note in notes[:8]:
            print("PO note:", note)
    except Exception as exc:
        print(f"PO providers: no pude listarlos ({type(exc).__name__}: {_sanitize(str(exc))})")


def _log_extract_errors(resolver) -> None:
    original = resolver._extract

    def wrapped(target, *args, **kwargs):
        try:
            return original(target, *args, **kwargs)
        except Exception as exc:
            kind = "busqueda" if str(target).startswith("ytsearch") else "video"
            print(
                f"EXTRACT_ERR {kind} {type(exc).__name__}: {_sanitize(str(exc))} "
                f"po_token={resolver.last_trace.get('po_token')}"
            )
            _print_minter()
            raise

    resolver._extract = wrapped


def _print_minter() -> None:
    try:
        with urllib.request.urlopen("http://127.0.0.1:4416/minter_cache", timeout=2) as response:
            raw = response.read(4000)
    except Exception as exc:
        print(f"MINTER no leído ({type(exc).__name__})")
        return
    print(f"MINTER bytes={len(raw)} parece_json={raw[:1] in (b'{', b'[')}")


def _spotify_embed_hint(url: str, parsed: int) -> None:
    """Compara lo que parseó el bot con un total declarado en el HTML del embed, si existe."""
    playlist_id = url.rstrip("/").rsplit("/", 1)[-1].split("?")[0]
    embed = f"https://open.spotify.com/embed/playlist/{playlist_id}"
    try:
        request = urllib.request.Request(embed, headers={"User-Agent": "sesame-diag"})
        with urllib.request.urlopen(request, timeout=20) as response:
            html = response.read(2_500_000).decode("utf-8", "replace")
    except Exception as exc:
        print(f"EMBED {playlist_id}: no leído ({type(exc).__name__})")
        return
    declared = [
        int(number)
        for number in re.findall(
            r'"(?:totalCount|trackCount|numberOfTracks|totalTracks)"\s*:\s*(\d+)',
            html,
        )
    ]
    print(
        f"EMBED {playlist_id}: html={len(html)} declarado={declared[:8] or 'sin campo'} "
        f"parseadas={parsed}"
    )


def main() -> int:
    from dotenv import load_dotenv

    from sesame.config import Settings
    from sesame.metadata import MetadataLookup
    from sesame.playlists import load_playlist
    from sesame.resolver import AudioResolver, Kind, ResolveError
    from sesame.youtube_runtime import YoutubeBreaker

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
    _print_pot_providers()
    resolver = AudioResolver(
        settings.max_track_seconds,
        settings.max_query_chars,
        match_min_score=settings.match_min_score,
        metadata=lookup,
        official_only=settings.official_only,
        official_min_score=settings.official_min_score,
        duration_tolerance=settings.duration_tolerance,
        youtube_search_results=settings.youtube_search_results,
        breaker=YoutubeBreaker(failures=100, cooldown=600),
    )
    _log_extract_errors(resolver)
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
            if not played and track.stream_url.startswith("https://"):
                played = True
                _playback_rss(track.stream_url, track.headers)
        except ResolveError as exc:
            trace = resolver.last_trace
            print(f"| {raw} | ERROR | {exc.user_message.replace('|', '/')} | | | | {'sí' if trace.get('po_token') else 'no'} | {time.perf_counter() - started:.1f} |")
            print(f"  consultas={trace.get('queries')} po_token={trace.get('po_token')}")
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
            if label == "spotify":
                _spotify_embed_hint(url, len(playlist.tracks))
        except Exception as exc:
            print(f"PLAYLIST {label}: ERROR {type(exc).__name__}: {str(exc)[:200]}")
    print(f"RSS final python={_rss()} kB proveedor={_provider_rss()} kB deno={_named_rss('deno')} kB")
    if provider is not None and provider.poll() is None:
        provider.terminate()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
