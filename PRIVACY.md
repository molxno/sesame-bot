# Política de Privacidad de Sesame

_Última actualización: 12 de diciembre de 2026_

Esta política explica qué datos trata Sesame, el bot de Discord mantenido por **molxno** (Santiago Molano Holguín), y para qué.

## 1. Datos que procesa
- **Mensajes de texto**: Sesame lee el contenido de los mensajes de los canales que puede ver **solo para detectar comandos** (por ejemplo `!play`). Si alguien activa `tts_on` en un canal, también procesa los mensajes de ese canal escritos por personas que están en el mismo canal de voz que el bot, para leerlos en voz alta.
- **Identificadores de Discord**: IDs de servidores, canales y usuarios, y el nombre visible de quien escribe (se dice antes del mensaje leído).
- **Estado de voz**: en qué canal de voz está cada persona, para unirse al canal correcto y salir cuando queda vacío. El bot entra ensordecido y **no escucha ni graba audio** de los usuarios.
- **Búsquedas**: el texto o enlace que se pasa a `play` (incluida la URL de una playlist).

## 2. Para qué se usan
Únicamente para prestar las funciones del bot: reproducir música, leer el chat en voz alta y aplicar límites contra abuso.

## 3. Almacenamiento
Sesame **no guarda** mensajes, búsquedas ni audio en ninguna base de datos. Las colas y los límites anti-spam existen solo en memoria y se borran al reiniciar el bot. Los registros técnicos (logs) pueden incluir IDs de servidores y canales y títulos de canciones; se usan para diagnosticar errores y no se conservan de forma permanente.

## 4. Servicios de terceros
Para funcionar, Sesame envía datos a:
- **Google Translate (gTTS)**: el texto de los mensajes que se leen en voz alta, para generar la voz.
- **YouTube**: el nombre oficial de la canción (o el enlace que pegaste) para obtener audio. El PO Token se genera dentro del contenedor, en `127.0.0.1`, y no sale a otro servicio nuestro. Si quien opera el bot configura `YT_COOKIES`, esas cookies de una cuenta de Google del operador se envían a YouTube; Sesame no recibe cookies de las personas del servidor de Discord. `YT_PROXY`, si existe, es el proxy del operador.
- **Bandcamp**: solo si pegas un enlace directo de ese sitio, para obtener ese audio.
- **Spotify**: si hay `SPOTIFY_CLIENT_ID` y `SPOTIFY_CLIENT_SECRET`, la [Web API](https://developer.spotify.com/documentation/web-api) con *client credentials*: búsqueda de canciones (máximo 10), lectura de una pista por id (título, artistas, duración e ISRC) y, solo si Spotify lo permite para esa playlist, `GET /playlists/{id}/items`. Las playlists ajenas se leen desde la página pública de embed. Si no hay credenciales o la API falla, no se envía nada a Spotify salvo el enlace público de la canción o el embed de la playlist.
- **iTunes Search API (Apple) y Deezer**: respaldo gratuito, sin clave, para los mismos metadatos (título, artista, duración) cuando Spotify no está disponible.
- **Apple Music (music.apple.com)**: si pegas el enlace de una playlist, Sesame descarga la página pública para leer el listado (no usa la API de Apple, que es de pago) y luego pide a Spotify o iTunes el nombre oficial y la duración de cada canción antes de buscarla en YouTube.
- **Microsoft Azure**: infraestructura donde se ejecuta el bot.
- **Discord**: plataforma sobre la que funciona el bot.

Cada servicio tiene su propia política de privacidad.

## 5. Compartir datos
Sesame no vende ni comparte datos con fines comerciales o publicitarios.

## 6. Tus opciones
- Desactiva la lectura del chat con `tts_off` o no escribas en el canal leído.
- Un administrador puede expulsar el bot del servidor en cualquier momento; eso detiene todo tratamiento de datos de ese servidor.
- Para consultas o solicitudes sobre tus datos (incluidos tus derechos bajo la Ley 1581 de 2012 de Colombia), abre un *issue* en https://github.com/molxno/sesame-bot/issues.

## 7. Menores
Sesame sigue las reglas de edad de Discord y no está dirigido a menores de la edad mínima que exige Discord en cada país.

## 8. Cambios
Esta política puede actualizarse. La versión vigente es la publicada en este repositorio.
