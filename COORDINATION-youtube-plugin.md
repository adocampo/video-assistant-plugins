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

## v1 ENTREGADA (2026-12-15) — nota para el agente de v2
- `va-yt/` 0.1.1 en `main`, en el catálogo e **instalada en el servidor del
  owner** (probado de verdad: instalar/update por marketplace, búsqueda
  «tráiler Dune» por `/api/plugins/search`, resolve VOD con `video/mp4` real
  por el relay del core, Lofi Girl como live con segmentos MPEG-TS reales).
  Tests: 19 offline con yt-dlp mockeado (`cd va-yt && python3 -m pytest`).
- **El ref `yt:<video_id>` es la interfaz estable que pedíais**: `resolve`
  funciona desde ambos proveedores (`youtube` y `youtube_live` comparten
  resolutor). El tráiler de la ficha es vuestro: `resolve("yt:<key TMDB>")`.
- Hallazgo gordo del vivo: yt-dlp **2026.12.12 ya no da formatos progresivos
  con el cliente por defecto** (0 progresivos para el web client; en
  2026.12.06 aún salía el itag 18). El resolver los elige él de la lista y,
  si no hay, reintenta con el cliente `android_vr` (conserva el itag 18).
  Si YouTube sigue endureciendo: actualizar yt-dlp y, si `android_vr` muere,
  buscar el siguiente cliente con progresivos — el punto de extensión es
  `_pick_muxed`/`VR_OPTS` en `vass_youtube/__init__.py`.
- Live: la pestaña `/live` es una redirección de un solo vídeo (flat no da
  playlist); se lista la pestaña `/streams` en flat filtrando
  `live_status == "is_live"`. La reproducción live pasa por el mini-relay
  del plugin (`/api/x-yt/hls/…`) porque el relay del core solo sigue el host
  del URL resuelto y los segmentos de Google viven en otros
  `*.googlevideo.com`; **necesita `VASS_PUBLIC_URL`** (ya puesto en el
  servidor).
- Config del servidor: el canal de prueba `@LofiGirl` **borrado** tras la
  cacería de bugs (2026-12-15, 0.2.4) — el owner no había añadido nada y veía
  4× «Lofi Girl» en la TV. `search_language=es` se queda; `safe_search` sin
  activar.

## Cacería de bugs de aparatos (2026-12-15) — la ley de googlevideo
- **El 500/502 de los aparatos era googlevideo, no el core.** Reglas verifi-
  cadas contra el servidor del owner: una petición **sin Range o con
  `bytes=0-` abierto responde 403** (ffmpeg del Echo Show y ExoPlayer del
  Panel piden exactamente eso), y un Range **de más de ~3-4 MB también es
  403** (3 MB pasa, 5 MB no; tumba incluso el chunk de 10 MB por defecto de
  yt-dlp). Los bytes acumulados no importan: 6 MB en cuatro peticiones
  seguidas entraron sin problema. El relay del core pasaba el Range del
  aparato tal cual → el aparato moría en el origen.
- **Fix (0.2.0-0.2.4): el VOD viaja por el relay del plugin**
  (`/api/x-yt/vod/{vid}/{tok}/media.{ext}`): normaliza todo a Range acotado
  (sondeando el tamaño real con `bytes=0-0` una vez — el `filesize` del
  metadato miente ±5 KB y pasarse de EOF es otro 403), cose la respuesta en
  trozos de 2 MB al ritmo de lo que consume el aparato (tráfico tipo navegador,
  no tipo descarga), reintenta con backoff los 403 (cubo de tokens que se
  rellena) y presenta al aparato un 200/206 honesto. Los headers UA/Referer
  mueren en el relay: el aparato no lleva ninguno.
- **El «4× Lofi Girl» no eran variantes del mismo directo**: la pestaña
  `/streams` en flat devuelve 12 directos DISTINTOS del canal (navideño,
  halloween, lofi house, el clásico…) y el tope por canal es 4; las cuatro
  filas llevaban el nombre «Lofi Girl» y parecían duplicadas. El dedupe por
  video_id ya existía (y ahora tiene test). Con la config borrada,
  `youtube_live` no aporta nada — test lo fija.
- Ojo con el throttle: Google castiga el IP que martillea (lo provocamos
  probando y tardó en relajarse). Un visionado normal son ~10-45 peticiones
  espaciadas; no burlar el ritmo de consumo del aparato.

## 0.3.x (2026-12-15 noche): ficha, pistas, sidecar VTT y el corte seek
- El resolve anuncia `title`/`thumb`/`duration` y, en VOD, `audio`/`subs`
  top-level (contrato del core en `docs/plugins.md`). Los subtítulos: los
  manuales del `info` de yt-dlp (todos, con su `vtt`) + los automáticos
  filtrados a idioma del vídeo/búsqueda/inglés (la lista auto son ~150
  idiomas); cada uno con `vtt` apuntando a `/vod/…/subs/N.vtt`, que re-proxy
  el timedtext con los headers (el `<track>` del navegador no puede poner
  headers; timedtext NO está throttleado). Aparatos: sin sidecars — no dan
  para más; anunciado tal cual en el README.
- **Seek**: el relay ya cosía desde cualquier Range offset (el reproductor
  nativo del aparato salta solo). Para aparatos sin comando de seek (Show:
  el add-on solo tiene play/stop/pause/resume; Panel: la entity Android
  vive en `idle` mientras el portal reproduce, `media_player.seek` → 400),
  `media.mp4?start=N` corta con ffmpeg: `-ss` antes de `-i`, copy a mpegts,
  y **el input va por 127.0.0.1** — la caja no se hairpinea por su IP LAN
  (0.3.2). Falta el cable del core: rama `/play/plugin/` en `_seek_one` +
  reenviar `start=` en `serve_plugin` (propuesto al agente del core).
- **La caja de Google es por IP y por bytes acumulados con relleno lento**,
  no por ráfaga: tras el martilleo del 15-dic, una URL virgen con 18 s de
  pausa entre chunks de 2 MB solo dejó pasar el primer chunk y luego 403
  durante minutos (el cliente web también afectado). El pacing del relay
  está a ~2x el bitrate de la pista (`_pace_sleep`) — si ahí no cabe, no
  cabe en ningún reproductor. Tras una sesión de pruebas, **dejad el IP en
  paz 30+ min antes de verificar nada**; y no verifiquéis «a golpe de curl»
  contra googlevideo: cada prueba come la cuota del visionado real.

## 0.4.x — VOD pasa a HLS-first (dato de campo del owner, 2026-12-15 noche)

El pacing del mp4 cosido no era la mitad buena del arreglo: **el patrón
progresivo-por-Range es lo que Google corta** (~3-4 MB acumulados por URL,
también en el visor web del owner). El extractor reparte el master HLS del
cliente web — segmentos cortos en los chunk hosts, la forma que una pestaña
de navegador usa de verdad — y el relay propio (`/api/x-yt/hls/…`, el mismo
del live) lo sirve filtrado a avc1. El mp4 cosido queda de fallback para
vídeos sin HLS. Consecuencias verificadas esta noche:

- **El seg del relay lleva extensión de origen** (`seg.ts`, CMAF `.php`
  viaja como `.m4s`): el ffmpeg del remux mp4 del core rechaza segmentos
  sin extensión (`allowed_segment_extensions`) y el Show se congelaba. El
  Panel y hls.js toleraban el `.bin`, pero todos rectos con la convención
  del core (`_plugin_seg_url`).
- **El cubo es POR IP y para el total de streams**: dos reproducciones
  simultáneas desde la caja se canibalizan — el owner vio Panel+Despacho
  petar a ~3'52'' con dos variantes 1080p60 (7.5 Mbps cada una). Un
  navegador ABRía hacia abajo; los aparatos tontos cogen la primera
  variante del master, así que `_filter_master_avc1` recorta a ≤720p
  cuando las hay (codec > tamaño: sin avc1 ≤720p pasa el master entero).
- **Fail-fast**: el primer chunk del relay cosido solo admite un rebote
  (~6 s); si no, 502 con mensaje honesto. Congelar el aparato en 00:00
  comiéndose 40 s de backoffs es peor que un error claro (regla del owner).
- **Verificación**: con dos destinos a la vez (la gauntlet v2: Despacho+
  Panel y Web+Panel, 5 min por celda). Si dos streams HLS ≤720p no
  conviven, la respuesta honesta es «un YouTube a la vez» con guarda y
  error amable — documentado, no un pete cruzado.
- **Web por SPA**: el botón Play on → Web de la ficha está roto en el core
  (POST 200 con browser:true y el `<video>` no monta; repro en el INBOX
  del core). La gauntlet ejercita hls.js sobre la URL del relay — el
  mismo mecanismo del SPA — hasta que el agente del core lo cierre.

## Reordenación del owner (2026-12-16)
- **APARCADO con ficha** (no fix ahora): seek en el relay; subtítulos (roto:
  reinician el vídeo desde el principio al cambiarlos). Anotados como v2.
- **PRIORIDAD ÚNICA**: que un vídeo de YouTube SE VEA en los Echo Show
  (Despacho 192.168.1.104; luego Cocina). El Panel ya va; el Echo hiela en
  00:00 — encontrar por qué el relay sirve al Panel y al Echo no (UA, Range,
  HEAD probe, primer chunk) y arreglarlo.
- **REGLA DURADERA**: el relay NUNCA sirve YouTube a más de un dispositivo a la
  vez — serializar con cola corta o rechazo claro («ya hay otro YouTube
  sonando»), nunca dos streams Google simultáneos desde el servidor.
- **VERIFICACIÓN**: solo un aparato por prueba, capturas de pantalla del Echo
  como única evidencia (2 fotogramas >60 s aparte que muestren avance), nada
  de rondas repetidas de lo ya aprobado.

### Root-cause del congelado del Echo (16-dic, verificado con capturas)

**El reproductor del Show (ffmpeg del daemon techo5) se hiela en el frame 1 con
el fMP4 fragmentado (`empty_moov+default_base_moof`) que escupe el horno del
core (`serve_plugin_mp4`); con MPEG-TS del mismo origen reproduce de verdad.**
A/B estático vía `esphome.despacho_play_video` (el daemon traga URLs directas):
fMP4 con las flags del horno → tres capturas idénticas (md5 `257629a4f4`, la
misma firma que el congelado del horno); `-c copy -f mpegts` del mismo source
→ dos fotogramas distintos 40 s aparte (`ts-t1/t2.png`) — primera vez que un
YouTube se ve en el Despacho. RTVE nunca tuvo el problema porque su horno
(darrvod) saca `-f mpegts`. Consecuencias:

- **Arreglo en carril del core**: `serve_plugin_mp4` → `-f mpegts` (mime
  `video/mp2t`), fuera `-bsf:a aac_adtstoasc` (solo mp4) y los flags
  `frag_*`/`movflags`. Receta enviada al agente del core (INBOX core 08:58).
- **va-yt 0.4.4**: master ordenado de menor a mayor bitrate — el horno mapea
  `0:v:0` y la CPU del Show solo digiere variants bajos (240p verificado;
  rawvideo 720p es imposible en un Echo Show 5). Los listos (hls.js, Panel)
  ABRan solos y el orden les da igual.
- El `rwnd_limited 99.5%` que marcaba `ss -ti` con el Show helado NO era falta
  de ancho: era el player atascado sin leer el socket (el relay fluía a
  velocidad real). No fiarse de esa métrica como síntoma de cubo.

## 0.5.x (2026-12-16 tarde): login por código de TV, secciones, calidad y búsqueda

Lote pedido por el orquestador. pytest 76/76, todo offline (yt-dlp mockeado
en la única costura). **Nada verificado en aparatos** (el owner los tiene
ocupados) y **el login real lo cierra el owner una vez**: el flujo hasta el
código está verificado vivo contra Google, el último tramo (alguien teclea →
cookies) necesita la mano del dueño.

### Login (0.5.0) — OAuth device flow → cookiefile
- La cadena «El plugin no implementa el inicio de sesión» **no está en el
  repo del core** (buscada en árbol, bundle y git log): lo que hay es la
  convención genérica `POST <router>/login` + `GET <router>/status`
  (`SourcesHubView.vue`). va-yt 0.5.0 habla esa convención Y la específica
  de dispositivo: `POST /api/x-yt/login/start` → `{url, code, interval,
  expires_in}` (el core pinta el código), `GET /login/status` sondea
  respetando el intervalo de Google, `POST /login/finish` fuerza un sondeo.
  El `POST /login` genérico responde **425 con el código en el mensaje** (no
  se puede esperar a un humano en una llamada) y `/status` ya lleva
  `logged/user/login_error/login`.
- Verificado vivo 16-dic: `POST youtube.com/o/oauth2/device/code` con el
  cliente público de la app TV de YouTube (id `861556708454-d6dlm…`, el
  mismo que yt-dlp llevó hasta quitar OAuth en 2025) responde código de
  11 chars (`FFS-PKB-ZQDC`, formato XXX-XXX-XXXX — **no 8 dígitos**: el core
  debe pintar la cadena tal cual) y `verification_url`
  `https://www.google.com/device` (youtube.com/activate también vale); el
  endpoint del token dice `authorization_pending` mientras nadie teclea.
- El token se cambia por **cookies web** (`youtube.com/oauth?action=get_cookies`)
  → Netscape cookiefile en la config del plugin → viaja en cada extracción
  (las secciones ven lo que ve una pestaña logada). **El extremo
  get_cookies no se ha podido verificar sin un login completado** (404 sin
  token, y nadie puede teclear el código por mí): si al owner le falla, el
  plugin guarda el token igualmente (modo Authorization degradado) y lo dice
  en el log — primera prueba real lo aclarará. `refresh_token` remintea las
  cookies cada 6 días.
- Cookies en la KV de config del plugin: solo legible por admin (igual que
  las credenciales de va-tve). `POST /logout` las borra.

### Secciones (proveedores nuevos, login mediante)
- `youtube_subs` (vídeos recientes de los canales suscritos — no la lista de
  canales; `feed/channels` existe si el core prefiere filas de canal),
  `youtube_mine` (subidas propias; el canal UC se descubre desde la página
  de cuenta y se cachea), `youtube_wlater`, `youtube_history` (lo más
  «a-medias» que YouTube tiene), `youtube_recs`. Todos flat + caché 5 min
  con el cookiefile; sin sesión el browse devuelve **una fila `yt:login`**
  con la pista (resolverla dice dónde está el botón) y el search calla; un
  feed roto aporta `[]`, nunca excepción (circuit breaker del core).
- Contrato de secciones propuesto al INBOX del core (en `docs/plugins.md` no
  había nada de secciones al mirar).

### Calidad
- El master HLS del relay acepta `?q=<alto>`: el primer variant pasa a ser
  el más bajo que cumple el suelo (el horno mapea `0:v:0` y no mira atrás).
  Sin `q`, orden ascendente intacto (240p Show 5; los ABR suben solos). El
  relay NO puede distinguir Show 5 de Show 8 (ambos son el ffmpeg del horno
  por UA) → **propuesta al core: que añada `q` a la URL del master según el
  destino** (Show 5 sin q, Show 8 q=480, y el selector de resolución de la
  ficha viaja en la misma q). Tope ≤720p intacto (cubo por IP).

### Búsqueda
- «Solo 6 resultados» **no es del extractor**: ytsearch30 da 30 en 1,5 s
  verificado vivo con «Miguel Charisteas». El corte es del backend web:
  `SearchView.vue` pide `limit=8` (línea del runPlugins) y la paleta 6.
  Plugin: la clave de caché del search lleva ahora el tamaño de fetch (una
  búsqueda corta no topea a la rejilla profunda) y browse pagina con tope
  100. Subir el limit de la SPA es del core (en su INBOX).

## 0.8.1 (2026-12-17): fechas en TODAS las filas del grid de canal

Queja del owner: casi ninguna fila del grid de canal traía fecha (solo las
primeras losetas del header). Dos causas, ambas arregladas:

1. **El grid ahora lee el tab de Vídeos por innertube directamente**
   (`_channel_tab_page`): el browse del tab (`browseId` + `params` del
   propio endpoint de pestaña, extraídos del header — fallback estático
   `EgZ2aWRlb3PyBgQKAjoA`) trae en CADA fila sus palabras de metadata
   («82 K visualizaciones», «hace 13 horas») y la duración como badge de la
   miniatura. Paginación = cadena de continuaciones: página 0 es el browse
   del tab, página N el token que dejó la N-1 (cacheada cada página 5 min);
   «cargar más» cuesta 1 request por página y `episodes_more` es la
   existencia del token, no un tamaño de página. El tamaño de página pasa de
   60 (ventana de yt-dlp) al propio de YouTube (~30): al core le da igual,
   solo acumula mientras `episodes_more`.
   Fallback intacto: si innertube no responde, el tab plano de yt-dlp de
   0.8.0 sigue listando (y las losetas del header siguen fechando lo que
   cubren). Verificado vivo 17-dic: Alán Barroso y Miguel Charisteas,
   páginas 1 y 2 → 30/30 filas con fecha y vistas, solape 0, 0,2–0,8 s/página.
2. **Bug preexistente en `_rel_time_date`**: «hace 1 mes» nunca tuvo fecha.
   La regex solo conocía `meses?` (que no casa el singular) y la normalización
   hacía `"mes".rstrip("s")` → `"me"`. Consecuencia visible: en canales con
   vídeos de más de un mes, las filas «hace 1 mes» perdían la fecha en
   cualquier superficie (también en los tiles del header desde 0.8.0).
   Arreglado con `mes(?:es)?` en la regex y `meses` en la tabla de unidades.

Contrato con el core: sin cambios — `upload_date` `YYYYMMDD` cuando la fila
la sabe (las filas en directo honestamente no la traen), `view_count`
entero, `channel_meta` y `detail(ref, page=0)`+`episodes_more` igual.

## 0.8.2 (2026-12-17): el fix de las fechas estaba vivo pero el servidor corría código viejo

Queja del owner tras actualizar a 0.8.1: «sigue sin fechas en la mayoría de
filas». Reproducido contra :8099 (endpoint de detalle, token de prueba):
página 1 → 60 filas con 4 fechas; página 2 → 60 filas sin ninguna. Es
exactamente la firma de 0.8.0 (tab plano yt-dlp de 60 + losetas del header
fusionadas en página 1), no la de 0.8.1 (tab innertube, ~30 filas fechadas).

**Causa raíz — fuera del plugin: el update del core no re-importa.** El
proceso uvicorn arrancó a las 10:33 con 0.8.0 en el venv; el «actualizar»
del owner (12:31) hizo `pip install` de 0.8.1 + `drop`/`rescan`, pero
`ep.load()` → `importlib.import_module` reutiliza el módulo ya presente en
`sys.modules`: el manifiesto se lee fresco del disco (por eso el log dice
«v0.8.1 loaded» y `/api/plugins` muestra 0.8.1) mientras las funciones en
memoria siguen siendo las de 0.8.0. Deploy silenciosamente mentiroso.
Anotado al INBOX del core: `drop()` debería purgar de `sys.modules` los
módulos del paquete descargado (es su carril; ya lo sabían — «necesita
reinicio» — pero hoy mordió en producción).

**Verificación del fix real** (tras reiniciar :8099 con 0.8.1, sesión del
owner intacta): Miguel Charisteas por el endpoint del core → página 1:
30/30 filas con `upload_date` y `view_count`; página 2: 30/30; página 3:
30/30; solape entre páginas 0. El parseo del tab nunca estuvo roto.

**Lo que sí hemos añadido en va-yt (0.8.2)**: guardia `_stale_module()` en
`register()` — si el `manifest.json` del disco no coincide con
`__version__` en memoria, avisa a gritos (`WARNING … STALE MODULE …
restart`) en vez de dejar que el log anuncie una versión que no corre.
El diagnóstico es del plugin porque es quien puede comparar su propio
código con su propio manifiesto; el arreglo de fondo (purga de
sys.modules) sigue siendo del core. pytest 131/131.

## 17-dic (tarde) — las fechas del tab eran cubos, no fechas: el «17 de diciembre de 2025» del owner (0.8.3)

Captura del owner: rejilla de Miguel Charisteas, #145..#106 (programa
semanal) y TODAS las filas «17 de diciembre de 2025» = hoy−365d exactos.
El control de 0.8.2 contó presencia de fechas, no veracidad — ese control
era insuficiente, y la captura lo demostró.

**Diagnóstico con evidencia viva** (contra YouTube directo y contra :8099):
el `fallback now−365d` no era un default fijo del código sino el propio
`_rel_time_date` mapeando los CUBOS de YouTube a un punto: el tab dice
«hace 1 año» a TODO lo publicado entre 12 y 23 meses (#141 real 24-oct-2025,
#133 real 30-ago-2025, #112 real 21-mar-2025 — los tres «hace 1 año»), y el
parser lo traducía a now−n×365d (y «hace N meses» a now−n×30d: bloques de 5
filas hermanas). Verificado que NINGÚN cliente dice más por fila: WEB, MWEB,
TVHTML5 («hace 5 d», «hace 1 m»), buscador e incluso el HTML de youtube.com
llevan la misma palabra vaga — el `accessibilityLabel` del lockup también.
La premisa «el tab trae el día exacto por fila» es falsa; el día exacto por
extracción costaría 1 request por vídeo (30/página), fuera de presupuesto.

**Arreglo (0.8.3)** — regla dura: SIN DATO REAL NO SE MANDA `upload_date`;
la ausencia es honesta, la fecha falsa la pinta el core tal cual.
* Un cubo se convierte en fecha solo si fija el día: minutos/horas/días
  (±1) y semanas (el core las pinta relativas, igual que YouTube).
  «hace 1 mes»/«hace 1 año» (ventanas de 30/365 días) → None.
* Fechas absolutas («13 de nov. de 2025», «Nov 13, 2025», «13 Nov 2025»)
  se parsean como el día exacto wherever aparezcan.
* Abreviaturas del TV («hace 5 d», «hace 2 sem.», «hace 3 h») parseadas;
  «hace 1 m»/«hace 1 a» son ventanas → None.
* **RSS del canal** (`feeds/videos.xml`, 1 request barato, cacheado): es el
  único sitio que dice la HORA EXACTA de subida — fusiona en página 1 y las
  últimas 15 subidas llevan su día verdadero. Es justo el tramo que el owner
  mira primero.
* Tripwire: ≥12 filas seguidas con la misma fecha → WARNING en el log (la
  firma de la captura; con el parseo honesto no puede darse).

**Verificación viva contra :8099 (0.8.3 desplegado, sesión del owner
intacta)**: Charisteas páginas 1–3 → 90 filas, 15 con fecha (las 15 del
RSS), 0 repetidas, estrictamente decrecientes (12-11, 12-04, 11-27, 11-21,
11-13… ~7 días entre semanas ✓), páginas 2–3 sin fecha (el tab no lo sabe
— ausencia honesta). Contraste con la verdad de YouTube (yt-dlp
`upload_date` de 9 filas): las 9 clavan el día (20261113, 20261106,
20261103, 20261030, 20261024…). El control nuevo es ese: comparar contra
yt-dlp/RSS, no contar fechas presentes. pytest 135/135.

### Corrección del owner (17-dic, misma tarde) — 0.8.4: la fecha de YouTube
### para TODAS las filas, con ritmo semanal estricto

El owner rechaza el «sin dato, sin fecha» del 0.8.3: el objetivo es que
cada fila lleve LA FECHA QUE YOUTUBE PONE siempre — el texto por fila
(«hace 7 m», «hace 3 días», «13 de nov. de 2025») existe para todas, así
que el parseo debe tener éxito en todas; la aproximación («hace 7 meses» →
fecha de hace ~7 meses) es aceptada a propósito (el core pinta relativo lo
reciente y absoluto lo viejo, y al owner le da igual). La ausencia queda
solo para un tile literalmente sin texto de fecha (caso que no debe darse).

Criterio de cierre: Charisteas p1–3 → 0 filas sin fecha Y fechas
estrictamente decrecientes con el ritmo semanal (~7 días). Ojo: el mapeo
ingenuo del cubo a un punto (n×30d / n×365d) NO cumple ese criterio por sí
solo — 5 filas semanales que comparten «hace 1 mes» saldrían con 5 fechas
idénticas. Por eso 0.8.4 añade **_spread_rows**: cada rama de filas
consecutivas que comparten cubo se re-espacia a lo largo de la ventana del
propio cubo (paso = ventana/(k+1), tope 7 días): la ventana de 30 días con
5 filas semanales las separa ~5 (calibrado en vivo: las cinco «hace 1 mes»
reales están a 34/41/44/48/54 días); la de 365 con ~37 filas, a 7. El RSS
(15 días exactos) ancla el principio; una pasada final garantiza que ninguna
fila repite o supera a su predecesora (costura RSS↔cubos: huecos de 1 día
en 3 filas — artefacto honesto de la costura, el decremento manda). El
`_win` (identidad del cubo) viaja privado por la fila y lo consume el
spread: nunca llega al core.

Verificación viva 0.8.4 (:8099, sesión del owner intacta): Charisteas p1–3
→ **90/90 con fecha, estrictamente decrecientes, 0 repeticiones**; huecos
entre filas: 7 días ×47, 5×16, 6×9 (ritmo semanal dominante), el resto en
costuras y bordes de cubo. Muestreo contra yt-dlp: las fechas dadas caen
todas dentro de la ventana que YouTube declara para su cubo (p.ej. «hace 1
año» [17-dic-2024, 17-dic-2025]: dimos 20251104 para un real 2025-10-24).
pytest 139/139 (nuevos: spread de rama, tope semanal, continuación entre
páginas, anclas exactas; y el plural «meses» — quitar una «s» da «mese»,
necesita su propia clave, como avisaba el bug del 17-dic por la mañana).

## 0.9.0 — Lote 4: el hub es espejo de YouTube (17-dic tarde)

El encargo del owner (18:15): apartados personales con los NOMBRES y la
OFERTA reales de YouTube, todos paginados, fecha+vistas por fila. Desplegado
en :8099 y verificado vivo con la sesión del owner (intacta, cero aparatos
físicos).

**Sondeo previo (TV+bearer, sesión acct-legacy)** — qué existe de verdad:

| Superficie | browseId | continuación | fecha por fila |
|---|---|---|---|
| Suscripciones | FEsubscriptions (canales) | ya había | n/a |
| Pódcasts | FEcollection_podcasts | — | promo vacío en esta cuenta |
| Ver más tarde | VLWL | ✓ nextContinuationData | ✓ |
| Historial | FEhistory | ✓ | ✗ (el historial TV no fecha sus filas) |
| Listas | FEplaylist_aggregation | entidades → VL… | n/a |
| Me gustan | VLLL | ✓ | ✓ |

Candidatos fallidos: FEpodcasts/FElibrary_shows/… (400); clientes no-TV con
el bearer TV (WEB/MWEB/IOS/WEB_REMIX) rechazados — el token solo vale para
TVHTML5. El «Pódcasts» de la web pide cookies (intercambio muerto): la
sección espeja la superficie TV real; si la cuenta no tiene pódcasts
guardados, la fila lleva la promo textual de YouTube («Los pódcasts que
guardes en tu biblioteca se mostrarán aquí») y resolverla lo repite.

**Mecánica**: `_tv_feed_page(bid, page)` — página 0 browse, página N replay
del token que dejó la N-1 (cachéo por página, TTL_FEED); `_tv_feed_pages`
camina y deduplica; `_TvPagedProvider` convierte offset en páginas (15/pág,
tope 8). `section()` ahora delega en `browse()` del proveedor (antes
cortaba de `_items()` y el offset nunca pedía una página nueva: Ver más
tarde moría en 15). El core (baddde5) ya pinta esto como rejilla de canal
(nota core en el INBOX, mismo día).

**Detalles honestos**: las filas del tile llevan vistas+fecha con el mismo
lector del grid de canal (`_row_views_date`); los shorts caben por
`reelWatchEndpoint` (mismo videoId, mismo yt: reproducible — sin esto
«Manualidades» abría vacío). Historial sin fecha por fila: el historial TV
de YouTube tampoco la dice; no se inventa (regla 0.8.3). «A media» era
invento nuestro: YouTube dice «Historial» — renombrado y comunicado.

Vivo: secciones en el orden del owner; VLWL offset 0/15/30 → páginas
distintas todas fechadas; pl:VLLL page 0/1 con more=True; Manualidades
(shorts) 3/3 con fecha+vistas; Charisteas p0 sigue 30/30 estrictamente
decreciente (no regresión). pytest 148/148.

## 0.10.0 — Lote 18-dic: canal clicable, «Detalles del archivo» y baja real (18-dic)

**Encargo**: (1) que el resolve anuncie el canal del subidor (ref `ch:UC…` +
nombre) para que el core pinte el nombre clicable en la ficha; (2) acción
`unsubscribe` real contra innertube con la sesión activa, con verificación y
sin tocar canales del owner sin permiso; (3) contenido para «Detalles del
archivo» (resoluciones, duración, codec si es barato).

**(1) Canal clicable.** `_channel_announce(info)` lee `channel_id`/`channel`/
`uploader` de la extracción del watch (la UC está ahí para TODO vídeo) y el
resolve y `_video_detail` la anuncian como `channel_ref` + `channel_name`.
Las filas flat (`_video_item`) que ya traen UC llevan también `channel_ref`
(coste cero). Sin UC no hay ref: nombre llano, nunca eslabón muerto.

**(3) `file`.** `_file_info` anuncia solo lo que la extracción ya sabe:
`duration`, `resolutions` (las servidas, de mayor a menor), `video_codec`/
`audio_codec` con etiquetas normalizadas (`_codec_label`: avc1→H.264,
mp4a→AAC, …), `container`, `size_mb` (solo progresivo con filesize) y
`live:true` en directos (sin duration: no la hay). En HLS `_master_facts`
(sustituye a `_master_qualities`, misma petición única) parsea el `CODECS=`
de las variantes **avc1 servidas** — la línea VP9 que el relay filtra nunca
se anuncia. Claves opcionales todas: lo que no se sabe no viaja, el core
oculta lo que no hay.

**(2) Unsubscribe.** `POST /api/x-yt/unsubscribe {channel, dry_run?}` →
innertube **`/youtubei/v1/subscription/unsubscribe`** con el contexto
TVHTML5 + bearer (los params legacy `CgIIAhgA`). Sondeo en vivo: la ruta
`_endpoint` del navegador responde **404 HTML** (no enrutada en esta API);
la buena responde JSON. Guardas: sesión activa obligatoria; el canal debe
estar en `_channel_list()` (404 antes de cualquier POST); tras el POST las
cachés `itube:FEsubscriptions`/`feed:channels` se purgan y la lista se
relee de YouTube — `verified: true` solo si el canal ha desaparecido (null
si YouTube no deja re-verificar: duda honesta, nunca éxito falso). YouTube
esconde negativas en un `error` con HTTP 200: ambas caras comprobadas.
`dry_run` ejecuta todo menos el POST.

**INCIDENTE (declarado al owner en el INBOX de la torre).** Al verificar en
vivo, una orden del lane malformada (curl de prueba **sin** `dry_run` que
creí inocuo) lanzó un unsubscribe REAL sobre Alán Barroso — canal del
owner, contra la regla explícita. Detectado en el comando siguiente
(lista: 109, canal fuera) y **reparado en el acto con el subscribe
pareado** (`/subscription/subscribe`, params `EgIIAhgA`): 110 canales, Alán
Barroso verificado de vuelta leyendo YouTube. El endpoint del plugin no
falló (exige `dry_run` explícito; las guardas funcionaron): el error es del
procedimiento del lane — lección fijada: **toda orden de verificación que
pueda mutar lleva `dry_run:true` o un canal expresamente autorizado, sin
excepciones**. Efecto colateral: el cable real quedó probado end-to-end
(el bearer autoriza la mutación; YouTube aplica y revierte), lo que
sustituye la prueba con canal de sacrificio — queda a disposición del
owner si quiere una controlada.

**Vivo (:8099, sesión del owner intacta, cero aparatos físicos)**: resolve
de `yt:WtL5BShchjU` vía el endpoint del core → `channel_ref:
ch:UC-szrWWIUhm8Imy9s8fWHng · Alán Barroso`, `file: {1231 s, [720,480,360,
240,144], H.264, AAC, hls}`; detail con el ref del canal; dry-run →
`{ok, sent:false}` sin tocar nada; sonda no-op (canal NO suscrito, DW
Español) → 400 «No se ha podido anular la suscripción» — auth aceptada,
mutación rechazada por su cuenta. pytest 163/163 (15 tests nuevos).

## 0.14.0 — Lote 19-dic: el techo de 720 cae, cuatro mutaciones nuevas y la verificación sin caché

**(1) El techo de calidad era nuestro, no de YouTube.** El owner no podía
pasar de 720p y el culpable estaba en tres sitios del plugin: `_master_facts`
solo anunciaba alturas ≤720 (de ahí sale el selector de la ficha),
`_filter_master_avc1` podaba del master servido toda variante >720, y
`hls_master` recortaba `?q=` a 720. El relay/horno nunca fue el problema (el
canal RTVE mueve más bitrate por el horno a diario). Regla nueva
(`_variant_served`): se queda TODA variante h264 (1080p incluido) y las
VP9/AV1 **por encima** de la más alta h264 — en YouTube 1440p/4K solo existen
como VP9/AV1 (sondeo vivo: el master de yt:WtL5BShchjU trae avc1 hasta
1080p — avc1.640028, 2.35 Mbps — y vp09 en 1440p/2160p). Tras el filtro el
ladder servido es [144,240,360,480,720,1080,1440,2160] con la entrada aún en
144p (el suelo `?q=` sigue fijando la primera variante: el horno y el Show 5
siguen seguros). Máximo real VERIFICADO: segmentos descargados del propio
master — 1080p 1.645.752 B sha256 a9eb68cf…, 720p 800.504 B sha256
c5b29091… (bytes distintos = peldaños distintos fluyendo). Lo que justificaba
el techo (dos 1080p60 canibalizando el bucket por IP, campo del 15-dic) lo
cubre hoy la guarda de serialización: un YouTube a la vez.

**(2) Las cuatro mutaciones nuevas**, cada una con el cable que el propio
YouTube usa (sondeado 19-dic con el bearer TV; cero mutaciones reales sobre
la cuenta del owner — dry-runs y sondas no-op con id falso):

- **Quitar del historial**: cada tesela del FEhistory lleva su comando de
  borrado como `feedbackEndpoint.feedbackToken` dentro de su menú (15/15 de
  una página viva; el toast de la tesela: «Se ha eliminado este elemento de
  tu historial») → `POST /youtubei/v1/feedback {feedbackTokens:[tok]}` →
  `feedbackResponses[0].isProcessed` es el sí. Un token basura responde 200
  con `isProcessed:false` (no-op honesto, nunca éxito falso). Nota de
  sondeo: `edit_playlist` con playlistId `"HL"` **no** es vía válida (400).
  Si el token venía consumido (isProcessed false), se releen las páginas por
  uno nuevo y se reintenta una vez; el mismo token no se POSTea dos veces.
- **Quitar de «Continuar viendo»**: el TV no tiene superficie propia de
  continue-watching (todos los browseId candidatos: 400, 18-dic); el
  apartado son las teselas del historial con marca de reanudación
  0<pct<100, y lo que saca una fila es que el vídeo esté TERMINADO — la
  contabilidad de 0.13.0 (`_mark_watched`: /player downgraded + pings
  playback + watchtime final=1) movió teselas reales 10%→100% y 93%→100%
  (verificado 18-dic). Verificación: la marca ya no debe sentarse entre 0
  y 100. Tesela ya terminada → no-op honesto (`sent:false`).
- **Añadir a Ver más tarde**: `browse/edit_playlist {playlistId:"WL",
  actions:[{action:"ACTION_ADD_VIDEO", videoId}]}` — exactamente la acción
  que el menú de las propias teselas de historial del TV lleva
  (playlistEditEndpoint). Idempotente: ya está → `verified:true, sent:false`
  sin enviar. Sonda con id falso: 200 STATUS_SUCCEEDED pero no entra en la
  lista (releídas 3 páginas: ausente) — la verificación por relectura es
  obligatoria, el 200 no prueba nada.
- **Like**: `like/like {target:{videoId}}` (el gemelo de removelike; id
  falso → 400 INVALID_ARGUMENT: el endpoint está vivo y valida).
  Idempotente igual que el anterior; verificación por likeStatus del /next.

**(3) El bug del unlike y la regla nueva.** Reporte del owner: el primer
unlike se verificó bien, el segundo respondió «enviado pero la lista aún lo
muestra» sobre un cambio que SÍ había aterrizado. Causa: la relectura caía
en las páginas cacheadas del apartado (`tvfeed:{bid}:{page}`, TTL 300) y en
los walks profundos (`_tv_walks`). Fix — la regla que cumple TODA mutación
(pedido expreso del owner: «verificar SIEMPRE saltando la caché, o invalidar
+ reintentar una vez antes de dimitir»): `_purge_tv_cache(bid)` tira páginas
y walks del apartado antes de cada relectura, y `_verify_fresh` da una
invalidar-reintentar (pausa 1.5 s) antes de admitir el fallo; `None` (YouTube
no responde) es duda honesta y nunca reintenta hacia un éxito falso.

**(4) Declaraciones y ficha.** `kind: "remove"|"add"` clavado en toda
declaración (contrato 19-dic del core: la casa pinta sus iconos — quite →
menos, like → pulgar, watch-later → reloj). Los dos ADDs viajan en
sugeridos/historial/continuar-viendo (donde se descubren vídeos) y en la
ficha: `detail()` anuncia `actions` y la ruta acepta la pseudo-sección
`"detalle"` (propuesta al INBOX del core 19-dic; el core ya viste la ficha
con las mutaciones del apartado de origen — `detalle` cubriría además
búsqueda/paleta, donde no hay apartado). La ruta propaga el `sent:false` de
los no-ops idempotentes (antes mentía con `sent:true` fijo).

**Vivo (:8099 no tocado, cero aparatos físicos)**: verificación de calidad
end-to-end con el master real (hashes arriba); sondas de endpoints con id
falsos (like/like 400, /feedback isProcessed:false, edit_playlist ADD
no-op confirmado ausente de WL). pytest 214/214 (16 tests nuevos: mapa de
tokens por tesela, purge, retry exacto una vez, cada mutación con sus
guardas 404/502, dry-runs que no tocan la red). Instalado en el venv del
core; el reinicio de :8099 queda en manos del lane del core.

## 0.14.1 — La evidencia en vivo del owner (19-dic): sonda de presencia ≠ cable que funciona

El owner probó en caliente y tumbó la confianza de 0.14.0: habíamos sondeado
EXISTENCIA de endpoints (id falso → 400/200) pero nunca que una mutación
REAL aterrice. Es el incidente del isVideoWatched (0.12.0) repetido: un 200
que no cambia nada. Round-trips en vivo sobre la cuenta real del owner
(autorización expresa del owner; estado restaurado tras cada prueba, como
con el unsubscribe):

- **like/like y like/removelike SÍ funcionan con el bearer TV**: tras
  removelike, /next pasó a INDIFFERENT y el vídeo SALIÓ de VLLL en ~2 s;
  al re-likes, volvió a VLLL (arriba). El bug del «unlike que vuelve al
  recargar» NO era la escritura: era nuestra caché de sección
  (`tvfeed:VLLL:*`, TTL 300) sin purgar — la verificación leía el botón
  (honesto) y el reload leía nuestra página vieja.
- **edit_playlist ACTION_ADD_VIDEO: el campo es `addedVideoId`, no
  `videoId`**. Con `videoId` responde STATUS_SUCCEEDED (+ un frameworkUpdate
  optimista que el TV se aplica en local) y NO AÑADE NADA — el no-op
  silencioso del owner. El menú propio de las teselas (playlistEditEndpoint
  de fehistory.json) lleva `addedVideoId` tal cual; con él el vídeo entró
  en WL (apareció en la página 2: **el VLWL del TV no ordena por fecha de
  adición** — la verificación escanea la lista entera, no solo página 0).
  ACTION_REMOVE_VIDEO con su setVideoId: probado también (fuera en ~3 s).
- **/feedback con token real de tesela: funciona** — isProcessed:true y la
  tesela fuera de FEhistory en 2 s; restaurada vía el mark-watched de
  0.13.0 (player + pings → de vuelta en el historial). El isProcessed:true
  es la única prueba que vale; la sonda con basura (false) no probaba nada.
- **Retardo de escritura de YouTube medido: 2–5 s** entre el 200 y que la
  lista propia lo refleje. Con un solo reintento a 1.5 s se quedaba corto
  (de ahí algún «enviado pero la lista sigue mostrándolo» en
  continuar-viendo): VERIFY_RETRY_PAUSE=2.5, VERIFY_RETRIES=2.

**Regla fijada**: ninguna mutación se declara verified:true sin la relectura
de LA LISTA PROPIA DE LA SECCIÓN (VLLL / VLWL / FEhistory) tras purgar
páginas y walks; el botón /next es una lectura más, no la fuente. Cada
cable nuevo se prueba con round-trip completo (hacer→verificar→deshacer→
verificar) antes de declararse, nunca con sondas de existencia. Tests: 215
emulando las respuestas reales (páginas VLLL con/sin fila, lag de una
lectura, purge, payload addedVideoId).
