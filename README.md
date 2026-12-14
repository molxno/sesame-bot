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
  <img src="https://img.shields.io/badge/Estado-Archivado%20%C2%B7%20portafolio-555555?style=for-the-badge" alt="Archivado">
  <a href="LICENSE"><img src="https://img.shields.io/badge/Licencia-MIT-C4A35A?style=for-the-badge" alt="MIT"></a>
</p>

<p align="center">
  <img src="assets/sesame-banner.jpg" width="100%" alt="Sesame — música y chat en voz">
</p>

## Estado: proyecto archivado (diciembre 2026)

Sesame ya no está en línea. Lo apagué porque **YouTube bloquea la reproducción desde IPs de datacenter**. Pasa con o sin PO Token, y con cookies duró solo unas horas. Sin una IP residencial o un pool de IPs (que cuestan), un bot de música de YouTube en la nube no se sostiene gratis. Los bots grandes que siguen vivos pagan esa infraestructura o dejaron YouTube.

El código queda como proyecto de portafolio. Funciona si lo corres en un equipo con IP residencial (ver *Autohospedaje*).

**Qué muestra este repo:**
- Bot asíncrono en Python con voz cifrada de extremo a extremo (DAVE) y un mezclador de audio que atenúa la música mientras habla el TTS.
- Búsqueda de la versión oficial: metadatos de Spotify, iTunes y Deezer (título, artistas, duración, ISRC), matching difuso con rapidfuzz y filtros de covers, remixes y mixes.
- Playlists de Spotify, Apple Music y YouTube con resolución perezosa.
- Seguridad: lista blanca de dominios (anti-SSRF), rate limits, colas y workers acotados, secretos redactados en logs, contenedor sin root.
- CI/CD con Git Flow obligatorio (ruleset), tests, GitHub Releases, imágenes versionadas en GHCR y despliegue a Azure Container Apps con OIDC, sin secretos de nube en GitHub.
- Diagnóstico de producción: pruebas en vivo en runners de datacenter, circuit breaker y registro del motivo de cada bloqueo.

## Qué es

Sesame es un bot open source de Discord para música y voz.

- Reproduce audio: Spotify (si no, iTunes y luego Deezer) da el nombre oficial, los artistas, la duración y el ISRC. El audio sale **solo de YouTube**. Acepta el nombre de la canción y enlaces de YouTube, YouTube Music, Spotify (canciones y playlists), Apple Music (playlists) y Bandcamp (solo el enlace directo).
- Lee el chat en voz alta (`!tts_on`) y **atenúa** la canción mientras habla.
- Cola, volumen, skip y auto-salida si el canal se queda vacío.
- Comandos con `!` y con `/`.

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

Corría en **Azure Container Apps** (Azure for Students) y se desplegaba solo desde `main`. El job `deploy` del CI/CD solo corre si existe la variable `AZURE_CLIENT_ID` en el repo; sin ella, el pipeline publica la imagen y el release, y no despliega. Para música de YouTube, córrelo en un equipo con **IP residencial**.

Para desarrollar en tu PC hace falta Python 3.13, [FFmpeg](https://ffmpeg.org/) y un token de un **bot de pruebas** (no uses el de producción o responderán dos bots). Copia `.env.example` a `.env`:

```bash
python -m venv .venv
.venv/Scripts/python.exe -m pip install -r requirements-dev.txt   # Windows
python bot.py
```

O con Docker: `docker build -t sesame-bot . && docker run --env-file .env sesame-bot`

## Seguridad y control de costos

- **Enlaces en lista blanca**: solo YouTube, Spotify (canciones y playlists), Apple Music (playlists) y Bandcamp. Cualquier otra URL, incluido un enlace de otra plataforma, se rechaza antes de tocar la red (evita SSRF hacia `localhost` o los metadatos de Azure). FFmpeg solo puede abrir protocolos de red.
- **Sin menciones**: el bot nunca hace `@everyone` ni menciona a nadie, aunque el título de una canción lo intente.
- **Anti-spam**: límites por usuario y por servidor para comandos, `play` y TTS; los avisos de "vas muy rápido" también están limitados para que el bot no se use para hacer spam.
- **Trabajo pesado acotado**: búsquedas y TTS corren en grupos de hilos fijos con timeout; si se llenan, el bot responde "ocupado".
- **Topes de consumo**: 3 servidores con voz a la vez, cola de 200 (solo metadatos hasta que suena), canciones de 15 min, salida por inactividad (5 min) o canal vacío (15 s), sin directos. El bot entra **ensordecido** (no recibe el audio de los demás: menos tráfico y menos costo en Azure).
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

Cómo busca una canción: pide a Spotify el título oficial, el artista principal, la duración y el ISRC (`GET /search` con límite 10 y `GET /tracks/{id}`). Si no hay clave, la API responde 401/403/429 o no hay un resultado que cubra lo que escribiste, usa iTunes y luego Deezer. Con eso arma la consulta de YouTube `artista principal - título oficial` (sin DJ, mix ni otras palabras que no sean la canción, salvo que pidas remix, cover, en vivo, etc.). Si hay ISRC, lo busca primero. Puntúa con [rapidfuzz](https://github.com/rapidfuzz/rapidfuzz) y se queda con la versión fiel: canal «Artista - Topic», oficial o VEVO, duración ± `DURATION_TOLERANCE`, y descarta mix, remix, cover, en vivo, sped up, slowed, 8D, karaoke, compilados y «1 hora» si no lo pediste. Si no hay versión fiel, dice «No encontré la versión oficial de **X**» y sigue con la cola.

Un enlace directo de YouTube o YouTube Music se reproduce tal cual (sin lives, con el tope de duración). `watch?v=…&list=PL…` importa la playlist completa; quita `list` o usa `youtu.be` si quieres una sola canción. Un `list=RD…` o `list=UL…` es un mix automático: si el enlace es un video, suena solo ese video; si es la página del mix, se rechaza.

Playlists: Spotify usa `GET /playlists/{id}/items` solo cuando la API devuelve el contenido (en Development Mode, febrero 2026, eso exige un usuario autenticado dueño de la playlist; con client credentials Spotify responde 401 y Sesame lee el embed público). Apple Music sale del JSON-LD más los artistas de `serialized-server-data`, y cada canción se enriquece con Spotify o iTunes justo antes de buscarla en YouTube. YouTube y YouTube Music se listan con `extract_flat`, sin resolver cada video hasta que le toca sonar. En todos los casos encola como máximo `MAX_PLAYLIST_TRACKS` (default **200**, sin pasar del hueco libre de `MAX_QUEUE`) y resuelve de una en una (precarga como mucho la siguiente). 1 importación por usuario cada 2 min y por servidor cada 1 min.

## YouTube en servidores

YouTube pide un PO Token a las IPs de datacenter (Azure, GitHub Actions) y, si no lo ve, responde «Sign in to confirm you're not a bot». La imagen arranca [bgutil-pot](https://github.com/jim60105/bgutil-ytdlp-pot-provider-rs) **0.8.1** (Rust) solo en `127.0.0.1:4416`, con el plugin de yt-dlp de esa misma versión. No se publica ningún puerto. Deno 2.9.9 resuelve los retos JavaScript de YouTube (`yt-dlp[default]` trae `yt-dlp-ejs`). No se fuerza `player_client`: la guía de PO Token de yt-dlp recomienda el plugin, y el cliente lo elige yt-dlp.

Eso no garantiza que YouTube deje pasar la IP. Si sigue bloqueando, puedes añadir cookies de una **cuenta de Google desechable**, nunca la personal:

1. Abre una ventana privada e inicia sesión con esa cuenta.
2. Entra en YouTube, reproduce un video y exporta las cookies en formato Netscape (`cookies.txt`). La extensión «Get cookies.txt LOCALLY» sirve.
3. Codifícalas en base64 y guárdalas como secreto `YT_COOKIES` en Azure. Máximo 100 KB. Si el archivo no es válido, el bot avisa una vez y sigue sin cookies.
4. YouTube puede invalidarlas cuando quiera. Usarlas para saltarse un control va contra los [Términos de YouTube](https://www.youtube.com/t/terms). No las subas al repositorio ni las pegues en un log.

`YT_PROXY` (http, https o socks5) se aplica a yt-dlp y a FFmpeg, porque las URLs de googlevideo quedan atadas a la IP que las pidió. FFmpeg de esta imagen tunela bien un proxy http(s); socks5 se pasa en el entorno del proceso.

Si YouTube devuelve bot-check, 403 o 429 tres veces seguidas (`YT_BREAKER_FAILURES`), el bot deja de consultarlo durante `YT_BREAKER_COOLDOWN` segundos (default 600) y responde «YouTube está limitando al bot, intenta en unos minutos». Un «no encontré la versión oficial» no abre el circuito.

Variables (los secretos solo en `.env` o en Azure, nunca en git):

| Variable | Default | Qué hace |
| --- | --- | --- |
| `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET` | vacío | Client credentials de una app de Spotify. Sin ellas se usa iTunes/Deezer. |
| `MATCH_MIN_SCORE` | `55` | Puntaje mínimo 0–100 para ordenar candidatos de YouTube. |
| `MAX_PLAYLIST_TRACKS` | `200` | Tope de canciones importadas de una playlist. |
| `OFFICIAL_ONLY` | `true` | Solo versiones fieles. Si no hay, avisa y salta. |
| `OFFICIAL_MIN_SCORE` | `70` | Parecido mínimo título/artista en modo oficial (0–100). |
| `DURATION_TOLERANCE` | `10` | Segundos de diferencia aceptados frente a la duración oficial. |
| `YOUTUBE_SEARCH_RESULTS` | `5` | Resultados de `ytsearch` (1–10). |
| `YT_COOKIES` | vacío | `cookies.txt` Netscape en base64. Secreto. |
| `YT_PROXY` | vacío | Proxy http(s) o socks5 para yt-dlp y FFmpeg. Secreto. |
| `YT_BREAKER_FAILURES` | `3` | Bloqueos seguidos de YouTube antes de abrir el circuito. |
| `YT_BREAKER_COOLDOWN` | `600` | Segundos con el circuito abierto. |

Estructura: `sesame/config.py` (límites), `matching.py` (normalización y puntaje), `metadata.py` (Spotify/iTunes/Deezer), `playlists.py` (parsers), `resolver.py` (fuentes y lista blanca), `audio.py` (FFmpeg, TTS, mezclador), `player.py` (cola por servidor, resolución perezosa), `cog.py` (comandos), `guards.py` (anti-spam), `dave.py` (cifrado de voz), `app.py` (bot).

Para probar una búsqueda real a mano: `python scripts/try_search.py "siempre sere tito rojas"`.

## Aviso

discord.py 2.7.1 no llama las transiciones de davey 0.2.0 (cifrado de voz DAVE). `sesame/dave.py` incluye un puente para eso.

## Legal

- [Condiciones del Servicio](TERMS.md)
- [Política de Privacidad](PRIVACY.md)

## Licencia

[MIT](LICENSE) © 2026 [molxno](https://github.com/molxno)
