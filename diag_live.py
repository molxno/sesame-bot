import subprocess, sys, time
for q in ["bby wow karol g", "neo roneo rusowsky", "no es casualidad willie gonzalez",
          "una aventura grupo niche", "salsa y control lebron brothers", "hace calor plan b",
          "lo siento roberto lugo", "siempre sere tito rojas", "despacito"]:
    t = time.time()
    out = subprocess.run([sys.executable, "scripts/try_search.py", q], capture_output=True, text=True, timeout=180)
    lines = [l for l in out.stdout.strip().splitlines() if l.strip()]
    print(f"### {q} ({time.time()-t:.1f}s) | {lines[0] if lines else ''} | ELEGIDO: {lines[-1].strip() if lines else out.stderr[-200:]}")
