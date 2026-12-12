#!/bin/sh
/usr/local/libexec/bgutil-pot server --host 127.0.0.1 --port 4416 >/dev/null 2>&1 &
sleep 4
python - <<'PY'
import base64, os
open("/tmp/c.txt","wb").write(base64.b64decode(os.environ["YT_COOKIES"]))
PY
V="https://www.youtube.com/watch?v=kJQP7kiw5Fk"
echo "== descarga con yt-dlp (default) =="
yt-dlp -v --cookies /tmp/c.txt -f bestaudio --download-sections "*0-5" -o "/tmp/a.%(ext)s" "$V" 2>&1 | grep -iE "player_client|client|po token|gvs|403|error|Destination|has already|100%" | sed -E 's#https?://[^ ]+#<URL>#g' | head -25
for C in default mweb web tv tv_simply web_safari android_vr ios; do
  U=$(yt-dlp --cookies /tmp/c.txt --extractor-args "youtube:player_client=$C" -f bestaudio -g "$V" 2>/tmp/e.txt | head -1)
  if [ -z "$U" ]; then echo "$C: sin URL ($(tail -1 /tmp/e.txt | cut -c1-120))"; continue; fi
  R=$(ffmpeg -nostdin -hide_banner -loglevel error -user_agent "Mozilla/5.0" -i "$U" -t 4 -f null - 2>&1 | sed -E 's#https?://[^ ]+#<URL>#g' | tail -1)
  echo "$C: $(echo "$U" | grep -q m3u8 && echo hls || echo directo) ffmpeg=${R:-OK}"
done
rm -f /tmp/c.txt
