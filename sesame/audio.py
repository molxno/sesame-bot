"""Fuentes de audio: streams vía FFmpeg, TTS y el mezclador que atenúa la música.

YouTube no se abre con FFmpeg: googlevideo responde 403 si no lo baja el propio
yt-dlp (cookies, PO token, fragmentos). Un subproceso escribe el audio en stdout
y FFmpeg solo decodifica esa tubería. Bandcamp entrega un archivo http(s) estable,
sin esa firma, y sigue yendo directo a FFmpeg. El tono de prueba no pasa por aquí.
"""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable
from urllib.parse import parse_qs, urlsplit

import audioop
import discord
from discord.utils import MISSING
from gtts import gTTS

from .resolver import ResolveError, ResolvedTrack
from .youtube_runtime import is_youtube_block

log = logging.getLogger("sesame.audio")

# Solo protocolos de red: FFmpeg nunca abrirá file:, concat:, pipe:, etc. desde una URL remota.
_PROTOCOLS = "https,http,tls,tcp,crypto,hls"
_URL_IN_TEXT = re.compile(r"https?://\S+", re.IGNORECASE)
_STOP_TIMEOUT = 3.0
# Un GuildPlayer no abre la siguiente pista hasta que esta termina, así que hay
# como máximo un yt-dlp por servidor de voz. MAX_VOICE_GUILDS acota el total.


def mix_duck(music: bytes, voice: bytes, duck: float) -> bytes:
    """Mezcla voz a volumen pleno con música atenuada (PCM s16le estéreo)."""
    n = max(len(music), len(voice))
    n -= n % 2
    if n <= 0:
        return voice or music
    music = music[:n].ljust(n, b"\x00")
    voice = voice[:n].ljust(n, b"\x00")
    return audioop.add(audioop.mul(music, 2, duck), voice, 2)


def ffmpeg_proxy_args(proxy: str | None) -> str:
    """-http_proxy solo para http(s). socks5 va en el entorno del proceso (FFmpeg no lo tunela igual)."""
    if not proxy:
        return ""
    scheme = proxy.split(":", 1)[0].lower()
    if scheme in {"http", "https"}:
        return f" -http_proxy {shlex.quote(proxy)}"
    return ""


def _format_arg(format_id: str) -> str:
    text = (format_id or "").strip()
    if not text or text.startswith("-") or any(char in text for char in "\r\n\t "):
        return "bestaudio/best"
    return text


def ytdlp_stream_args(
    *,
    info_json: str,
    format_id: str,
    cookiefile: str | None,
    proxy: str | None,
) -> list[str]:
    """Argumentos de `python -m yt_dlp` que escriben el audio en stdout. Sin shell.

    Hereda el entorno del bot: así siguen disponibles Deno y los plugins de PO token.
    No lleva --exec ni postprocesadores. Las cookies entran solo como ruta, y solo si el archivo existe.
    """
    cmd = [
        sys.executable,
        "-m",
        "yt_dlp",
        "--no-progress",
        "-q",
        "--no-warnings",
        "--no-cache-dir",
        "-f",
        _format_arg(format_id),
        "-o",
        "-",
        "--load-info-json",
        info_json,
    ]
    if cookiefile and os.path.isfile(cookiefile):
        cmd.extend(["--cookies", cookiefile])
    if proxy and not proxy.startswith("-") and not any(char in proxy for char in "\r\n\t "):
        cmd.extend(["--proxy", proxy])
    return cmd


def _expire_at(url: str) -> int | None:
    try:
        raw = (parse_qs(urlsplit(url).query).get("expire") or [None])[0]
    except ValueError:
        return None
    if raw and str(raw).isdigit():
        return int(raw)
    return None


def urls_expired(info: dict | None, *, now: float | None = None, margin: float = 30.0) -> bool:
    """True si la URL firmada de YouTube ya venció (o está a punto de hacerlo)."""
    if not info:
        return False
    moment = time.time() if now is None else now
    urls: list[str] = []
    selected = info.get("url")
    if isinstance(selected, str):
        urls.append(selected)
    format_id = info.get("format_id")
    for item in info.get("formats") or []:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            continue
        if format_id and item.get("format_id") not in (None, format_id):
            continue
        urls.append(item["url"])
    stamps = [stamp for stamp in (_expire_at(url) for url in urls) if stamp is not None]
    if not stamps:
        return False
    return min(stamps) <= moment + margin


def _info_for_disk(info: dict) -> dict:
    """El JSON temporal no guarda cookies: esas van aparte, por --cookies."""
    cleaned = dict(info)
    headers = {
        str(key): str(value)
        for key, value in (cleaned.get("http_headers") or {}).items()
        if str(key).lower() != "cookie"
    }
    if headers:
        cleaned["http_headers"] = headers
    else:
        cleaned.pop("http_headers", None)
    cleaned.pop("cookies", None)
    return cleaned


def write_info_json(info: dict, path: str | None = None) -> str:
    """Escribe el info JSON con modo 0600. Si path es None, crea un temporal."""
    payload = json.dumps(_info_for_disk(info), ensure_ascii=False).encode("utf-8")
    if path is None:
        fd, path = tempfile.mkstemp(prefix="sesame-yt-", suffix=".json")
    else:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def _signal_process(proc: subprocess.Popen, *, terminate: bool) -> None:
    group = bool(getattr(proc, "_sesame_group", False)) and os.name != "nt"
    if group:
        try:
            os.killpg(proc.pid, signal.SIGTERM if terminate else signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        if terminate:
            proc.terminate()
        else:
            proc.kill()
    except OSError:
        pass


def _as_process(obj: object) -> subprocess.Popen | None:
    """Acepta el Popen real y los dobles de test. Ignora el centinela de discord.py."""
    poll = getattr(obj, "poll", None)
    wait = getattr(obj, "wait", None)
    if callable(poll) and callable(wait) and getattr(obj, "pid", None) is not None:
        return obj  # type: ignore[return-value]
    return None


def _stop_process(proc: subprocess.Popen | None) -> None:
    """SIGTERM, y SIGKILL si no muere. Siempre hace wait para no dejar zombis."""
    if proc is None:
        return
    if proc.poll() is None:
        _signal_process(proc, terminate=True)
        try:
            proc.wait(timeout=_STOP_TIMEOUT)
        except subprocess.TimeoutExpired:
            _signal_process(proc, terminate=False)
            try:
                proc.wait(timeout=_STOP_TIMEOUT)
            except subprocess.TimeoutExpired:
                log.warning("No pude terminar el proceso pid=%s", getattr(proc, "pid", "?"))
        return
    try:
        proc.wait(timeout=0.2)
    except Exception:
        pass


def _drain_stderr(stream: io.BufferedReader | None, buf: io.BytesIO) -> None:
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            buf.write(chunk)
    except Exception:
        log.debug("stderr de yt-dlp cerrado", exc_info=True)


class _NullIO:
    """stdin de recambio: el hilo de FFmpeg puede cerrarlo aunque el proceso ya murió."""

    def close(self) -> None:
        return None

    def write(self, data: bytes) -> int:
        return len(data)

    def read(self, n: int = -1):
        # None corta el lector de stderr de discord.py. b"" lo deja girando.
        return None


class _PlayState:
    def __init__(self) -> None:
        self.stopping = False
        self.failure: str | None = None
        self.blocked = False
        self.block_counted = False
        self.proc: subprocess.Popen | None = None
        self.json_path: str | None = None
        self.refreshed = False
        self.lock = threading.Lock()

    def note(self, text: str, *, counted: bool = False, blocked: bool | None = None) -> None:
        raw = text or ""
        clean = _URL_IN_TEXT.sub("[url]", raw).strip()
        self.failure = (clean or "yt-dlp terminó sin audio")[:500]
        self.blocked = is_youtube_block(RuntimeError(raw)) if blocked is None else blocked
        self.block_counted = counted


class StreamError(Exception):
    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


class _YtdlpFeed:
    """Stdout de yt-dlp. Si la URL venció, reextrae una sola vez antes de cerrar la tubería."""

    def __init__(
        self,
        track: ResolvedTrack,
        state: _PlayState,
        *,
        cookiefile: str | None,
        proxy: str | None,
        refresh: Callable[[ResolvedTrack], ResolvedTrack] | None,
    ) -> None:
        self._track = track
        self._state = state
        self._cookiefile = cookiefile
        self._proxy = proxy
        self._refresh = refresh
        self._stdout: io.BufferedReader | None = None
        self._stderr_buf = io.BytesIO()
        self._err_thread: threading.Thread | None = None
        self._booted = False
        self._got_audio = False

    def read(self, n: int = -1) -> bytes:
        if self._state.stopping:
            return b""
        if self._stdout is None:
            if self._booted:
                return b""
            self._booted = True
            if not self._boot():
                return b""
        data = self._read_some(n)
        if data:
            self._got_audio = True
            if not self._state.stopping:
                self._state.failure = None
                self._state.blocked = False
                self._state.block_counted = False
            return data
        if self._got_audio or self._state.stopping:
            self._reap()
            return b""
        text = self._reap()
        if self._state.stopping:
            return b""
        if self._should_retry(text):
            log.info("yt-dlp rechazó el audio guardado; reextraigo una vez")
            if not self._refresh_once() or self._state.stopping or not self._spawn(self._track):
                return b""
            data = self._read_some(n)
            if data:
                self._got_audio = True
                self._state.failure = None
                self._state.blocked = False
                self._state.block_counted = False
                return data
            if self._state.stopping:
                return b""
            text = self._reap()
        if not self._got_audio and not self._state.stopping:
            code = self._state.proc.returncode if self._state.proc is not None else None
            self._state.note(text or f"yt-dlp terminó con código {code}")
        return b""

    def _boot(self) -> bool:
        if urls_expired(self._track.info) and not self._state.refreshed and self._refresh is not None:
            log.info("URLs de YouTube vencidas; reextraigo una vez")
            if not self._refresh_once() or self._state.stopping:
                return False
        if self._state.stopping:
            return False
        return self._spawn(self._track)

    def _should_retry(self, text: str) -> bool:
        if self._state.refreshed or self._state.stopping or self._refresh is None:
            return False
        lowered = text.lower()
        if "trying with url" in lowered:
            return False
        return any(mark in lowered for mark in ("403", "forbidden", "expired"))

    def _refresh_once(self) -> bool:
        self._state.refreshed = True
        if self._refresh is None or self._state.json_path is None:
            self._state.note("No pude actualizar el audio de YouTube.")
            return False
        try:
            fresh = self._refresh(self._track)
        except ResolveError as exc:
            limited = exc.user_message.startswith("YouTube está limitando")
            self._state.note(
                exc.user_message,
                counted=limited,
                blocked=limited or is_youtube_block(exc),
            )
            return False
        except Exception:
            log.info("Reextracción de YouTube falló", exc_info=True)
            self._state.note("No pude actualizar el audio de YouTube.")
            return False
        if not fresh.info:
            self._state.note("No pude actualizar el audio de YouTube.")
            return False
        self._track = fresh
        write_info_json(fresh.info, self._state.json_path)
        return True

    def _spawn(self, track: ResolvedTrack) -> bool:
        if self._state.json_path is None:
            self._state.note("No pude preparar el audio de YouTube.")
            return False
        args = ytdlp_stream_args(
            info_json=self._state.json_path,
            format_id=track.format_id,
            cookiefile=self._cookiefile,
            proxy=self._proxy,
        )
        kwargs: dict = {
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "stdin": subprocess.DEVNULL,
            "shell": False,
        }
        if os.name != "nt":
            kwargs["start_new_session"] = True
        with self._state.lock:
            if self._state.stopping:
                return False
            try:
                proc = subprocess.Popen(args, **kwargs)
            except OSError as exc:
                self._state.note(f"No pude arrancar yt-dlp ({type(exc).__name__})")
                return False
            if os.name != "nt":
                proc._sesame_group = True  # type: ignore[attr-defined]
            self._state.proc = proc
        self._stdout = proc.stdout
        self._stderr_buf = io.BytesIO()
        self._err_thread = threading.Thread(
            target=_drain_stderr,
            args=(proc.stderr, self._stderr_buf),
            name="sesame-ytdlp-err",
            daemon=True,
        )
        self._err_thread.start()
        return True

    def _read_some(self, n: int) -> bytes:
        if self._stdout is None:
            return b""
        try:
            return self._stdout.read(8192 if n is None or n < 0 else n) or b""
        except Exception:
            log.debug("lectura de yt-dlp falló", exc_info=True)
            return b""

    def _reap(self) -> str:
        proc = self._state.proc
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=_STOP_TIMEOUT)
            except subprocess.TimeoutExpired:
                _stop_process(proc)
        elif proc is not None:
            try:
                proc.wait(timeout=0.2)
            except Exception:
                pass
        if self._err_thread is not None:
            self._err_thread.join(timeout=1)
        text = self._stderr_buf.getvalue().decode("utf-8", "replace")
        self._stdout = None
        return text


class StreamSource(discord.FFmpegPCMAudio):
    """YouTube entra por un yt-dlp en stdout. El resto, por la URL directa."""

    def __init__(
        self,
        track: ResolvedTrack,
        max_seconds: int,
        proxy: str | None = None,
        *,
        cookiefile: str | None = None,
        refresh: Callable[[ResolvedTrack], ResolvedTrack] | None = None,
    ) -> None:
        self.errors = io.BytesIO()
        self._state = _PlayState()
        self._proxy = proxy or None
        self._cleaned = False
        self._direct = track.source != "YouTube"
        if self._direct:
            self._open_direct(track, max_seconds)
            return
        if not track.info:
            raise StreamError("No tengo los datos de YouTube para reproducir esa pista.")
        self._state.json_path = write_info_json(track.info)
        feed = _YtdlpFeed(
            track,
            self._state,
            cookiefile=cookiefile,
            proxy=self._proxy,
            refresh=refresh,
        )
        try:
            super().__init__(
                feed,
                pipe=True,
                before_options="-nostdin -loglevel error",
                options=f"-vn -sn -dn -threads 1 -t {int(max_seconds)}",
                stderr=self.errors,
            )
        except Exception:
            self._state.stopping = True
            _stop_process(self._state.proc)
            self._delete_json()
            raise

    def _open_direct(self, track: ResolvedTrack, max_seconds: int) -> None:
        before = (
            f"-nostdin -loglevel error -protocol_whitelist {_PROTOCOLS} "
            "-reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -rw_timeout 15000000"
        )
        before += ffmpeg_proxy_args(self._proxy)
        if track.headers:
            header_blob = "".join(f"{k}: {v}\r\n" for k, v in track.headers.items())
            before += f" -headers {shlex.quote(header_blob)}"
        super().__init__(
            track.stream_url,
            before_options=before,
            options=f"-vn -sn -dn -threads 1 -t {int(max_seconds)}",
            stderr=self.errors,
        )

    def _spawn_process(self, args, **subprocess_kwargs):
        # El proxy del entorno es para Bandcamp (FFmpeg abre la URL). YouTube lo lleva yt-dlp con --proxy.
        if self._direct and self._proxy:
            env = os.environ.copy()
            for key in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "all_proxy"):
                env[key] = self._proxy
            subprocess_kwargs["env"] = env
        return super()._spawn_process(args, **subprocess_kwargs)

    def _stderr_problem(self) -> str | None:
        text = self.errors.getvalue().decode("utf-8", errors="replace").strip()
        if not text:
            return None
        lowered = text.lower()
        if any(word in lowered for word in ("error", "invalid", "403", "404", "denied", "not allowed")):
            return _URL_IN_TEXT.sub("[url]", text)[:500]
        return None

    def failed(self) -> str | None:
        if self._state.failure:
            return self._state.failure
        return None

    @property
    def blocked(self) -> bool:
        return self._state.blocked

    @property
    def block_counted(self) -> bool:
        return self._state.block_counted

    def _delete_json(self) -> None:
        path = self._state.json_path
        self._state.json_path = None
        if not path:
            return
        try:
            os.remove(path)
        except OSError:
            pass

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._cleaned = True
        ffmpeg = _as_process(getattr(self, "_process", None))
        if not self._state.failure and ffmpeg is not None and ffmpeg.poll() is not None:
            note = self._stderr_problem()
            if note:
                self._state.note(note)
        with self._state.lock:
            self._state.stopping = True
            ytdlp = self._state.proc
        _stop_process(ytdlp)
        # FFmpeg primero: si se cierra su stdin mientras el hilo escritor de discord.py está bloqueado
        # en write() (FFmpeg ya no lee porque nadie consume su salida), close() espera el lock del
        # buffer para siempre. Con FFmpeg muerto, write() falla con EPIPE y el hilo suelta el lock.
        if ffmpeg is not None:
            _stop_process(ffmpeg)
        writer = getattr(self, "_pipe_writer_thread", None)
        if writer is not None and writer is not threading.current_thread():
            writer.join(timeout=_STOP_TIMEOUT)
        stdin = getattr(self, "_stdin", None)
        if stdin is not None and stdin is not MISSING:
            try:
                stdin.close()
            except Exception:
                pass
        self._stdin = _NullIO()
        self._delete_json()
        self._stopped = True
        try:
            self._kill_process()
        except Exception:
            log.debug("cleanup de ffmpeg falló", exc_info=True)
        self._process = self._stdout = MISSING
        self._stderr = _NullIO()


def tone_source() -> discord.AudioSource:
    return discord.FFmpegPCMAudio(
        "sine=frequency=440:duration=3", before_options="-nostdin -f lavfi", options="-vn -threads 1"
    )


def tts_text(author: str, content: str, max_chars: int) -> str:
    content = _URL_IN_TEXT.sub("enlace", content)
    content = " ".join(content.split())[:max_chars]
    return f"{author[:32]} dice: {content}" if content else ""


def build_tts_source(text: str, lang: str) -> discord.AudioSource:
    """Genera la voz (bloqueante: llamar desde un hilo)."""
    buffer = io.BytesIO()
    gTTS(text=text, lang=lang, timeout=10).write_to_fp(buffer)
    if buffer.tell() > 2_000_000:  # 200 caracteres nunca deberían pasar de ~100 KB
        raise ValueError("TTS demasiado grande")
    buffer.seek(0)
    return discord.FFmpegPCMAudio(buffer, pipe=True, before_options="-nostdin -loglevel error", options="-vn")


class TtsQueue:
    """Cola de voces pendientes compartida entre el bucle asyncio y el hilo de audio."""

    def __init__(self, max_pending: int) -> None:
        self.max_pending = max_pending
        self._items: deque[discord.AudioSource] = deque()
        self._lock = threading.Lock()

    def push(self, source: discord.AudioSource) -> bool:
        with self._lock:
            if len(self._items) >= self.max_pending:
                accepted = False
            else:
                self._items.append(source)
                accepted = True
        if not accepted:
            _safe_cleanup(source)
        return accepted

    def pop(self) -> discord.AudioSource | None:
        with self._lock:
            return self._items.popleft() if self._items else None

    def is_full(self) -> bool:
        with self._lock:
            return len(self._items) >= self.max_pending

    def __len__(self) -> int:
        with self._lock:
            return len(self._items)

    def clear(self) -> None:
        with self._lock:
            items, self._items = list(self._items), deque()
        for item in items:
            _safe_cleanup(item)


class MixerSource(discord.AudioSource):
    """Reproduce la música y, cuando hay TTS en cola, lo mezcla bajando la canción."""

    def __init__(self, music: discord.AudioSource | None, tts: TtsQueue, duck: float) -> None:
        self.music = music
        self.tts = tts
        self.duck = duck
        self._current: discord.AudioSource | None = None
        self._lock = threading.Lock()

    @property
    def speaking(self) -> bool:
        with self._lock:
            return self._current is not None

    def _tts_frame(self) -> bytes:
        for _ in range(self.tts.max_pending + 1):
            with self._lock:
                if self._current is None:
                    self._current = self.tts.pop()
                current = self._current
            if current is None:
                return b""
            data = current.read()
            if data:
                return data
            _safe_cleanup(current)
            with self._lock:
                self._current = None
        return b""

    def read(self) -> bytes:
        voice = self._tts_frame()
        music = self.music.read() if self.music is not None else b""
        if voice and music:
            return mix_duck(music, voice, self.duck)
        return voice or music

    def is_opus(self) -> bool:
        return False

    def drop_tts(self) -> None:
        with self._lock:
            current, self._current = self._current, None
        if current is not None:
            _safe_cleanup(current)

    def cleanup(self) -> None:
        self.drop_tts()
        if self.music is not None:
            _safe_cleanup(self.music)
            self.music = None


def _safe_cleanup(source: discord.AudioSource) -> None:
    try:
        source.cleanup()
    except Exception:
        log.debug("cleanup de fuente falló", exc_info=True)
