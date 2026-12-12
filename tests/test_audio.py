import asyncio
import contextlib
import os
import stat
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import discord

from sesame.audio import MixerSource, StreamSource, TtsQueue, mix_duck, tts_text, urls_expired, ytdlp_stream_args
from sesame.config import Settings
from sesame.logging_setup import RedactSecrets
from sesame.player import GuildPlayer, QueueItem
from sesame.resolver import ResolvedTrack, validate_info
from sesame.youtube_runtime import YT_LIMIT_MESSAGE


class FakeSource(discord.AudioSource):
    def __init__(self, frames):
        self.frames = list(frames)
        self.cleaned = False

    def read(self):
        return self.frames.pop(0) if self.frames else b""

    def cleanup(self):
        self.cleaned = True


def test_mix_duck_pads_to_longest():
    assert len(mix_duck(b"\x10\x00" * 4, b"\x01\x00" * 2, 0.5)) == 8


def test_tts_queue_is_bounded():
    q = TtsQueue(2)
    a, b, c = FakeSource([]), FakeSource([]), FakeSource([])
    assert q.push(a) and q.push(b)
    assert not q.push(c) and c.cleaned
    assert q.is_full()
    q.clear()
    assert len(q) == 0 and a.cleaned and b.cleaned


def test_mixer_plays_tts_over_music():
    q = TtsQueue(3)
    q.push(FakeSource([b"\x01\x00" * 4]))
    mixer = MixerSource(FakeSource([b"\x10\x00" * 4, b"\x10\x00" * 4]), q, 0.5)
    assert mixer.read() != b"\x10\x00" * 4   # mezclado
    assert mixer.read() == b"\x10\x00" * 4   # TTS terminó, solo música
    assert mixer.read() == b""


def test_tts_text_hides_links_and_limits():
    text = tts_text("Ana", "mira https://evil.example/x  esto", 200)
    assert "https" not in text and text.startswith("Ana dice:")
    assert tts_text("Ana", "   ", 200) == ""


def test_redacts_token_shape():
    import logging

    # Token falso armado en tiempo de ejecución (no es un secreto real).
    token = ".".join(["A" * 26, "B" * 6, "C" * 38])
    record = logging.LogRecord("x", logging.INFO, __file__, 1, f"token={token}", (), None)
    RedactSecrets().filter(record)
    assert token not in record.getMessage()


class _Pipe:
    """Imita una tubería. block_on_eof evita que el lector de stderr de discord.py gire."""

    def __init__(self, data: bytes = b"", *, closed: bool = False, block_on_eof: bool = False) -> None:
        self._data = data
        self._i = 0
        self._closed = closed
        self._block_on_eof = block_on_eof
        self._cond = threading.Condition()

    def read(self, n: int = -1) -> bytes:
        with self._cond:
            if self._i < len(self._data):
                if n is None or n < 0:
                    n = len(self._data) - self._i
                chunk = self._data[self._i:self._i + n]
                self._i += len(chunk)
                return chunk
            if self._closed:
                # None es el único EOF que el lector de stderr de discord.py respeta.
                return None if self._block_on_eof else b""
            self._cond.wait(timeout=2)
            if self._i < len(self._data):
                chunk = self._data[self._i:]
                self._i = len(self._data)
                return chunk
            if self._closed and self._block_on_eof:
                return None
            return b""

    def write(self, data: bytes) -> int:
        return len(data)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def fileno(self) -> int:
        raise OSError("sin fd")


class _Proc:
    def __init__(self, args, *, stdout=b"", stderr=b"", code=0, sticky=False) -> None:
        self.args = list(args)
        self.kwargs: dict = {}
        # yt-dlp que ya terminó cierra stdout. El que sigue vivo (sticky) lo deja abierto.
        # El stderr de FFmpeg se queda abierto: si devolviera b"" al instante, discord.py giraría.
        is_ytdlp = "yt_dlp" in args
        self.stdout = _Pipe(stdout, closed=not sticky)
        self.stderr = _Pipe(stderr, closed=is_ytdlp, block_on_eof=not is_ytdlp)
        self.stdin = _Pipe(closed=True)
        self.pid = 42000 + id(self) % 1000
        self.returncode = None
        self.terminated = False
        self.killed = False
        self._sticky = sticky
        self._code = code

    def poll(self):
        return self.returncode

    def wait(self, timeout=None):
        if self.returncode is None:
            if self._sticky:
                raise subprocess.TimeoutExpired(self.args, timeout or 1)
            self.returncode = self._code
        return self.returncode

    def terminate(self) -> None:
        self.terminated = True
        if not self._sticky:
            self.returncode = -15
            self.stdout.close()
            self.stderr.close()

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9
        self.stdout.close()
        self.stderr.close()

    def communicate(self, input=None, timeout=None):
        self.kill()
        return b"", b""


def _yt(**overrides) -> ResolvedTrack:
    info = {
        "id": "abcdefghijk",
        "title": "Tema",
        "url": "https://rr.example/a?expire=9999999999",
        "format_id": "251",
        "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
        "ext": "webm",
        "http_headers": {"User-Agent": "sesame"},
    }
    info.update(overrides)
    return ResolvedTrack(
        title="Tema",
        stream_url=str(info["url"]),
        source="YouTube",
        duration=30,
        format_id=str(info.get("format_id") or "251"),
        webpage_url=str(info.get("webpage_url") or ""),
        info=info,
    )


def _install_popen(monkeypatch, scripts):
    created: list[_Proc] = []
    cursor = {"n": 0}

    def popen(args, **kwargs):
        args = list(args)
        if "yt_dlp" in args:
            spec = scripts[min(cursor["n"], len(scripts) - 1)]
            cursor["n"] += 1
            proc = _Proc(
                args,
                stdout=spec.get("stdout", b""),
                stderr=spec.get("stderr", b""),
                code=spec.get("code", 1),
                sticky=spec.get("sticky", False),
            )
        else:
            proc = _Proc(args)
        proc.kwargs = kwargs
        created.append(proc)
        return proc

    monkeypatch.setattr(subprocess, "Popen", popen)
    return created


def _ytdlp(created: list[_Proc]) -> list[_Proc]:
    return [proc for proc in created if "yt_dlp" in proc.args]


def _wait_ytdlp(created: list[_Proc]) -> list[_Proc]:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        procs = _ytdlp(created)
        if procs:
            return procs
        time.sleep(0.01)
    raise AssertionError("yt-dlp no arrancó")


def _settle(source: StreamSource) -> None:
    thread = getattr(source, "_pipe_writer_thread", None)
    if thread is not None:
        thread.join(timeout=2)
        assert not thread.is_alive()


def test_ytdlp_args_are_a_list_without_shell_or_cookie_body(tmp_path):
    plain = ytdlp_stream_args(info_json="info.json", format_id="251", cookiefile=str(tmp_path / "missing.txt"), proxy=None)
    assert plain == [
        sys.executable, "-m", "yt_dlp",
        "--no-progress", "-q", "--no-warnings", "--no-cache-dir",
        "-f", "251", "-o", "-", "--load-info-json", "info.json",
    ]
    assert "--cookies" not in plain and "--proxy" not in plain and "--exec" not in plain
    secret = "COOKIE_SECRET_VALUE"
    cookie = tmp_path / "cookies.txt"
    cookie.write_text(secret + "\n", encoding="utf-8")
    full = ytdlp_stream_args(
        info_json="info.json", format_id="251", cookiefile=str(cookie), proxy="http://127.0.0.1:9"
    )
    assert full[-4:] == ["--cookies", str(cookie), "--proxy", "http://127.0.0.1:9"]
    assert secret not in full
    dashed = ytdlp_stream_args(info_json="info.json", format_id="-evil", cookiefile=None, proxy=None)
    assert dashed[dashed.index("-f") + 1] == "bestaudio/best"


def test_urls_expired_reads_the_expire_parameter():
    assert urls_expired({"url": "https://rr.example/a?expire=1"}, now=100)
    assert not urls_expired({"url": "https://rr.example/a?expire=9999999999"}, now=100)
    assert not urls_expired({"url": "https://cdn.example/file.mp3"}, now=100)


def test_youtube_command_is_spawned_without_shell(tmp_path, monkeypatch):
    secret = "COOKIE_SECRET_VALUE"
    cookie = tmp_path / "cookies.txt"
    cookie.write_text(secret + "\n", encoding="utf-8")
    created = _install_popen(monkeypatch, [{"stdout": b"", "stderr": b"ERROR: no audio\n", "code": 1}])
    track = _yt(http_headers={"Cookie": secret, "User-Agent": "sesame"})
    source = StreamSource(track, 90, "http://127.0.0.1:9", cookiefile=str(cookie))
    try:
        _settle(source)
        procs = _ytdlp(created)
        assert len(procs) == 1
        proc = procs[0]
        path = proc.args[proc.args.index("--load-info-json") + 1]
        assert proc.args == ytdlp_stream_args(
            info_json=path, format_id="251", cookiefile=str(cookie), proxy="http://127.0.0.1:9"
        )
        assert proc.kwargs.get("shell", False) is False
        assert "env" not in proc.kwargs
        assert secret not in proc.args
        body = Path(path).read_text(encoding="utf-8")
        assert secret not in body
        if os.name != "nt":
            assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        ffmpeg = next(item for item in created if item is not proc)
        assert track.stream_url not in ffmpeg.args
        assert "-t" in ffmpeg.args and "90" in ffmpeg.args
        assert "pipe:1" in ffmpeg.args
    finally:
        source.cleanup()


def test_stream_cleanup_kills_ytdlp_and_deletes_json(monkeypatch):
    created = _install_popen(monkeypatch, [{"sticky": True, "stderr": b"", "code": 1}])
    source = StreamSource(_yt(), 30)
    proc = _wait_ytdlp(created)[0]
    path = proc.args[proc.args.index("--load-info-json") + 1]
    assert os.path.isfile(path)
    source.cleanup()
    proc = _ytdlp(created)[0]
    assert proc.terminated and proc.killed
    assert not os.path.exists(path)
    source.cleanup()
    thread = source._pipe_writer_thread
    if thread is not None:
        thread.join(timeout=2)
        assert not thread.is_alive()


def test_expired_url_reextracts_once(monkeypatch):
    created = _install_popen(monkeypatch, [{"stdout": b"AUDIO", "stderr": b"", "code": 0}])
    calls = []

    def refresh(track):
        calls.append(track.webpage_url)
        info = dict(track.info or {})
        info["url"] = "https://rr.example/fresh?expire=9999999999"
        return replace(track, info=info, stream_url=info["url"])

    source = StreamSource(_yt(url="https://rr.example/old?expire=1"), 30, refresh=refresh)
    try:
        _settle(source)
        assert calls == ["https://www.youtube.com/watch?v=abcdefghijk"]
        procs = _ytdlp(created)
        assert len(procs) == 1
        path = procs[0].args[procs[0].args.index("--load-info-json") + 1]
        assert "fresh" in Path(path).read_text(encoding="utf-8")
        assert source.failed() is None
    finally:
        source.cleanup()


def test_403_before_audio_refreshes_once_then_reports(monkeypatch):
    created = _install_popen(monkeypatch, [
        {"stdout": b"", "stderr": b"ERROR: HTTP Error 403: Forbidden https://rr.example/secret\n", "code": 1},
        {"stdout": b"", "stderr": b"ERROR: HTTP Error 403: Forbidden\n", "code": 1},
    ])
    calls = []

    def refresh(track):
        calls.append(1)
        info = dict(track.info or {})
        info["url"] = "https://rr.example/fresh?expire=9999999999"
        return replace(track, info=info, stream_url=info["url"])

    source = StreamSource(_yt(), 30, refresh=refresh)
    try:
        _settle(source)
        assert calls == [1]
        assert len(_ytdlp(created)) == 2
        problem = source.failed()
        assert problem and "403" in problem
        assert "https://" not in problem
        assert source.blocked and not source.block_counted
    finally:
        source.cleanup()


def test_ytdlp_internal_retry_is_not_extracted_again(monkeypatch):
    created = _install_popen(monkeypatch, [{
        "stdout": b"",
        "stderr": b"ERROR: HTTP Error 403: Forbidden\ntrying with URL https://www.youtube.com/watch?v=abcdefghijk\n",
        "code": 1,
    }])

    def refresh(track):
        raise AssertionError("yt-dlp ya reextrajo")

    source = StreamSource(_yt(), 30, refresh=refresh)
    try:
        _settle(source)
        assert len(_ytdlp(created)) == 1
        assert source.blocked
    finally:
        source.cleanup()


def test_bandcamp_stays_on_the_direct_url(monkeypatch):
    created = _install_popen(monkeypatch, [])
    track = ResolvedTrack(
        title="Directo",
        stream_url="https://t4.bcbits.com/stream/a.mp3",
        source="Bandcamp",
        duration=120,
    )
    source = StreamSource(track, 30, "http://127.0.0.1:9")
    try:
        assert _ytdlp(created) == []
        assert any("https://t4.bcbits.com/stream/a.mp3" in proc.args for proc in created)
        assert any("http_proxy" in " ".join(proc.args) or "http://127.0.0.1:9" in proc.kwargs.get("env", {}).values() for proc in created)
    finally:
        source.cleanup()


def test_validate_youtube_keeps_format_and_drops_cookie():
    secret = "COOKIE_SECRET_VALUE"
    track = validate_info(
        {
            "title": "Tema",
            "duration": 40,
            "url": "https://rr.example/a",
            "format_id": "251",
            "webpage_url": "https://www.youtube.com/watch?v=abcdefghijk",
            "http_headers": {"User-Agent": "sesame", "Cookie": secret},
        },
        "YouTube",
        900,
    )
    assert track.format_id == "251"
    assert track.webpage_url.endswith("abcdefghijk")
    assert track.info is not None
    assert secret not in str(track.info.get("http_headers"))


class _Voice:
    def play(self, source, *, after=None):
        if after:
            after(None)


class _Silent(discord.AudioSource):
    def read(self):
        return b""

    def is_opus(self):
        return False


def _player(on_block):
    guild = SimpleNamespace(id=3, voice_client=None, get_channel=lambda _i: None)
    player = GuildPlayer(guild, Settings(token="x"), on_idle=lambda _g: None, on_block=on_block)
    return player


async def _stop_player(player: GuildPlayer) -> None:
    player._task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await player._task


def test_ytdlp_error_announces_and_plays_the_next_song(monkeypatch):
    _install_popen(monkeypatch, [{"stdout": b"", "stderr": b"ERROR: Private video\n", "code": 1}])
    notes: list[str] = []
    blocks: list[str] = []
    opened: list[str] = []
    held: list[StreamSource] = []

    async def announce(text: str) -> None:
        notes.append(text)

    def open_bad():
        source = StreamSource(_yt(), 30)
        _settle(source)
        held.append(source)
        return source

    async def main():
        player = _player(blocks.append)
        player._announce = announce
        await _stop_player(player)
        player.queue.append(QueueItem("Tema roto", "music", open_bad))
        player.queue.append(QueueItem("Siguiente", "music", lambda: opened.append("next") or _Silent()))
        await player._play_next(_Voice())
        await player._play_next(_Voice())
        player.close()

    try:
        asyncio.run(main())
    finally:
        for source in held:
            source.cleanup()
    assert opened == ["next"]
    assert blocks == []
    assert notes and "Tema roto" in notes[0] and "Sigo con la siguiente" in notes[0]


def test_ytdlp_403_counts_and_plays_the_next_song(monkeypatch):
    _install_popen(monkeypatch, [{
        "stdout": b"",
        "stderr": b"ERROR: HTTP Error 403: Forbidden https://rr.example/secret\n",
        "code": 1,
    }])
    notes: list[str] = []
    blocks: list[str] = []
    opened: list[str] = []
    held: list[StreamSource] = []

    async def announce(text: str) -> None:
        notes.append(text)

    def open_bad():
        source = StreamSource(_yt(), 30)
        _settle(source)
        held.append(source)
        return source

    async def main():
        player = _player(blocks.append)
        player._announce = announce
        await _stop_player(player)
        player.queue.append(QueueItem("Tema", "music", open_bad))
        player.queue.append(QueueItem("Siguiente", "music", lambda: opened.append("next") or _Silent()))
        await player._play_next(_Voice())
        await player._play_next(_Voice())
        player.close()

    try:
        asyncio.run(main())
    finally:
        for source in held:
            source.cleanup()
    assert opened == ["next"]
    assert notes == [YT_LIMIT_MESSAGE]
    assert blocks and "403" in blocks[0] and "https://" not in blocks[0]


def test_redacts_spotify_client_secret():
    import logging

    secret = "spotify-test-secret-value"
    record = logging.LogRecord("x", logging.INFO, __file__, 1, f"auth={secret}", (), None)
    RedactSecrets(secret).filter(record)
    assert secret not in record.getMessage()
    assert "[REDACTED]" in record.getMessage()
