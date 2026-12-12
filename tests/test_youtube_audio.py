"""YouTube como único audio: consulta oficial, ISRC, variantes, breaker, cookies y proxy."""

import base64
import json
import logging
import os
import stat
from collections import deque
from pathlib import Path

import pytest

from sesame.audio import ffmpeg_proxy_args
from sesame.config import Settings
from sesame.logging_setup import RedactSecrets
from sesame.matching import TrackMeta, official_channel_bonus, score
from sesame.metadata import MetadataLookup
from sesame.net import NetError
from sesame.playlists import load_playlist, parse_youtube_playlist
from sesame.resolver import AudioResolver, Kind, ResolveError, ResolvedTrack, ydl_options
from sesame.youtube_runtime import YoutubeBreaker, install_cookies

ISRC = "USUM71703861"
META = TrackMeta(
    "BbY WOW (Remastered 2011)",
    "KAROL G, Judeline",
    225,
    query="bby wow karol g dj mix",
    source="spotify",
    isrc=ISRC,
)


def test_query_uses_primary_artist_and_drops_user_noise():
    assert META.search_query() == "KAROL G - BbY WOW"
    assert "dj" not in META.search_query().lower()
    assert "mix" not in META.search_query().lower()
    assert "2011" not in META.search_query()


def test_feat_stays_only_when_it_disambiguates():
    kept = TrackMeta("Hace Calor (feat. Julio Voltio)", "Plan B", 207, source="spotify")
    dropped = TrackMeta("Despacito (feat. Daddy Yankee)", "Luis Fonsi, Daddy Yankee", 229, source="spotify")
    assert kept.search_query() == "Plan B - Hace Calor feat. Julio Voltio"
    assert dropped.search_query() == "Luis Fonsi - Despacito"


def test_explicit_remix_is_appended():
    meta = TrackMeta("Despacito", "Luis Fonsi", 229, query="despacito remix", source="spotify")
    assert meta.search_query() == "Luis Fonsi - Despacito remix"


def test_topic_and_official_audio_rank_higher():
    wanted = TrackMeta("Despacito", "Luis Fonsi", 229, source="spotify")
    topic = {"title": "Despacito", "uploader": "Luis Fonsi - Topic", "duration": 229}
    fan = {"title": "Despacito", "uploader": "Alguien", "duration": 229}
    official = {"title": "Despacito (Official Audio)", "uploader": "LuisFonsiVEVO", "duration": 229}
    assert official_channel_bonus(topic) > official_channel_bonus(fan)
    assert score(wanted, topic) > score(wanted, fan)
    assert score(wanted, official) > score(wanted, fan)


def test_isrc_then_artist_title_and_topic_wins(monkeypatch):
    calls = []

    def fake_extract(target, *, flat=False, playlist_end=None):
        calls.append(target)
        if target.startswith("ytsearch"):
            if ISRC in target:
                return {"entries": [
                    {"id": "covervid001", "title": "BbY WOW (cover)", "uploader": "fan", "duration": 180},
                ]}
            return {"entries": [
                {"id": "remixvid001", "title": "BbY WOW (Remix)", "uploader": "dj", "duration": 225},
                {"id": "topicvid001", "title": "BbY WOW", "uploader": "KAROL G - Topic", "duration": 226},
                {"id": "hourvid0001", "title": "BbY WOW 1 hora", "uploader": "loops", "duration": 3600},
            ]}
        return {
            "id": "topicvid001",
            "title": "BbY WOW",
            "uploader": "KAROL G - Topic",
            "channel": "KAROL G - Topic",
            "duration": 226,
            "url": "https://rr.example/audio",
        }

    resolver = AudioResolver(900, 200, official_only=True, official_min_score=70, duration_tolerance=10)
    monkeypatch.setattr(resolver, "_extract", fake_extract)
    track = resolver.resolve_meta(META)
    assert calls[0].startswith(f"ytsearch5:{ISRC}")
    assert any(call.startswith("ytsearch5:KAROL G - BbY WOW") for call in calls)
    assert "dj" not in " ".join(calls).lower()
    assert track.title == "BbY WOW"
    assert resolver.last_trace["isrc_used"] is False
    assert resolver.last_trace["channel"] == "KAROL G - Topic"
    assert calls[-1].endswith("topicvid001")


def test_isrc_hit_is_used_when_faithful(monkeypatch):
    def fake_extract(target, *, flat=False, playlist_end=None):
        if ISRC in target and flat:
            return {"entries": [
                {"id": "topicvid001", "title": "BbY WOW", "uploader": "KAROL G - Topic", "duration": 225},
            ]}
        return {"title": "BbY WOW", "uploader": "KAROL G - Topic", "duration": 225, "url": "https://rr.example/a"}

    resolver = AudioResolver(900, 200, official_only=True)
    monkeypatch.setattr(resolver, "_extract", fake_extract)
    resolver.resolve_meta(META)
    assert resolver.last_trace["isrc_used"] is True
    assert resolver.last_trace["queries"] == [ISRC]


def test_ydl_options_only_add_cookie_and_proxy_when_set():
    plain = ydl_options()
    assert "cookiefile" not in plain and "proxy" not in plain
    assert "player_client" not in str(plain)
    full = ydl_options(cookiefile="/tmp/cookies.txt", proxy="http://127.0.0.1:8080")
    assert full["cookiefile"] == "/tmp/cookies.txt"
    assert full["proxy"] == "http://127.0.0.1:8080"


def test_ffmpeg_proxy_arg_is_http_only():
    assert ffmpeg_proxy_args(None) == ""
    assert "http_proxy" in ffmpeg_proxy_args("http://127.0.0.1:8080")
    assert ffmpeg_proxy_args("socks5://127.0.0.1:1080") == ""


def test_breaker_opens_on_bot_check_not_on_a_miss():
    clock = {"t": 0.0}
    breaker = YoutubeBreaker(failures=3, cooldown=600, clock=lambda: clock["t"])
    assert breaker.failure(RuntimeError("no video results")) is False
    assert breaker.blocked_message() is None
    for _ in range(2):
        assert breaker.failure(RuntimeError("Sign in to confirm you're not a bot")) is True
        assert breaker.blocked_message() is None
    assert breaker.failure(RuntimeError("HTTP Error 403: Forbidden")) is True
    assert breaker.blocked_message() and "limitando" in breaker.blocked_message()
    clock["t"] = 599
    assert breaker.blocked_message()
    clock["t"] = 600
    assert breaker.blocked_message() is None


def test_open_breaker_does_not_call_youtube():
    resolver = AudioResolver(900, 200, official_only=True, breaker=YoutubeBreaker(failures=1, cooldown=600))
    resolver.breaker.failure(RuntimeError("HTTP Error 429: Too Many Requests"))

    def boom(*args, **kwargs):
        raise AssertionError("no debía consultar YouTube")

    resolver._extract = boom
    with pytest.raises(ResolveError, match="limitando"):
        resolver.resolve_meta(META)


def test_one_request_counts_once_and_logs_reason(monkeypatch, caplog):
    """Varios candidatos bloqueados en un mismo !play cuentan UNA vez y el log dice por qué."""
    calls = []

    def fake_extract(target, *, flat=False, playlist_end=None):
        calls.append(target)
        if target.startswith("ytsearch"):
            return {"entries": [
                {"id": f"vid{n:08d}", "title": "BbY WOW", "uploader": "KAROL G - Topic", "duration": 226}
                for n in range(4)
            ]}
        raise RuntimeError("ERROR: [youtube] x: Sign in to confirm you're not a bot. See https://example.com/faq")

    resolver = AudioResolver(900, 200, official_only=True, breaker=YoutubeBreaker(failures=3, cooldown=600))
    monkeypatch.setattr(resolver, "_extract", fake_extract)
    with caplog.at_level(logging.WARNING, logger="sesame.resolver"):
        with pytest.raises(ResolveError, match="limitando"):
            resolver.resolve_meta(META)
    assert resolver.breaker._consecutive == 1
    assert resolver.breaker.blocked_message() is None
    assert sum(1 for c in calls if not c.startswith("ytsearch")) == 1  # no sigue probando candidatos
    assert "not a bot" in caplog.text and "https://" not in caplog.text


def test_three_blocked_requests_open_the_breaker(monkeypatch):
    def blocked(target, *, flat=False, playlist_end=None):
        raise RuntimeError("HTTP Error 403: Forbidden")

    resolver = AudioResolver(900, 200, official_only=True, breaker=YoutubeBreaker(failures=3, cooldown=600))
    monkeypatch.setattr(resolver, "_extract", blocked)
    for _ in range(3):
        with pytest.raises(ResolveError, match="limitando"):
            resolver.resolve("https://www.youtube.com/watch?v=kJQP7kiw5Fk")
    assert resolver.breaker.blocked_message()


def test_expired_cookies_warning_is_logged_once(caplog):
    from sesame import resolver as resolver_module
    from sesame.resolver import _YdlLogger

    resolver_module._warned.discard("cookies")
    ydl_log = _YdlLogger({})
    message = "The provided YouTube account cookies are no longer valid. See https://example.com"
    with caplog.at_level(logging.WARNING, logger="sesame.resolver"):
        ydl_log.warning(message)
        ydl_log.warning(message)
        ydl_log.warning("otro aviso sin importancia")
    assert caplog.text.count("no longer valid") == 1
    assert "https://" not in caplog.text


def _netscape(extra: str = "") -> str:
    return (
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t1893456000\tCONSENT\tYES+1\n"
        + extra
    )


def test_cookies_valid_invalid_large_and_missing(tmp_path, caplog):
    assert install_cookies("", tmp_path) is None
    with caplog.at_level(logging.WARNING):
        assert install_cookies(base64.b64encode(b"no-es-netscape").decode(), tmp_path) is None
        assert "no-es-netscape" not in caplog.text
    huge = _netscape("x" * (100 * 1024))
    assert install_cookies(base64.b64encode(huge.encode()).decode(), tmp_path) is None
    path = install_cookies(base64.b64encode(_netscape().encode()).decode(), tmp_path)
    assert path is not None and path.read_text(encoding="utf-8").startswith("# Netscape")
    if os.name != "nt":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_cookie_rows_are_redacted():
    secret = "YES+1-secreto"
    record = logging.LogRecord(
        "x", logging.INFO, __file__, 1,
        f"# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1893456000\tCONSENT\t{secret}",
        (), None,
    )
    RedactSecrets(secret).filter(record)
    assert secret not in record.getMessage()
    assert "CONSENT" not in record.getMessage()


def test_apple_playlist_track_is_enriched_before_youtube():
    class Lookup:
        def search(self, text):
            return TrackMeta("BbY WOW", "KAROL G", 225, query=text, source="spotify", isrc=ISRC)

    resolver = AudioResolver(900, 200, official_only=True, metadata=Lookup())
    seen: list[str] = []

    def fake_search(meta, query):
        seen.append(query)
        if query == ISRC:
            return None
        return ResolvedTrack(title="BbY WOW", stream_url="https://rr.example/a", source="YouTube", duration=225)

    resolver._search_youtube = fake_search
    meta = TrackMeta("BbY WOW", "KAROL G, Judeline & rusowsky", 225, source="playlist")
    resolver.resolve_meta(meta)
    assert seen == [ISRC, "KAROL G - BbY WOW"]


def test_spotify_playlist_api_then_embed():
    html = (Path(__file__).parent / "fixtures" / "spotify_embed_playlist.html").read_bytes()

    class Api:
        spotify_enabled = True

        def playlist_items(self, playlist_id, *, max_tracks):
            return (
                "Mia",
                [TrackMeta("Siempre Seré", "Tito Rojas", 322, source="spotify", isrc=ISRC)],
                99,
            )

    playlist = load_playlist(
        Kind.SPOTIFY_PLAYLIST,
        "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        metadata=Api(),
        fetch=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no debía usar el embed")),
    )
    assert playlist.name == "Mia" and playlist.total == 99 and playlist.tracks[0].isrc == ISRC

    def fetch(url, **kwargs):
        assert "embed/playlist/" in url
        return html

    class Denied:
        spotify_enabled = True

        def playlist_items(self, playlist_id, *, max_tracks):
            return None

    fallback = load_playlist(
        Kind.SPOTIFY_PLAYLIST,
        "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M",
        metadata=Denied(),
        fetch=fetch,
    )
    assert len(fallback.tracks) == 2


def test_youtube_playlist_limit_and_no_resolve_of_each_video():
    info = {
        "title": "Salsa",
        "playlist_count": 40,
        "entries": [
            {"id": f"video{i:07d}"[:11], "title": f"Tema {i}", "uploader": "Artista - Topic", "duration": 180}
            for i in range(30)
        ],
    }
    # ids must be 11 chars
    info["entries"] = [
        {"id": f"abcdefghij{i % 10}", "title": f"Tema {i}", "channel": "Artista - Topic", "duration": 180}
        for i in range(30)
    ]
    playlist = parse_youtube_playlist(info, limit=5)
    assert len(playlist.tracks) == 5
    assert playlist.total == 40
    assert playlist.tracks[0].audio_url.startswith("https://www.youtube.com/watch?v=")
    assert playlist.tracks[0].artist == "Artista"
    assert "stream" not in playlist.tracks[0].audio_url


def test_spotify_track_keeps_isrc():
    class Http:
        def __init__(self):
            self.rules = deque()
            self.calls = []

        def add(self, needle, result):
            self.rules.append((needle, result))

        def __call__(self, url, **kwargs):
            self.calls.append(url)
            for i, (needle, result) in enumerate(self.rules):
                if needle in url:
                    del self.rules[i]
                    if isinstance(result, NetError):
                        raise result
                    return json.dumps(result).encode()
            raise NetError(404, reason=url)

    http = Http()
    http.add("accounts.spotify.com", {"access_token": "tok", "expires_in": 3600})
    http.add("api.spotify.com/v1/tracks/", {
        "name": "BbY WOW",
        "artists": [{"name": "KAROL G"}, {"name": "Judeline"}],
        "duration_ms": 225000,
        "external_ids": {"isrc": ISRC},
    })
    lookup = MetadataLookup(client_id="id", client_secret="secret", fetch=http, sleep=lambda s: None)
    meta = lookup.by_spotify_id("5RZprMdOg19eOPzP1Sr460")
    assert meta is not None and meta.isrc == ISRC and meta.artist.startswith("KAROL G")


def test_config_youtube_bounds(monkeypatch):
    monkeypatch.setenv("YOUTUBE_SEARCH_RESULTS", "99")
    monkeypatch.setenv("YT_BREAKER_FAILURES", "0")
    monkeypatch.setenv("YT_BREAKER_COOLDOWN", "10")
    monkeypatch.setenv("YT_PROXY", "ftp://nope")
    monkeypatch.setenv("YT_COOKIES", "c2VjcmV0bw==")
    settings = Settings.from_env()
    assert settings.youtube_search_results == 10
    assert settings.yt_breaker_failures == 1
    assert settings.yt_breaker_cooldown == 30
    assert settings.yt_proxy == ""
    assert settings.yt_cookies == "c2VjcmV0bw=="
    assert "c2VjcmV0bw" not in repr(settings)
