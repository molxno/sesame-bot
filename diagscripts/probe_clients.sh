#!/bin/sh
/usr/local/libexec/bgutil-pot server --host 127.0.0.1 --port 4416 >/dev/null 2>&1 &
sleep 4
python - <<'PY'
import base64, os
open("/tmp/c.txt","wb").write(base64.b64decode(os.environ["YT_COOKIES"]))
PY
V="https://www.youtube.com/watch?v=kJQP7kiw5Fk"
J=$(yt-dlp --cookies /tmp/c.txt -f bestaudio -j "$V" 2>/dev/null)
U=$(echo "$J" | python -c "import json,sys;print(json.load(sys.stdin)['url'])")
UA=$(echo "$J" | python -c "import json,sys;print(json.load(sys.stdin)['http_headers']['User-Agent'])")
echo "== A: ffmpeg URL + range =="
ffmpeg -nostdin -hide_banner -loglevel error -user_agent "$UA" -i "${U}&range=0-10000000" -t 4 -f null - 2>&1 | sed -E 's#https?://[^ ]+#<URL>#g' | tail -2; echo "codigo $?"
echo "== B: yt-dlp -o - | ffmpeg pipe =="
START=$(date +%s)
yt-dlp -q --no-warnings --cookies /tmp/c.txt -f bestaudio -o - "$V" 2>/tmp/y.txt | ffmpeg -nostdin -hide_banner -loglevel error -i pipe:0 -t 20 -f s16le -ar 48000 -ac 2 - 2>/tmp/f.txt | wc -c
echo "tiempo $(( $(date +%s) - START ))s ; yt-dlp err: $(sed -E 's#https?://[^ ]+#<URL>#g' /tmp/y.txt | tail -2) ; ffmpeg err: $(tail -2 /tmp/f.txt)"
echo "(20 s de PCM 48k estéreo = 3840000 bytes)"
rm -f /tmp/c.txt
