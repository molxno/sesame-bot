"""Modo oficial: solo versiones fieles a la original (casos reales de dic-2026)."""

from sesame.matching import TrackMeta, is_faithful, variant_markers
from sesame.resolver import AudioResolver, ResolveError, ResolvedTrack

BBY_WOW = TrackMeta("BbY WOW", "KAROL G, Judeline & rusowsky", 225, query="bby wow karol g", source="spotify")
NEO_RONEO = TrackMeta("NEO RONEO", "rusowsky", 160, query="neo roneo rusowsky", source="spotify")


def faithful(meta, title, uploader, duration, points=90.0):
    return is_faithful(meta, {"title": title, "uploader": uploader, "duration": duration}, points,
                       min_score=70.0, duration_tolerance=10)


def test_markers_inside_parentheses_count():
    assert "mix" in variant_markers("BbY WOW - Karol G, Beny Jr (mix zafra)")
    assert "intro" in variant_markers("TITO ROJAS - SIEMPRE SERE (INTRO DJ XTR3MO 2013)")


def test_rejects_mix_and_short_cover():
    assert not faithful(BBY_WOW, "BbY WOW - Karol G, Beny Jr, Rusowsky, Judeline (mix zafra)", "x", 215)
    assert not faithful(NEO_RONEO, "neo roneo", "fan", 94)          # 1:34 frente a 2:40
    assert not faithful(BBY_WOW, "BbY WOW", "KAROL G", 225, points=50.0)


def test_accepts_original_within_tolerance():
    assert faithful(BBY_WOW, "BbY WOW", "KAROL G", 231)
    assert faithful(NEO_RONEO, "NEO RONEO", "rusowsky", 155)


def test_user_can_ask_for_a_remix():
    remix = TrackMeta("BbY WOW", "KAROL G", None, query="bby wow remix", source="query")
    assert faithful(remix, "BbY WOW (Remix)", "dj", 200)


def test_not_found_message_in_official_mode():
    resolver = AudioResolver(900, 200, official_only=True)

    def nothing(meta):
        raise ResolveError("sin coincidencias en SoundCloud")

    resolver._soundcloud = nothing
    resolver._try = lambda attempt: (_ for _ in ()).throw(ResolveError("youtube bloqueado"))
    try:
        resolver.resolve_meta(NEO_RONEO)
    except ResolveError as exc:
        assert "versión oficial" in exc.user_message and "NEO RONEO" in exc.user_message
    else:
        raise AssertionError("debía fallar")


def test_youtube_result_must_be_faithful():
    resolver = AudioResolver(900, 200, official_only=True)
    cover = ResolvedTrack(title="neo roneo (cover)", stream_url="https://x", source="YouTube", duration=94)
    try:
        resolver._checked(cover, NEO_RONEO)
    except ResolveError:
        pass
    else:
        raise AssertionError("un cover no debe pasar en modo oficial")
    original = ResolvedTrack(title="NEO RONEO", stream_url="https://x", source="YouTube", duration=161)
    assert resolver._checked(original, NEO_RONEO) is original
