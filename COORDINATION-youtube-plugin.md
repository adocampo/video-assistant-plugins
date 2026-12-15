# COORDINATION — Plugin de YouTube (va-yt)

Pedido del owner (2026-12-15). Repo del plugin: `va-yt/` en ESTE repo
(video-assistant-plugins), modelo a seguir: `va-tve/`. Catálogo: añadir entrada
como la de RTVE Play (icon cuadrado servido desde el repo — el icono lo aporta
el plugin, doctrina del owner).

## Decisiones de diseño
- **Sin API key de Google**: todo vía `yt-dlp` (dependencia pip del paquete).
  Búsqueda con `ytsearchN:`, extracción de streams con el extractor de
  YouTube (firma/cifrado resueltos por yt-dlp). Cero fricción de alta para el
  usuario; si algún día hiciera falta la Data API v3, se añade como config
  opcional, no como requisito.
- El plugin se instala como paquete con entry-point `vass.plugins`
  (`vass-youtube = "vass_youtube"`), manifest.json dentro del paquete con su
  icono cuadrado (YouTube: triángulo rojo sobre blanco, lo dibuja/empaqueta el
  plugin, NUNCA el core).

## v1 — proveedor «youtube» (vídeos)
- `search(query, limit)` → `[{ref: "yt:<video_id>", title, poster (thumbnail),
  duration, channel, live: bool}]` vía `ytsearch` (yt-dlp, extract_flat donde
  permita).
- `resolve(ref)` → `{"url", "headers": {User-Agent, Referer}}` — la mejor
  calidad directa que dé yt-dlp (formato progresivo mp4 si existe para los
  reproductores tontos, si no el mejor stream con sus headers). Cache corto
  (los URLs de YouTube caducan ~6 h; resolver cada vez es más simple, valorar
  TTL 1 h en KV).
- Timeout de búsqueda holgado (yt-dlp no es instantáneo): registrar con
  `timeout=20`.
- Configuración del plugin (`api.config()`): idioma de búsqueda (por defecto
  el del aparato/usuario), modo estricto de contenido (safe search on/off).

## v1 — proveedor «youtube_live» (canales en directo favoritos)
- Config del plugin: lista de **canales** (URLs o @handles) que el usuario
  añade. El proveedor lista sus directos activos (yt-dlp `--flat-playlist`
  sobre la pestaña `live` del canal) → aparecen como canales de TV en vivo
  (la UI de TV ya agrupa proveedores de plugin: «YouTube · Live»).
- Sin EPG: el «ahora» es el título del directo. Refresco con caché (5 min).

## v2 (siguiente agente, NO este) — tráilers en la ficha
- TMDB ya dice qué tráiler de YouTube tiene cada título
  (`/movie/{id}?append_to_response=videos`, keys de YouTube). El core (repo
  video-assistant) añadirá «Ver tráiler» en las fichas a pantalla completa
  reproduciendo vía ESTE plugin (`resolve("yt:<key>")`). Queda como contrato
  entre carriles: el ref `yt:<video_id>` es la interfaz estable.
  (Cierra el TODO «Tráilers en la ficha».)

## Calidad y pruebas
- Tests con yt-dlp mockeado (search/resolve/live-flat), ref opaco, headers que
  viajan, caché de resolución.
- Verificación en vivo contra el servidor del owner (:8099, env
  /tmp/opencode/vass-env.txt): instalar desde el catálogo local, buscar
  «tráiler Dune», reproducir en el navegador (el reproductor web traga el URL
  con headers), y un canal de 24/7 conocido (p. ej. Lofi Girl) como live.
- Bump del catálogo + README del paquete (qué configura, qué no promete:
  YouTube puede cambiar y yt-dlp se actualiza; documentar el upgrade de dep).

## Límites asumidos
- Uso personal/doméstico; sin descarga, sin DRM, sin cuentas.
- Si YouTube endurece la extracción, la respuesta es actualizar yt-dlp
  (documentado), no pelear con el core.
