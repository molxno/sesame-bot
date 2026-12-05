<p align="center">
  <img src="assets/sesame-avatar.jpg" width="160" height="160" alt="Sesame">
</p>

<h1 align="center">Sesame</h1>

<p align="center">
  <strong>Bot de Discord de música y voz.</strong><br>
  Entra al canal, pone canciones y lee el chat en voz alta.<br>
  Mientras habla, baja la música — no la para.
</p>

<p align="center">
  <a href="https://discord.com/oauth2/authorize?client_id=1575009817263874148&permissions=2181656960&scope=bot%20applications.commands"><img src="https://img.shields.io/badge/Invitar%20a%20Sesame-5865F2?style=for-the-badge&logo=discord&logoColor=white" alt="Invitar a Sesame"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/Licencia-MIT-C4A35A?style=for-the-badge" alt="MIT"></a>
</p>

<p align="center">
  <img src="assets/sesame-banner.jpg" width="100%" alt="Sesame — música y chat en voz">
</p>

## Qué es

Sesame es un bot **público y open source**. Cualquier persona puede añadirlo a su servidor. No hace falta instalar nada: pulsa **Invitar a Sesame**, elige el servidor y usa `/play` o `!help`.

- Reproduce audio: identifica la canción (Spotify / iTunes / Deezer), busca en SoundCloud la versión más fiel (descarta adelantos de 30 s y DRM), y si no hay un buen match pasa a YouTube. Acepta enlaces de SoundCloud, YouTube, Spotify (canciones y playlists), Apple Music (playlists) y Bandcamp.
- Lee el chat en voz alta (`!tts_on`) y **atenúa** la canción mientras habla.
- Cola, volumen, skip y auto-salida si el canal se queda vacío.
- Comandos con `!` y con `/`.

**Invitación (cualquier servidor):**  
https://discord.com/oauth2/authorize?client_id=1575009817263874148&permissions=2181656960&scope=bot%20applications.commands

Quien invite necesita permiso de **Gestionar servidor**. Intents en el portal: Message Content, y el bot marcado como **Public Bot**.

## Comandos

| Comando | Qué hace |
| --- | --- |
| `!help` / `/help` | Lista todos los comandos |
| `!play <canción, enlace o playlist>` / `/play` | Encola y reproduce |
| `!skip` / `/skip` (`!next`, `!siguiente`) | Siguiente de la cola |
| `!stop` / `/stop` | Para todo y vacía la cola |
| `!queue` / `/queue` | Qué suena y qué sigue |
| `!nowplaying` / `/nowplaying` | Pista actual y volumen |
| `!volume <0-100>` / `/volume` | Volumen |
| `!leave` / `/leave` | Sale del canal de voz |
| `!tts_on` / `/tts_on` | Lee este canal (baja la música) |
| `!tts_off` / `/tts_off` | Deja de leer el chat |
| `!test_audio` / `/test_audio` | Tono de 3 s (solo moderadores) |

`skip`, `stop`, `volume`, `leave` y `tts_on/off` solo funcionan si estás en el mismo canal de voz que el bot (los moderadores pueden siempre).

## Autohospedaje

Producción corre en **Azure Container Apps** (Azure for Students: crédito sin tarjeta y con límite de gasto) y se despliega sola desde `main` (ver CI/CD).

Para desarrollar en tu PC hace falta Python 3.13, [FFmpeg](https://ffmpeg.org/) y un token de un **bot de pruebas** (no uses el de producción o responderán dos bots). Copia `.env.example` a `.env`:

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements-dev.txt   # Windows
python bot.py
```

O con Docker: `docker build -t sesame-bot . && docker run --env-file .env sesame-bot`

## Seguridad y control de costos

- **Enlaces en lista blanca**: solo SoundCloud, YouTube, Spotify (canciones y playlists), Apple Music (playlists) y Bandcamp. Cualquier otra URL se rechaza antes de tocar la red (evita SSRF hacia `localhost` o los metadatos de Azure). FFmpeg solo puede abrir protocolos de red.
- **Sin menciones**: el bot nunca hace `@everyone` ni menciona a nadie, aunque el título de una canción lo intente.
- **Anti-spam**: límites por usuario y por servidor para comandos, `play` y TTS; los avisos de "vas muy rápido" también están limitados para que el bot no se use para hacer spam.
- **Trabajo pesado acotado**: búsquedas y TTS corren en grupos de hilos fijos con timeout; si se llenan, el bot responde "ocupado".
- **Topes de consumo**: 3 servidores con voz a la vez, cola de 20, canciones de 15 min, salida por inactividad (5 min) o canal vacío (15 s), sin directos. El bot entra **ensordecido** (no recibe el audio de los demás: menos tráfico y menos costo en Azure).
- **Servidores**: como máximo `MAX_GUILDS` (10). Con `ALLOWED_GUILD_IDS` puedes limitarlo a tus servidores; en cualquier otro se sale solo.
- **Contenedor sin root**, token solo como secret de Azure y nunca en logs (se enmascara).

Todos los límites se cambian con variables de entorno en Azure (lista y valores por defecto en `sesame/config.py`).

## CI/CD

Un solo workflow (`.github/workflows/ci-cd.yml`), con Git Flow ([CONTRIBUTING.md](CONTRIBUTING.md)):

1. **PR** a `develop` o `main`: valida el nombre de la rama y corre los tests.
2. **Merge a `main`**: tests → imagen `ghcr.io/molxno/sesame-bot:v1.<número>` + **Release `v1.<número>`** con notas automáticas → **despliegue en Azure**.

Una sola versión une todo: la Release y su tag de git, la imagen en GHCR y lo que corre en Azure (el log dice `versión=v1.<número>`). Para volver atrás, en Azure pon la imagen de una Release anterior.

El despliegue usa OIDC (sin contraseñas guardadas). Configuración única: ejecuta `scripts/azure-setup-cicd.sh` en Azure Cloud Shell y crea las 3 variables que imprime en **Settings → Secrets and variables → Actions → Variables**. Mientras no existan, el pipeline publica la imagen pero no despliega.

## Desarrollo

```bash
pip install -r requirements-dev.txt
python -m pytest -q
```

Cómo busca una canción: pide metadatos canónicos (título, artista, duración) a la Web API de Spotify si hay `SPOTIFY_CLIENT_ID` y `SPOTIFY_CLIENT_SECRET`; si no hay clave, la API falla (401/403/429) o no hay buen resultado, usa iTunes y luego Deezer (gratis, sin clave). Con eso busca en SoundCloud `artista título`, puntúa con [rapidfuzz](https://github.com/rapidfuzz/rapidfuzz) (título, artista, duración ±8 s, penaliza cover/remix/karaoke si no lo pediste) y prueba los mejores. Por debajo de `MATCH_MIN_SCORE` (default **55**, rango 0–100) pasa a YouTube. Si la versión no parece la original, el mensaje de cola añade `(cover/remix)`.

Playlists de Spotify o Apple Music: lee el listado de la página pública (embed de Spotify; HTML/JSON-LD de Apple Music), **no** descarga el audio de golpe. Encola hasta `MAX_PLAYLIST_TRACKS` (default **200**, sin pasar del hueco libre de `MAX_QUEUE`, también 200: en cola solo hay metadatos) y resuelve cada pista cuando le toca sonar (precarga como mucho la siguiente). 1 importación por usuario cada 2 min y por servidor cada 1 min.

Variables nuevas (todas opcionales; valores reales solo en `.env` o en Azure, nunca en git):

| Variable | Default | Qué hace |
| --- | --- | --- |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | vacío | Client credentials de una app de Spotify. Sin ellas se usa iTunes/Deezer. |
| `MATCH_MIN_SCORE` | `55` | Puntaje mínimo 0–100 para aceptar un candidato de SoundCloud. |
| `MAX_PLAYLIST_TRACKS` | `200` | Tope de canciones importadas de una playlist. |
| `OFFICIAL_ONLY` | `true` | Solo versiones fieles: sin mix/remix/cover/intro/en vivo (salvo que lo pidas) y con la duración oficial ± `DURATION_TOLERANCE`. Si no hay, avisa y salta en vez de poner otra cosa. |
| `OFFICIAL_MIN_SCORE` | `70` | Parecido mínimo título/artista en modo oficial (0–100). |
| `DURATION_TOLERANCE` | `10` | Segundos de diferencia aceptados frente a la duración oficial. |

Estructura: `sesame/config.py` (límites), `matching.py` (normalización y puntaje), `metadata.py` (Spotify/iTunes/Deezer), `playlists.py` (parsers), `resolver.py` (fuentes y lista blanca), `audio.py` (FFmpeg, TTS, mezclador), `player.py` (cola por servidor, resolución perezosa), `cog.py` (comandos), `guards.py` (anti-spam), `dave.py` (cifrado de voz), `app.py` (bot).

Para probar una búsqueda real a mano: `python scripts/try_search.py "siempre sere tito rojas"`.

## Aviso

discord.py 2.7.1 no llama las transiciones de davey 0.2.0 (cifrado de voz DAVE). `sesame/dave.py` incluye un puente para eso.

## Legal

- [Condiciones del Servicio](TERMS.md)
- [Política de Privacidad](PRIVACY.md)

## Licencia

[MIT](LICENSE) © 2026 [molxno](https://github.com/molxno)
