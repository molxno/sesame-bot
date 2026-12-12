import os, sys, subprocess, time
sys.path.insert(0, "/app")
from sesame.youtube_runtime import install_cookies
from sesame.resolver import AudioResolver
from sesame.metadata import MetadataLookup
from sesame.matching import TrackMeta, detect_variant, is_faithful
prov = subprocess.Popen(["/usr/local/libexec/bgutil-pot","server","--host","127.0.0.1","--port","4416"],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
time.sleep(3)
c = install_cookies(os.environ.get("YT_COOKIES",""))
md = MetadataLookup(client_id="", client_secret="", min_score=55)
r = AudioResolver(900, 200, match_min_score=55, metadata=md, official_only=True, cookiefile=str(c) if c else None)
for q in ["Me Va A Extrañar Guapacha", "Me Va A Extrañar - Guapacha+letra Voc. German Medina / DJ NARENG SALSA",
          "me va a extrañar german medina", "streets doja cat", "estar enamorado golpe a golpe"]:
    print("\n### ", q, flush=True)
    m = md.search(q)
    print("  META:", (m.artist, m.title, m.duration, m.source) if m else None)
    meta = m or TrackMeta.from_query(q)
    try:
        for pts, e in r.youtube_candidates(meta)[:6]:
            print(f"  cand {pts:5.1f} | {e.get('title')} | {e.get('channel') or e.get('uploader')} | {e.get('duration')}")
    except Exception as ex:
        print("  cand ERR", ex)
    try:
        t = r.resolve(q); tr = r.last_trace
        print("  => PLAY:", t.title, "|", tr.get("channel"), "|", t.duration, "| query:", tr.get("accepted_query"))
    except Exception as ex:
        print("  => ERR:", getattr(ex, "user_message", ex))
prov.terminate()
