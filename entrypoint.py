"""Arranca el proveedor de PO tokens en 127.0.0.1:4416 y después el bot.

`python entrypoint.py python -c ...` ejecuta ese comando sin el proveedor
(lo usa el job de CI que solo importa el bot). Si el proveedor muere, se
reintenta; el bot no se cae por eso. SIGTERM lo propaga discord.py y, al
volver, se para el proveedor.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
import urllib.request

BINARY = os.environ.get("BGUTIL_BIN", "/usr/local/libexec/bgutil-pot")
PING = "http://127.0.0.1:4416/ping"
READY_TIMEOUT = 20.0


def _ping() -> bool:
    try:
        with urllib.request.urlopen(PING, timeout=1.5) as response:
            return 200 <= getattr(response, "status", 200) < 300
    except Exception:
        return False


def _wait_ready(stop: threading.Event) -> bool:
    deadline = time.monotonic() + READY_TIMEOUT
    while time.monotonic() < deadline and not stop.is_set():
        if _ping():
            return True
        stop.wait(0.4)
    return _ping()


def _supervise(stop: threading.Event) -> None:
    delay = 1.0
    while not stop.is_set():
        try:
            proc = subprocess.Popen(
                [BINARY, "server", "--host", "127.0.0.1", "--port", "4416"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except FileNotFoundError:
            print("Proveedor de PO tokens no encontrado; YouTube puede bloquear al bot", file=sys.stderr)
            return
        while proc.poll() is None:
            if stop.wait(1.0):
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                return
        print(f"Proveedor de PO tokens terminó (código {proc.returncode}); lo reintento", file=sys.stderr)
        if stop.wait(delay):
            return
        delay = min(delay * 2, 30.0)


def main(argv: list[str]) -> int:
    if argv and argv != ["bot"]:
        os.execvp(argv[0], argv)
    stop = threading.Event()
    threading.Thread(target=_supervise, args=(stop,), name="sesame-pot", daemon=True).start()
    if _wait_ready(stop):
        print("Proveedor de PO tokens listo en 127.0.0.1:4416", file=sys.stderr)
    else:
        print("Proveedor de PO tokens no respondió a tiempo; el bot arranca igual", file=sys.stderr)
    try:
        from sesame.app import run

        run()
        return 0
    finally:
        stop.set()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
