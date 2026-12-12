"""Resuelve una canción con cookies y reproduce 5 s con FFmpeg como lo hace el bot. No imprime URLs."""
import os, re, subprocess, sys, time, urllib.request
sys.path.insert(0, "/app")
from sesame.youtube_runtime import install_cookies
from sesame.resolver import AudioResolver
from sesame.metadata import MetadataLookup

prov = subprocess.Popen(["/usr/local/libexec/bgutil-pot", "server", "--host", "127.0.0.1", "--port", "4416"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
time.sleep(4)
path = install_cookies(os.environ.get("YT_COOKIES", ""))
r = AudioResolver(900, 200, match_min_score=55, metadata=MetadataLookup(client_id="", client_secret="", min_score=55),
                  official_only=True, cookiefile=str(path) if path else None)
t = r.resolve("hace calor plan b")
u = t.stream_url
print("protocolo/host:", u.split("://")[0], re.sub(r"^https?://([^/]+).*", r"\1", u)[:40], "m3u8" if "m3u8" in u else "directo")
print("headers:", sorted(t.headers))
def run(extra_before):
    h = "".join(f"{k}: {v}\r\n" for k, v in t.headers.items())
    cmd = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error"] + extra_before + ["-headers", h, "-i", u, "-t", "5", "-f", "null", "-"]
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    err = re.sub(r"https?://\S+", "<URL>", p.stderr)[-800:]
    print("codigo", p.returncode, "| stderr:", err.strip() or "(vacío)")
print("== como el bot (whitelist) =="); run(["-protocol_whitelist", "https,http,tls,tcp,crypto,hls", "-reconnect", "1", "-reconnect_streamed", "1"])
print("== sin whitelist =="); run([])
prov.terminate()
