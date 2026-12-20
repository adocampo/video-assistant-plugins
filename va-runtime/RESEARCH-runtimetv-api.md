# Fase 0 — La API pública de Runtime TV (investigada en vivo, 20-dic-2026)

Todo lo de aquí está **verificado en vivo desde España (IP ES) el 20-12-2026**
con `curl` anónimo (sin cuenta). Cada endpoint lleva sus sondas. Runtime TV
(runtime.tv, «el TV gratis de Sony») no es un portal propio: la web es un
Drupal 8 que monta una app de la plataforma **Ottera** — la API es la de
Ottera con la config del cliente `run`. Evidencia cruda de la sesión:
`/tmp/opencode/runtime/` (config.json, live_all.json, epg5.json, player.js,
player_vod.js, cat_walk.json…).

## 0. Hosts

* `www.runtime.tv` → Drupal 8 (marketing + páginas SSR `/es/linear/…`,
  `/es/feature/…`, `/es/shows/…`). El HTML de cualquier página lleva en
  `codesBasePublic.options` la llave de la API: `version: 13`,
  `api: https://api-ott.runtime.tv` y **`cs_auth_token`** (token público del
  sitio, hoy `yhCZviqLb7pvesmf22YPBkGWzXp`).
* `api-ott.runtime.tv` → la API Ottera (todo lo de abajo).
* `stream.ads.ottera.tv` → entrega HLS **live** con SSAI (anuncios cosidos
  server-side por el ad-server de Ottera); segmentos `.ts` en
  `run-rc-es.otteravision.com`.
* `of5xi6lyjh.execute-api.us-west-2.amazonaws.com` → API Gateway que entrega
  el HLS **VOD** (envuelve un playManifest de Kaltura, partner 513551, con
  bumper y marcas de anuncio).
* `cdnapisec.kaltura.com` / `cfvod.kaltura.com` → CDN Kaltura (backbone del
  VOD; el plugin no lo pisa: usa la URL que devuelve el player endpoint).
* `img{1,2,3}.static-ottera.com` → carátulas del CMS de Ottera.

## 1. Forma de las llamadas (todas anónimas)

```
GET https://api-ott.runtime.tv/{accion}?version=13&platform=web&language=es&timestamp={epoch_s}&…
```

Cabeceras que la web manda desde la versión 13 (`lib.js: getRequestHeaders`):

```
ottera-cs-auth: yhCZviqLb7pvesmf22YPBkGWzXp     # el cs_auth_token de la página
ottera-referrer: runtime.tv
```

Sin `ottera-cs-auth` en cabecera (no en query) varias acciones responden
`401 {"code":401,"message":"Signature invalid"}` — p. ej. `getvideosegments`
y `embeddedVideoPlayer`. Con las dos cabeceras, todo lo de abajo responde
**sin login ni cookies**. El token es público (sale en el HTML de runtime.tv);
si el sitio lo rota, se relee de `codesBasePublic.options.cs_auth_token`.

`getconfiguration` y `getreferencedobjects` responden también sin cabeceras,
pero el plugin las manda siempre (una sola política).

## 2. Catálogo — `getreferencedobjects` (el paginado lo pone `max`/`start`)

`GET /getreferencedobjects?parent_id={id}&parent_type={collection|category|show}&max=N&start=S&order=…&image_format={widescreen|poster}`

Devuelve `{start_index, total_results, num_results, objects[]}` con `max`
aceptado hasta 1000 (una categoría entera de golpe). `order` admite
`position` (curado, estable), `mostpopular` y `random`; `alphabetical`,
`newest` y `oldest` NO existen (400 con motivo). Cada objeto es una ficha
completa: `name`, `year`, `short_description`/`long_description`,
`meta.{actors,directors,categories}` (listas `{id,name}`), `duration` (s),
`tv_rating`, `content_ratings` (multi-sistema con `rec_age_low`),
`allowed_countries` (geo), `url` (slug), `thumbnail_url` según
`image_format`, y para VOD `ad_breaks`/`has_ads`.

Los padres que importan (verificados 20-dic, mercado ES):

| Padre | Qué da |
|---|---|
| `collection:6423` («Canales en Directo») | 20 canales live + 1 nav-link (`type:news` «Guide», fuera) |
| `collection:6315` («Live Channels», sección EPG) | 20 canales live — casi los mismos: 6315 tiene «Runtime», 6423 tiene «Rebelde» → **unión = 21 canales** |
| `collection:797` («Las más vistas») | **1000 objetos: 933 pelis (`video_type:feature`) + 67 series (`type:show`)** — el catálogo VOD casi completo en un estante |
| `collection:799` («Series») | las 69 series enteras |
| `collection:11107` («Nuevo en Runtime») | 27 novedades |
| `category:{id}` | rejilla por género; las 19 categorías salen de `getobjects?object_type=category` (Drama 4, Comedia 5, Acción 3, Horror 6, Documental 7, Animación 462…); incluyen pelis, series Y episodios sueltos (Drama: 283 feature + 675 episode + 24 show) |
| `show:{id}` | los episodios de la serie (ver §4) |

El escaparate del plugin anda **los estantes de la home** (los `items` de
`sections[section=home]` de `getconfiguration`, todos `getreferencedobjects`
sobre `collection:{parent_id}`) con `order=position`, filtra por tipo
(feature→pelis, show→series), dedupa por ref y cachea la lista construida.
**Trampa medida:** los estantes que el portal configura con `order=random`
(p. ej. 13192) no son estables ni pidiendo `order=position` — la caché del
plugin (45 min) es la que clava el orden para las ventanas `[offset,
offset+limit)`. Con `order=position` los estantes curados (797, 11107…) sí
son byte a byte estables entre llamadas (verificado ×2).

## 3. Live — canales, EPG y stream

* **Canales**: unión de las dos colecciones de §2 (21). Cada canal es un
  `video` con `video_type:linear`, `linear_channel_id` (para el EPG), `logo`
  (PNG del canal), `short_description`, `allowed_countries`, `year`,
  `contentChannel`. El `id` del objeto (p. ej. Runtime Comedia = 5674) es el
  que abre el reproductor; el `linear_channel_id` (5673) es el que abre el
  EPG — **no son el mismo número**.
* **EPG ahora/después**: `GET /getvideosegments?parent_type=linear_channel&linear_channel_id={id}&max=36`
  → la parrilla desde el segmento en emisión (377 segmentos por canal;
  `segment_start_time`/`segment_end_time` epoch s, `name`,
  `short_description`, `video_id` del programa para catch-up). «Ahora» = el
  segmento con `start <= now < end`; «después» = el siguiente. Verificado en
  Runtime Comedia («El Genio Simón») y Pocoyó («Disfruta de la Navidad con
  Pocoyó»).
* **Stream live**: `GET /embeddedVideoPlayer?id={video_id}&object_type=video&device_type=desktop&content_page_url={url}&image_width=1280`
  responde **JavaScript** (se ejecuta como script, no es JSON) con el config
  del player Kaltura PlayKit. El master sale del literal
  `playerSources.hls = [{ url: '…' }]`:
  `https://stream.ads.ottera.tv/playlist.m3u8?…&livestream=1&id={video_id}&ip={ip_del_que_pide}&override_expiration=1500&sign={firma}`.
  Con ese master: 200, 4 variantes (720p techo), variantes absolutas en el
  mismo host **sin firmar**, segmentos `.ts` en `run-rc-es.otteravision.com`
  (el relay del core ya traga hosts terceros nombrados en las playlists —
  fix 4616b48, el mismo reparto de dominios que va-pluto).

## 4. VOD — series, episodios y stream

* **Series**: `type:show` con `groups[]` = **temporadas**
  (`{group_filter: "1", group_title: "Temporada 1", num_episodes, season_id}`)
  y `child_count`. Ojo: Runtime también parte series en shows hermanos por
  temporada («Ana y los 7» + «Ana y los 7 - Temporada 5») — el `groups` del
  que tiene varias manda.
* **Episodios**: `getreferencedobjects?parent_id={show_id}&parent_type=show&max=…`
  → cada episodio trae `show_info:{season_num, episode_num, show_name,
  num_episodes, sequential_episode_num}` — los marcadores de temporada que
  pide el contrato de fichas del core. **Paginación por temporada**:
  `&group_by=season&group_filter={N}` filtra (Ana y los 7: 42 en total, 17 en
  la T1 — verificado).
* **Stream VOD** (pelis Y episodios, mismo ritual): `embeddedVideoPlayer?id={video_id}`
  → `playerSources.hls[0].url` es
  `https://of5xi6lyjh.execute-api.us-west-2.amazonaws.com/dev/master.m3u8?payload={b64}&timestamp=…&id=…&ip=…&override_expiration=1500&sign=…`
  donde el `payload` (base64) envuelve el `masterUrl` de Kaltura con la
  `signatureBypassKey` = el mismo `cs_auth_token`. Verificado: master 200
  con variante 1080p; las variantes son `…/dev/media.m3u8?scteAdSlate=1&payload=…`
  en el mismo host (la lambda refirma el URL de Kaltura en cada fetch, así
  que la media playlist no caduca a mitad de peli).

## 5. Caducidad de las URLs firmadas (importante para el relay)

Tanto el master live como el VOD llevan `override_expiration=1500` (~25 min)
y `ip={la del que llamó a embeddedVideoPlayer}`:

* El resolve tiene que ocurrir **en el servidor VA** (el relay pide desde la
  misma IP que firmó; desde otra IP el sign no cuela).
* El reproductor pide el master una vez por sesión y luego refresco de
  media playlists, que o no están firmadas (live: `cl/…/1280x720_….m3u8?i=…`)
  o las refirma la lambda en cada request (VOD) → una sesión larga no se
  cae a los 25 min. Aun así el plugin no cachea resolves: cada play pide su
  master fresco.

## 6. Búsqueda — `search` (GET, parámetro `key`)

`GET /search?key={texto}&object_type={video|show}&video_type={non_episode|linear|episode}&max=&start=`

* Películas: `object_type=video&video_type=non_episode` (996 hits sin clave —
  el buscador sin `key` devuelve el catálogo entero, **pero el escaparate del
  plugin NO usa esto**: va por estantes, §2).
* Series: `object_type=show` (69). Canales live: `object_type=video&video_type=linear`.
* `key` es el parámetro de texto (no `q`/`query`/`search` — esos se ignoran
  en silencio: la prueba de las 4 sondas con «rambo» dio 996 siempre; con
  `key=oficial+esp%C3%ADa` da «El Oficial y el Espía» clavado, y acentos e
  iniciales con tildes funcionan tal cual). Paginación `start`/`max`
  verificada (`start=3` desplaza).

## 7. Anuncios — cómo viajan y qué hacemos

Runtime es **AVOD server-side**:

* **Live**: el master vive en el ad-server (`stream.ads.ottera.tv`): los
  breaks van cosidos en el propio HLS (los segmentos de anuncio llegan como
  segmentos normales con sus `#EXT-X-DISCONTINUITY`; el endpoint `getcues`
  de la config anuncia los cues para quien los quiera).
* **VOD**: la ficha trae `ad_breaks:[500.10, 1327.76, …]` (segundos),
  `ads_num_midroll`, `ad_break_duration_*` y el master envuelve un
  `preBumper` (`ov-static.ottera.tv/bumpers/…`); la media playlist lleva las
  marcas SCTE (`scteAdSlate=1`).

**Decisión de producto (la misma que va-pluto): el master pasa tal cual.** El
modelo gratis de Runtime son los anuncios cosidos; filtrarlos rompería el
contrato del servicio. Documentado en el README del plugin.

## 8. Lo que NO hace falta (y lo que no)

* **Login**: nada de lo anterior pide cuenta. El login existe (`authenticate`,
  perfiles, favoritos vía `addreferencedobject`/`getreferencedobjects
  for_user=1`) y solo aporta watchlist/favoritos → **Fase 2 opcional**.
* **Geobloqueo**: los objetos llevan `allowed_countries` (casi todo `ES`) y
  las URLs firmadas nacen de una IP ES; desde IP ES todo responde. Fuera de
  ES es terreno sin probar (README: esperar catálogo según IP de salida).
* **Acción única por objeto**: no existe (`getobject`/`getmediaunlock` no
  existen en este API). Para la ficha fría de un ref sin caché, el plugin
  lleva el título dentro del ref y relee el objeto vía `search?key={título}`
  filtrando por id (verificado: búsqueda por título devuelve la ficha exacta).

## 9. Trazas de la verificación (20-dic-2026, IP ES, anónimo)

```
GET  www.runtime.tv/                                   → 200 (Drupal; api-ott en el HTML)
GET  api-ott/getconfiguration?version=13&language=es   → 200 (72 requests, secciones home/epg)
GET  api-ott/getobjects?object_type=category           → 200 (19 categorías con child_count)
GET  api-ott/getreferencedobjects?parent_id=6423&…     → 200 (21 objetos: 20 canales + Guide)
GET  api-ott/getreferencedobjects?parent_id=6315&…     → 200 (21: «Runtime» entra, «Rebelde» no)
GET  api-ott/getreferencedobjects?parent_id=797&max=1000 → 200 (933 pelis + 67 series)
GET  api-ott/getreferencedobjects?parent_id=799&…      → 200 (69 series)
GET  api-ott/getreferencedobjects?parent_id=4&parent_type=category&max=1000 → 200 (985: 283 feature + 675 episode + 24 show)
     walk de las 19 categorías → 915 pelis y 65 series únicas
GET  api-ott/getreferencedobjects?parent_id=5537&parent_type=show → 200 (42 eps con show_info)
GET  …&group_by=season&group_filter=1                  → 200 (17 eps T1 — corte exacto)
GET  api-ott/getvideosegments?linear_channel_id=5673   → 200 (377 segmentos; ahora: «El Genio Simón»)
GET  api-ott/getvideosegments?linear_channel_id=11367  → 200 (674 segmentos; ahora: Pocoyó)
GET  api-ott/search?key=oficial+espia&video_type=non_episode → 200 (1 hit exacto)
GET  api-ott/search?key=pocoyo&video_type=linear       → 200 (canal Pocoyó)
GET  api-ott/search?key=comedia&…&start=3              → 200 (start_index:3 — paginación OK)
GET  api-ott/embeddedVideoPlayer?id=5674 (live)        → JS 27 KB → stream.ads.ottera.tv master
     master live                                    → 200, 4 variantes (720p), sin sign en variantes
GET  api-ott/embeddedVideoPlayer?id=29439 (peli)      → JS → execute-api master.m3u8
     master VOD «A la de Tres»                    → 200, variante 1080p
GET  api-ott/embeddedVideoPlayer?id=5562 (episodio)   → JS → execute-api master.m3u8 OK
GET  stream.ads.ottera.tv/cl/…/1280x720_….m3u8        → 200 media playlist (segmentos en otteravision.com)
sin ottera-cs-auth en getvideosegments               → 401 Signature invalid
orden=position ×2 en 11107/797                       → idéntico (estable)
orden=random (13192) ×2                              → cambia (la caché del plugin lo clava)
```

## 10. Dónde queda cada cosa

* Evidencia cruda de la fase 0: `/tmp/opencode/runtime/` durante la sesión
  (config.json, live_all.json, live6315.json, epg5.json, player.js,
  player_vod.js, player_ep.js, cats.json, cat_walk.json, c797.json…).
* Respuestas recortadas viajan como fixtures de `va-runtime/tests/`.
* Icono: el cuadrado oficial 512 del Google Play
  (`play-lh.googleusercontent.com/3Sta10IbBIxCmReMIj2CpxxmeJmn-_UlWCGxJIMDm6iu1VUXoZH6wnG3Ugpg5cN_xpTwEndIRS7y1YZMrWoxDA=s512`,
  esquinas sin redondear, `R:` negra sobre degradado amarillo).
