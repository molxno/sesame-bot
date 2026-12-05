"""Regresiones vistas en producción (dic-2026): el artista escrito por el usuario debe respetarse."""

from pathlib import Path

from sesame.matching import TrackMeta, query_coverage
from sesame.metadata import MetadataLookup
from sesame.playlists import parse_apple_playlist
from sesame.resolver import AudioResolver, ResolveError, ResolvedTrack

FIXTURES = Path(__file__).parent / "fixtures"


def _itunes(*items):
    return {"results": [{"trackName": t, "artistName": a, "trackTimeMillis": d * 1000} for t, a, d in items]}


class FakeFetch:
    def __init__(self, itunes=None, deezer=None):
        self.itunes = itunes or {"results": []}
        self.deezer = deezer or {"data": []}

    def __call__(self, url, **kwargs):
        import json

        if "itunes.apple.com" in url:
            return json.dumps(self.itunes).encode()
        if "api.deezer.com" in url:
            return json.dumps(self.deezer).encode()
        raise AssertionError(url)


def test_coverage_requires_artist_words():
    assert query_coverage("hace calor plan b", "Hace Calor", "J-King & Maximan") < 0.75
    assert query_coverage("hace calor plan b", "Hace Calor", "Plan B") == 1.0
    assert query_coverage("siempre sere tito rojas", "Siempre Seré", "Tito Rojas") == 1.0
    assert query_coverage("CANCIÓN", "cancion", "") == 1.0


def test_metadata_respects_artist_in_query():
    lookup = MetadataLookup(fetch=FakeFetch(itunes=_itunes(
        ("Hace Calor", "J-King & Maximan", 254),
        ("Hace Calor", "Plan B", 231),
    )))
    found = lookup.search("hace calor plan b")
    assert found is not None and found.artist == "Plan B"


def test_metadata_rejects_wrong_artist_and_falls_back_to_text():
    lookup = MetadataLookup(fetch=FakeFetch(itunes=_itunes(
        ("Amar No Se Puede Apurar", "Puerto Rican Power", 269),
    )))
    assert lookup.search("amar no se puede apurar tito rojas") is None


def test_metadata_without_artist_still_works():
    lookup = MetadataLookup(fetch=FakeFetch(itunes=_itunes(("Despacito", "Luis Fonsi & Daddy Yankee", 229))))
    found = lookup.search("despacito")
    assert found is not None and found.duration == 229


def test_resolver_retries_soundcloud_with_user_text():
    resolver = AudioResolver(900, 200)
    tried = []

    def fake_soundcloud(meta):
        tried.append(meta.search_query())
        if meta.source == "query":
            return ResolvedTrack(title="Amar No Se Puede Apurar", stream_url="https://x", source="SoundCloud", duration=270)
        raise ResolveError("sin coincidencias en SoundCloud")

    resolver._soundcloud = fake_soundcloud
    meta = TrackMeta("Amar No Se Puede Apurar", "Tito Rojas", 270, query="amar no se puede apurar tito rojas", source="itunes")
    assert resolver.resolve_meta(meta).title == "Amar No Se Puede Apurar"
    assert tried == ["Tito Rojas Amar No Se Puede Apurar", "amar no se puede apurar tito rojas"]


def test_apple_playlist_fills_artists_from_server_data():
    html = (FIXTURES / "apple_playlist_server_data.html").read_text(encoding="utf-8")
    playlist = parse_apple_playlist(html)
    assert [(t.title, t.artist) for t in playlist.tracks] == [
        ("BbY WOW", "KAROL G, Judeline & rusowsky"),
        ("Housewife", "Tate McRae"),
    ]
