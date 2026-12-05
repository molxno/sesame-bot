import json
import logging
from collections import deque
from io import BytesIO
from urllib.error import HTTPError

from sesame.metadata import MetadataLookup, TtlCache
from sesame.net import NetError, fetch


class Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


class ScriptedFetch:
    def __init__(self) -> None:
        self.rules: deque[tuple[str, object]] = deque()
        self.calls: list[str] = []
        self.sleeps: list[float] = []

    def add(self, needle: str, result: object) -> None:
        self.rules.append((needle, result))

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    def __call__(self, url: str, **kwargs) -> bytes:
        self.calls.append(url)
        for i, (needle, result) in enumerate(self.rules):
            if needle in url:
                del self.rules[i]
                if isinstance(result, NetError):
                    raise result
                if isinstance(result, dict):
                    return json.dumps(result).encode()
                if isinstance(result, bytes):
                    return result
                return str(result).encode()
        raise NetError(404, reason=url)


def _spotify_search(name: str, artist: str, duration_ms: int) -> dict:
    return {
        "tracks": {
            "items": [
                {
                    "name": name,
                    "artists": [{"name": artist}],
                    "duration_ms": duration_ms,
                }
            ]
        }
    }


def _itunes(name: str, artist: str, duration_ms: int) -> dict:
    return {"results": [{"trackName": name, "artistName": artist, "trackTimeMillis": duration_ms}]}


def _deezer(name: str, artist: str, duration: int) -> dict:
    return {"data": [{"title": name, "artist": {"name": artist}, "duration": duration}]}


def test_spotify_200_does_not_call_fallback():
    http = ScriptedFetch()
    http.add("accounts.spotify.com", {"access_token": "tok", "expires_in": 3600})
    http.add("api.spotify.com/v1/search", _spotify_search("Siempre Seré", "Tito Rojas", 322000))
    lookup = MetadataLookup(client_id="id", client_secret="secret", fetch=http, sleep=http.sleep)
    meta = lookup.search("siempre sere tito rojas")
    assert meta is not None and meta.source == "spotify"
    assert meta.title == "Siempre Seré" and meta.artist == "Tito Rojas" and meta.duration == 322
    assert not any("itunes" in u or "deezer" in u for u in http.calls)


def test_spotify_401_falls_back_to_itunes_and_warns_once(caplog):
    http = ScriptedFetch()
    http.add("accounts.spotify.com", {"access_token": "tok", "expires_in": 3600})
    http.add("api.spotify.com/v1/search", NetError(401))
    http.add("itunes.apple.com", _itunes("Siempre Seré", "Tito Rojas", 322000))
    http.add("itunes.apple.com", _itunes("Lo Siento", "Roberto Lugo", 210000))
    lookup = MetadataLookup(client_id="id", client_secret="secret", fetch=http, sleep=http.sleep)
    with caplog.at_level(logging.WARNING):
        first = lookup.search("siempre sere")
        second = lookup.search("lo siento")
    assert first is not None and first.source == "itunes"
    assert second is not None and second.source == "itunes"
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING and "Spotify" in r.getMessage()]
    assert len(warnings) == 1
    assert not any("deezer" in u for u in http.calls)
    assert sum("api.spotify.com/v1/search" in u for u in http.calls) == 1


def test_spotify_429_falls_back_and_warns_once(caplog):
    http = ScriptedFetch()
    http.add("accounts.spotify.com", {"access_token": "tok", "expires_in": 3600})
    http.add("api.spotify.com/v1/search", NetError(429, retry_after=2.0))
    http.add("itunes.apple.com", _itunes("Lo Siento", "Roberto Lugo", 210000))
    lookup = MetadataLookup(client_id="id", client_secret="secret", fetch=http, sleep=http.sleep)
    with caplog.at_level(logging.WARNING):
        meta = lookup.search("lo siento")
    assert meta is not None and meta.source == "itunes"
    assert any("429" in r.getMessage() for r in caplog.records)


def test_fallback_itunes_then_deezer():
    http = ScriptedFetch()
    http.add("itunes.apple.com", NetError(500))
    http.add("api.deezer.com", _deezer("Lo Siento", "Roberto Lugo", 210))
    lookup = MetadataLookup(fetch=http, sleep=http.sleep)
    meta = lookup.search("lo siento roberto lugo")
    assert meta is not None and meta.source == "deezer"
    assert http.calls[0].startswith("https://itunes.apple.com")
    assert "api.deezer.com" in http.calls[1]


def test_cache_avoids_second_http_call():
    http = ScriptedFetch()
    http.add("itunes.apple.com", _itunes("Siempre Seré", "Tito Rojas", 322000))
    lookup = MetadataLookup(fetch=http, sleep=http.sleep)
    a = lookup.search("siempre sere tito rojas")
    b = lookup.search("siempre sere tito rojas")
    assert a is b
    assert len(http.calls) == 1


def test_ttl_cache_expires_and_evicts():
    clock = Clock()
    cache = TtlCache(maxsize=2, ttl=10, clock=clock)
    cache.set("a", 1)
    cache.set("b", 2)
    cache.set("c", 3)
    assert cache.get("a") is None and cache.get("b") == 2 and cache.get("c") == 3
    clock.t = 11
    assert cache.get("b") is None


def test_spotify_track_id_endpoint():
    http = ScriptedFetch()
    http.add("accounts.spotify.com", {"access_token": "tok", "expires_in": 3600})
    http.add(
        "api.spotify.com/v1/tracks/",
        {"name": "Siempre Seré", "artists": [{"name": "Tito Rojas"}], "duration_ms": 322000},
    )
    lookup = MetadataLookup(client_id="id", client_secret="secret", fetch=http, sleep=http.sleep)
    meta = lookup.by_spotify_id("4cOdK2wGLETKBW3PvgPWqT")
    assert meta is not None and meta.source == "spotify" and meta.duration == 322
    assert lookup.by_spotify_id("4cOdK2wGLETKBW3PvgPWqT") is meta
    assert sum("/tracks/" in u for u in http.calls) == 1


def test_fetch_429_retries_once_with_retry_after(monkeypatch):
    sleeps: list[float] = []
    state = {"n": 0}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n: int = -1) -> bytes:
            return b'{"ok":true}'

    def fake_open(req, timeout=None):
        state["n"] += 1
        if state["n"] == 1:
            raise HTTPError(req.full_url, 429, "rate", {"Retry-After": "2"}, BytesIO())
        return _Resp()

    import sesame.net as net

    monkeypatch.setattr(net._opener, "open", fake_open)
    body = fetch("https://api.deezer.com/search?q=x", sleep=sleeps.append)
    assert b"ok" in body and sleeps == [2.0] and state["n"] == 2


def test_fetch_429_caps_retry_after(monkeypatch):
    sleeps: list[float] = []
    state = {"n": 0}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, n: int = -1) -> bytes:
            return b"{}"

    def fake_open(req, timeout=None):
        state["n"] += 1
        if state["n"] == 1:
            raise HTTPError(req.full_url, 429, "rate", {"Retry-After": "99"}, BytesIO())
        return _Resp()

    import sesame.net as net

    monkeypatch.setattr(net._opener, "open", fake_open)
    fetch("https://itunes.apple.com/search?term=x", sleep=sleeps.append)
    assert sleeps == [5.0]
