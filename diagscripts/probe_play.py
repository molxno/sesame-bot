"""Reproduce con StreamSource del bot (yt-dlp -> FFmpeg) y comprueba audio, memoria y limpieza."""
import audioop, faulthandler, glob, os, subprocess, sys, time
faulthandler.dump_traceback_later(150, exit=True)
print("inicio", flush=True)
sys.path.insert(0, "/app")
from sesame.youtube_runtime import install_cookies
from sesame.resolver import AudioResolver
from sesame.metadata import MetadataLookup
from sesame.audio import StreamSource

def rss(fragment):
    tot = 0
    for d in glob.glob("/proc/[0-9]*"):
        try:
            cmd = open(d + "/cmdline", "rb").read().replace(b"\0", b" ").decode(errors="replace")
            if fragment in cmd:
                for line in open(d + "/status"):
                    if line.startswith("VmRSS:"):
                        tot += int(line.split()[1])
        except OSError:
            pass
    return tot // 1024

def procs(fragment):
    n = 0
    for d in glob.glob("/proc/[0-9]*"):
        try:
            if fragment in open(d + "/cmdline", "rb").read().decode(errors="replace"):
                n += 1
        except OSError:
            pass
    return n

prov = subprocess.Popen(["/usr/local/libexec/bgutil-pot", "server", "--host", "127.0.0.1", "--port", "4416"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(4)
cookie = install_cookies(os.environ.get("YT_COOKIES", ""))
print("cookies:", "sí" if cookie else "NO")
res = AudioResolver(900, 200, match_min_score=55, metadata=MetadataLookup(client_id="", client_secret="", min_score=55),
                    official_only=True, cookiefile=str(cookie) if cookie else None)

for query, seconds, skip in (("hace calor plan b", 15, False), ("bby wow karol g", 15, False), ("despacito", 3, True)):
    t0 = time.perf_counter()
    print("resolviendo", query, flush=True)
    track = res.resolve(query)
    src = StreamSource(track, 900, cookiefile=str(cookie) if cookie else None, refresh=res.refresh if hasattr(res, "refresh") else None)
    print("  resuelto, abriendo StreamSource", flush=True)
    frames, total, loud, first = 0, 0, 0, None
    peak = 0
    while frames < seconds * 50:
        data = src.read()
        if not data:
            break
        if first is None:
            print("  primer frame", flush=True)
            first = time.perf_counter() - t0
        frames += 1
        total += len(data)
        if audioop.rms(data, 2) > 200:
            loud += 1
        if frames == 250:
            peak = rss("python") + rss("ffmpeg") + rss("bgutil-pot")
    jsons = len(glob.glob("/tmp/**/*.json", recursive=True)) + len(glob.glob(os.path.expanduser("~/.cache/**/*.json"), recursive=True))
    print(f"[{query}] {track.title} | audio={frames/50:.1f}s de {seconds}s | con sonido={loud*100//max(frames,1)}% | "
          f"primer audio a {first or 0:.1f}s | RSS ~{peak or (rss('python')+rss('ffmpeg')+rss('bgutil-pot'))} MB | "
          f"yt-dlp vivos={procs('yt_dlp')} ffmpeg vivos={procs('ffmpeg')} | fallo={src.failed()}")
    print("  cleanup...", flush=True)
    src.cleanup()
    time.sleep(1.5)
    print(f"   tras cleanup{' (skip a medias)' if skip else ''}: yt-dlp vivos={procs('yt_dlp')} ffmpeg vivos={procs('ffmpeg')}")
prov.terminate()
