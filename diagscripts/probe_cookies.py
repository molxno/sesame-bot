"""Corre scripts/live_probe.py con las cookies de YT_COOKIES (nunca las imprime)."""
import os
import sys

sys.path.insert(0, "/app")
sys.path.insert(0, "/app/scripts")

from sesame import resolver
from sesame.youtube_runtime import install_cookies

path = install_cookies(os.environ.get("YT_COOKIES", ""))
print("COOKIES:", "cargadas" if path else "NO cargadas")
original = resolver.AudioResolver.__init__


def patched(self, *args, **kwargs):
    kwargs["cookiefile"] = str(path) if path else None
    original(self, *args, **kwargs)


resolver.AudioResolver.__init__ = patched
import live_probe  # noqa: E402

live_probe.APPLE_PLAYLIST = "https://music.apple.com/us/playlist/todays-hits/pl.f4d106fed2bd41149aaacabb233eb5eb"
raise SystemExit(live_probe.main())
