from sesame.matching import TrackMeta, normalize, score


def test_normalize_unifies_accents_and_case():
    assert normalize("canción") == normalize("Cancion") == normalize("CANCIÓN") == normalize("cancion")


def test_normalize_strips_noise():
    cleaned = normalize("Tito Rojas - Siempre Seré (Video Oficial) [HD]")
    assert cleaned == "tito rojas siempre sere"
    assert "feat" not in normalize("Lo Siento feat. Alguien")
    assert "letra" not in normalize("Lo Siento lyrics letra audio")


def test_siempre_sere_beats_por_siempre_tuyo():
    wanted = TrackMeta(title="Siempre Seré", artist="Tito Rojas", duration=322)
    oficial = {"title": "Siempre Seré", "uploader": "Tito Rojas", "duration": 322}
    otra = {"title": "Por Siempre tuyo Sere", "uploader": "tony_ruiz64", "duration": 207}
    assert score(wanted, oficial) > score(wanted, otra)


def test_cover_with_wrong_duration_loses_to_close_match():
    wanted = TrackMeta(title="Lo Siento", artist="Roberto Lugo", duration=210)
    original = {"title": "Lo Siento", "uploader": "Roberto Lugo", "duration": 212}
    cover = {"title": "Lo Siento (cover)", "uploader": "Alguien", "duration": 165}
    assert score(wanted, original) > score(wanted, cover)


def test_remix_not_penalized_when_user_asked():
    remix = {"title": "Lo Siento remix", "uploader": "Roberto Lugo", "duration": 210}
    asked = TrackMeta(title="Lo Siento remix", artist="Roberto Lugo", query="lo siento remix", duration=210)
    plain = TrackMeta(title="Lo Siento", artist="Roberto Lugo", query="lo siento", duration=210)
    assert score(asked, remix) > score(plain, remix)
