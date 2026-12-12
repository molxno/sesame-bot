"""Prueba búsquedas reales a mano (usa red).

    python scripts/try_search.py "siempre sere tito rojas"
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def main(argv: list[str] | None = None) -> int:
    from dotenv import load_dotenv

    from sesame.config import Settings
    from sesame.matching import TrackMeta
    from sesame.metadata import MetadataLookup
    from sesame.resolver import AudioResolver, ResolveError

    load_dotenv(ROOT / ".env")
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print('Uso: python scripts/try_search.py "canción artista"', file=sys.stderr)
        return 2
    query = " ".join(args).strip()
    settings = Settings.from_env()
    lookup = MetadataLookup(
        client_id=settings.spotify_client_id,
        client_secret=settings.spotify_client_secret,
        min_score=settings.match_min_score,
    )
    meta = lookup.search(query) or TrackMeta.from_query(query)
    duration = f"{meta.duration}s" if meta.duration else "sin duración"
    print(f"Metadatos [{meta.source or 'query'}]: {meta.artist} — {meta.title} ({duration})")

    resolver = AudioResolver(
        settings.max_track_seconds,
        settings.max_query_chars,
        match_min_score=settings.match_min_score,
        metadata=lookup,
        official_only=settings.official_only,
        official_min_score=settings.official_min_score,
        duration_tolerance=settings.duration_tolerance,
    )
    print(f"Umbral MATCH_MIN_SCORE={settings.match_min_score} OFFICIAL_ONLY={settings.official_only}")
    print(f"Consulta YouTube: {meta.search_query()}")
    if meta.isrc:
        print(f"ISRC: {meta.isrc}")
    print("Candidatos YouTube:")
    try:
        candidates = resolver.youtube_candidates(meta)
    except Exception as exc:
        print(f"  (búsqueda falló: {exc})")
        candidates = []
    if not candidates:
        print("  (ninguno)")
    for points, entry in candidates[:10]:
        title = entry.get("title") or "?"
        uploader = entry.get("uploader") or ""
        dur = entry.get("duration")
        dur_txt = f"{int(dur)}s" if dur else "?"
        mark = " ✓" if points >= settings.match_min_score else ""
        print(f"  {points:5.1f}  {dur_txt:>6}  {title}  [{uploader}]{mark}")

    print("Elegido:")
    try:
        track = resolver.resolve(query)
    except ResolveError as exc:
        print(f"  {exc.user_message}")
        return 1
    variant = f" ({track.variant})" if track.variant else ""
    score_txt = f"{track.match_score:.1f}" if track.match_score is not None else "?"
    print(f"  {track.title} · {track.duration}s · {track.source} · score={score_txt}{variant}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
