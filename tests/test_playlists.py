from pathlib import Path

import pytest

from sesame.matching import TrackMeta
from sesame.net import NetError
from sesame.playlists import PlaylistError, load_playlist, parse_apple_playlist, parse_spotify_embed, take_tracks
from sesame.resolver import Kind, ResolveError, classify

FIXTURES = Path(__file__).parent / "fixtures"


def test_classify_spotify_playlists():
    kind, url = classify("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=xyz")
    assert kind is Kind.SPOTIFY_PLAYLIST
    assert url == "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
    kind, url = classify("https://open.spotify.com/intl-es/playlist/37i9dQZF1DXcBWIGoYBM5M")
    assert kind is Kind.SPOTIFY_PLAYLIST
    assert url.endswith("/playlist/37i9dQZF1DXcBWIGoYBM5M")


def test_classify_apple_playlists():
    kind, url = classify("https://music.apple.com/us/playlist/salsa-classics/pl.f4d106fed2bd4118b1aa1f2e9d0c23c8")
    assert kind is Kind.APPLE_PLAYLIST
    assert url == "https://music.apple.com/us/playlist/salsa-classics/pl.f4d106fed2bd4118b1aa1f2e9d0c23c8"
    kind, url = classify("https://music.apple.com/es/playlist/éxitos/pl.u-abc123")
    assert kind is Kind.APPLE_PLAYLIST


@pytest.mark.parametrize(
    "query",
    [
        "https://open.spotify.com/album/5ht7ItJgpBH7W6pZ5Qyckl",
        "https://music.apple.com/us/album/sensual/123",
        "https://music.apple.com/us/song/siempre-sere/123",
        "https://music.apple.com.evil.example/us/playlist/x/pl.abc",
        "https://evil.example/playlist/37i9dQZF1DXcBWIGoYBM5M",
        "http://169.254.169.254/playlist/x",
        "https://open.spotify.com/show/abc",
    ],
)
def test_classify_rejects_non_playlist_and_foreign_hosts(query):
    with pytest.raises(ResolveError):
        classify(query)


def test_parse_spotify_embed_fixture():
    html = (FIXTURES / "spotify_embed_playlist.html").read_text(encoding="utf-8")
    playlist = parse_spotify_embed(html)
    assert playlist.name == "Salsa de siempre"
    assert [(t.title, t.artist, t.duration) for t in playlist.tracks] == [
        ("Siempre Seré", "Tito Rojas", 322),
        ("Lo Siento", "Roberto Lugo", 210),
    ]


def test_parse_apple_fixture():
    html = (FIXTURES / "apple_playlist.html").read_text(encoding="utf-8")
    playlist = parse_apple_playlist(html)
    assert playlist.name == "Éxitos"
    assert playlist.tracks[0].title == "Siempre Seré"
    assert playlist.tracks[0].artist == "Tito Rojas"
    assert playlist.tracks[0].duration == 322
    assert playlist.tracks[1].duration == 210


def test_broken_html_is_user_error():
    html = (FIXTURES / "playlist_broken.html").read_text(encoding="utf-8")
    with pytest.raises(PlaylistError, match="Spotify"):
        parse_spotify_embed(html)
    with pytest.raises(PlaylistError, match="Apple"):
        parse_apple_playlist(html)


def test_take_tracks_caps_at_20_and_queue_free():
    tracks = [TrackMeta(title=f"c{i}", artist="a") for i in range(50)]
    assert len(take_tracks(tracks, max_tracks=20, queue_free=100)) == 20
    assert len(take_tracks(tracks, max_tracks=20, queue_free=5)) == 5
    assert take_tracks(tracks, max_tracks=20, queue_free=0) == []


def test_load_playlist_uses_spotify_embed_url():
    html = (FIXTURES / "spotify_embed_playlist.html").read_bytes()
    calls: list[str] = []

    def fake_fetch(url: str, **kwargs) -> bytes:
        calls.append(url)
        return html

    playlist = load_playlist(Kind.SPOTIFY_PLAYLIST, "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M", fetch=fake_fetch)
    assert calls == ["https://open.spotify.com/embed/playlist/37i9dQZF1DXcBWIGoYBM5M"]
    assert len(playlist.tracks) == 2


def test_youtube_playlist_keeps_the_limit_message():
    def blocked(url: str, **kwargs):
        raise ResolveError("YouTube está limitando al bot, intenta en unos minutos.")

    with pytest.raises(PlaylistError, match="limitando"):
        load_playlist(
            Kind.YOUTUBE_PLAYLIST,
            "https://www.youtube.com/playlist?list=PLabcdefghijklmnop",
            extract=blocked,
        )


def test_load_playlist_network_error_is_clear():
    def boom(url: str, **kwargs) -> bytes:
        raise NetError(0, reason="timeout")

    with pytest.raises(PlaylistError, match="playlist"):
        load_playlist(Kind.APPLE_PLAYLIST, "https://music.apple.com/us/playlist/x/pl.abc", fetch=boom)
