"""Emparejamiento de pistas: normalización y puntuación (funciones puras, sin red)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from rapidfuzz import fuzz

# Palabras que delatan una versión alternativa. Solo se penalizan si el usuario no las pidió.
VARIANT_MARKERS = (
    "remix",
    "cover",
    "karaoke",
    "live",
    "en vivo",
    "8d",
    "slowed",
    "sped up",
    "nightcore",
    "instrumental",
    "mix",
    "rmx",
    "intro",
    "edit",
    "bootleg",
    "mashup",
    "acapella",
    "reverb",
    "tribute",
    "version",
)

_PARENS = re.compile(r"\([^)]*\)|\[[^\]]*\]")
_FEAT = re.compile(r"\b(?:feat\.?|ft\.?|featuring|con)\b", re.IGNORECASE)
_VIDEO_NOISE = re.compile(
    r"\b(?:official\s+video|video\s+oficial|official|oficial|lyrics?|letra|audio)\b",
    re.IGNORECASE,
)
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_SPACES = re.compile(r"\s+")

TITLE_WEIGHT = 0.55
ARTIST_WEIGHT = 0.30
DURATION_CLOSE_BONUS = 12.0
DURATION_FAR_PENALTY = 35.0
VARIANT_PENALTY = 20.0
DURATION_CLOSE_SECONDS = 8
DURATION_FAR_SECONDS = 30


@dataclass(frozen=True)
class TrackMeta:
    """Metadatos canónicos (título, artista, duración) usados para buscar y puntuar audio."""

    title: str
    artist: str = ""
    duration: int | None = None
    query: str = ""
    source: str = ""

    def search_query(self) -> str:
        parts = " ".join(p for p in (self.artist, self.title) if p).strip()
        return parts or self.query or self.title

    def asked_text(self) -> str:
        return " ".join(p for p in (self.query, self.title, self.artist) if p)

    @classmethod
    def from_query(cls, query: str) -> TrackMeta:
        query = query.strip()
        return cls(title=query, query=query, source="query")


def normalize(text: str) -> str:
    """Minúsculas, sin tildes, sin paréntesis, sin feat./ruido de vídeo y sin puntuación."""
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = _PARENS.sub(" ", text)
    text = _FEAT.sub(" ", text)
    text = _VIDEO_NOISE.sub(" ", text)
    text = _NON_ALNUM.sub(" ", text)
    return _SPACES.sub(" ", text).strip()


def _phrase_in(haystack: str, phrase: str) -> bool:
    return f" {normalize(phrase)} " in f" {haystack} "


def _normalize_all(text: str) -> str:
    """Como normalize() pero SIN quitar paréntesis: '(mix zafra)' o '[Intro DJ]' delatan versiones."""
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = _NON_ALNUM.sub(" ", text)
    return _SPACES.sub(" ", text).strip()


def variant_markers(text: str) -> frozenset[str]:
    normalized = _normalize_all(text)
    if not normalized:
        return frozenset()
    return frozenset(marker for marker in VARIANT_MARKERS if _phrase_in(normalized, marker))


def is_faithful(
    wanted: TrackMeta,
    candidate: dict,
    match_score: float,
    *,
    min_score: float,
    duration_tolerance: int,
) -> bool:
    """¿Es (muy probablemente) la versión original?

    - Sin palabras de versión alternativa (mix, remix, cover, intro, en vivo...) que el usuario no pidió.
    - Puntaje de título/artista suficiente.
    - Si conocemos la duración oficial: el candidato debe durar lo mismo (± tolerancia).
    """
    if match_score < min_score:
        return False
    blob = f"{candidate.get('title') or ''} {candidate.get('uploader') or candidate.get('channel') or ''}"
    if variant_markers(blob) - variant_markers(wanted.asked_text()):
        return False
    if wanted.duration:
        got = candidate.get("duration")
        if not got or abs(int(got) - int(wanted.duration)) > duration_tolerance:
            return False
    return True


def detect_variant(wanted: TrackMeta, candidate: dict, match_score: float, original_cutoff: float = 70.0) -> str | None:
    """'cover/remix' si las palabras clave o un puntaje flojo sugieren que no es la original."""
    blob = f"{candidate.get('title') or ''} {candidate.get('uploader') or candidate.get('channel') or ''}"
    extra = variant_markers(blob) - variant_markers(wanted.asked_text())
    if extra or match_score < original_cutoff:
        return "cover/remix"
    return None


_STOPWORDS = frozenset({"de", "la", "el", "los", "las", "y", "a", "en", "the", "of", "and"})
COVERAGE_TOKEN_RATIO = 85


def query_coverage(query: str, title: str, artist: str = "") -> float:
    """Fracción (0..1) de las palabras pedidas que aparecen en título + artista del resultado.

    A diferencia de token_set_ratio (que da 100 si el título está contenido en la consulta),
    esto exige que TODO lo que escribió el usuario esté: "hace calor plan b" no acepta
    "Hace Calor" de otro artista.
    """
    wanted = [t for t in normalize(query).split() if t not in _STOPWORDS]
    if not wanted:
        return 0.0
    have = normalize(f"{title} {artist}").split()
    if not have:
        return 0.0
    hits = 0
    for token in wanted:
        if token in have or any(fuzz.ratio(token, h) >= COVERAGE_TOKEN_RATIO for h in have if len(h) > 2):
            hits += 1
    return hits / len(wanted)


def _duration_adjust(wanted: int | None, candidate: float | int | None) -> float:
    if not wanted or not candidate:
        return 0.0
    diff = abs(int(candidate) - int(wanted))
    if diff <= DURATION_CLOSE_SECONDS:
        return DURATION_CLOSE_BONUS
    if diff > DURATION_FAR_SECONDS:
        return -DURATION_FAR_PENALTY
    # 9–30 s: penalización lineal hasta ~15 puntos.
    return -((diff - DURATION_CLOSE_SECONDS) / (DURATION_FAR_SECONDS - DURATION_CLOSE_SECONDS)) * 15.0


def score(wanted: TrackMeta, candidate: dict) -> float:
    """Puntaje 0..100: título (peso alto), artista, duración y penalización de versiones raras."""
    title = str(candidate.get("title") or "")
    uploader = str(candidate.get("uploader") or candidate.get("channel") or "")
    if not title and not uploader:
        return 0.0

    wanted_title = normalize(wanted.title)
    cand_title = normalize(title)
    title_score = float(fuzz.token_set_ratio(wanted_title, cand_title)) if wanted_title and cand_title else 0.0

    wanted_artist = normalize(wanted.artist)
    if wanted_artist:
        artist_score = float(fuzz.token_set_ratio(wanted_artist, normalize(f"{uploader} {title}")))
    else:
        artist_score = title_score

    combined = TITLE_WEIGHT * title_score + ARTIST_WEIGHT * artist_score
    combined += _duration_adjust(wanted.duration, candidate.get("duration"))

    extra = variant_markers(f"{title} {uploader}") - variant_markers(wanted.asked_text())
    if extra:
        combined -= VARIANT_PENALTY * min(len(extra), 2)

    return max(0.0, min(100.0, combined))
