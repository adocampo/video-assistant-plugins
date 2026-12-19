# Fase 0 — La API pública de Pluto TV (investigada en vivo, 19-dic-2026)

Todo lo de aquí está **verificado en vivo desde España (marketCountry=ES) el
19-12-2026** con `curl`/`httpx` anónimos (sin cuenta). Cada endpoint lleva su
verificación. La API pública clásica que conocía la comunidad
(`service.pluto.tv`, `guide-api-staging.pluto.tv`) **murió**: ambos hostnames
son hoy NXDOMAIN. Pluto migró a un portal Next.js que conversa con su backend
a través de un gateway GraphQL propio. Este documento es el mapa nuevo.

## 0. DNS — el detalle que rompe lo viejo

* `service.pluto.tv` → **NXDOMAIN** (era el corazón del mapa viejo).
* `boot.pluto.tv` → vivo (CloudFront, `d1466qtr7zbz0.cloudfront.net`).
* `pluto.tv` → Fastly (`151.101.x.x`).
* `*.clusters.pluto.tv` → vivos (AWS) pero sus rutas `/vN/{cc}/…` responden
  404: los servicios siguen ahí, ahora solo hablan GraphQL interno.
* `ipv4.pluto.tv` → vivo; es la puerta del **playout gateway** (el HLS).

## 1. Boot — `GET https://boot.pluto.tv/v4/start` (anónimo, verificado 200)

```
GET /v4/start?appName=web&appVersion=12.55.0&deviceMake=Chrome&deviceModel=web
    &deviceType=web&deviceVersion=131.0.0.0&language=es&marketCountry=ES
    &model=web&partnerId=&featureFlags=&ClientModelNumber=web&ChannelID=&ChannelSlug=
    &ChannelNumber=&channelConfig=&deviceReadiness=&deviceLat=&deviceLng=&deviceDNT=0
    &deviceId={uuid}&clientID={uuid}&clientTime={epoch_ms}&limit=0&start=0
```

(Faltan `ClientModelNumber/ChannelID/ChannelSlug/ChannelNumber` → 400 con
`invalid params`; con ellas → 200.) Devuelve:

* `sessionToken` — JWT del dispositivo (iss `boot.pluto.tv`, **exp = 24 h**).
* `session` — `sessionID`, `countryCode: "ES"`, `clientIP`…
* `servers` — el mapa de servicios: `stitcher`, `channels`, `vod`, `search`,
  `catalog`, `hub`, `carousel`, `watchlist`… (todos `*.clusters.pluto.tv` o
  `*.prd.pluto.tv`; hoy solo hacen falta el `stitcher` y el gateway de §2).
* `stitcherParams` — la query-string que el stitcher viejo espera.
* `EPG[0]` — el canal de arranque con `stitched.path`.

**El `sessionToken` del boot vale como `jwt` para el playout gateway**
(verificado: master 200 con `?jwt={sessionToken}`). Con esto el plugin no
necesita ni cookies ni login: boot → token → masters.

## 2. Gateway GraphQL — `https://pluto.tv/api/tn/app-shell/graphql/` (anónimo)

El portal Next.js expone sus datos por POST (o GET con `variables=` y
`extensions={"tnPersistedDocumentHash":…}` — el hash de documento persistido
que usa el navegador; con `query` completo por POST también entra). Cabeceras
que envía el navegador y que imitamos: `Origin/Referer: https://pluto.tv`,
`Content-Type: application/json`. Verificado con:

| Operación | Variables | Qué da |
|---|---|---|
| `channelCategories` | `params{userRegistrationCountry,userState,packageCode,userProfileType,billingVendor,vendorCode}` | las 19 categorías ES (`all`, `featured`, `peliculas…`) |
| `channels` (`ChannelsMany`) | `params{…,dma,stationId,channelSlug,channelCategorySlug,platformType,showListing,hideChannelsWithoutListings,rows,numOfUpcomingListings,filterLockedChannels,start}` | **160 canales ES** con logo, `videoContentId`, `channelCategorySlugs`, `currentListing[]` (ahora) y `upcomingListing[]` (después) — el EPG ahora/después completo, paginado (`total: 160`, 20/página) |
| `movieDetail` | `{id, userId?}` | ficha de peli (título, sinopsis, género, directores, `regionalRatings`, póster) |
| `showHome` | `{slug, userId?}` | ficha de serie + `seasons[{seasonNum,totalCount}]` |
| `fullEpisodes` | `{showId, seasonNum, begin}` | episodios con `contentId`, `duration`, `thumb`, `description` |
| `searchVODContent` (`GetVODContent`) | `{query, googleMediaSearchEnabled:false}` | búsqueda VOD (pelis + series, con `href`/`thumb`) |
| `searchVideoCarousel` | `{query}` (+ fragmento `CommonContentFieldsFragment`) | búsqueda de canales live (4 hits p. ej. «south park») |
| `streamingUrl` | `params{appVersion,contentId,contentType:"channel"\|"vod",drm:"",drmLevel:"",streamType:"stitcher"}` | `stitcherPaths:[{type:"hls",path:"/v2/stitch/hls/…"}]` — **solo con cookies de sesión anónima** (`ptv_session_id`… que planta `GET pluto.tv`); sin cookies responde `success:true` con todo null |

Los `params` comunes del portal (los clavados por el SSR, verificados):
`{"userRegistrationCountry":"ES","userState":"ANONYMOUS","packageCode":"NEW_FREE_PACKAGE","userProfileType":"ADULT","billingVendor":"cbscomp"}`.
Meteduras de mano: `contentType` es `"channel"` para live y **`"vod"`** para
pelis y episodios (no `"movie"`); `currentListing` llega como **lista**.

## 3. El HLS — playout gateway `https://ipv4.pluto.tv/api/tn/video/playout`

Verificado de dos formas equivalentes:

* **Nuevo (el que usa el navegador):**
  * live: `GET {playout}/v2/stitch/hls/channel/{videoContentId}/master.m3u8?jwt={token}`
  * VOD: `GET {playout}/v2/stitch/hls/episode/{contentId}/master.m3u8?jwt={token}`
  * sin `jwt` → 401 `JWT verification fails`; con el `sessionToken` del boot → **200** (masters de live, peli y episodio verificados, 5 variantes cada uno).
  * Las variantes/audio/subtítulos son **relativas con su query** (`sid`, `jwt`…): el relay del core las reescribe igual que con va-tve. Los segmentos son absolutos (`siloh-ns1.plutotv.net`) con `#EXT-X-KEY:METHOD=AES-128` (keyfile público del propio clip).
* **Viejo (stitcher del mapa de boot), sigue vivo:**
  `GET {servers.stitcher}/stitch/hls/channel/{videoContentId}/master.m3u8?{stitcherParams}&sessionToken={token}` → 200 (verificado con 3 canales). Sirve como fallback si el playout gateway cambia.

`GET {playout}/v3/session.json?clientTime={epoch_s}` (con jwt) → la sesión del
stitcher: `clips[]` (qué se emite ahora: título, episodio, sinopsis, nielsen)
y **`adBreaks[]`** — la evidencia de los anuncios:

```json
"adBreaks": [{"startTime": "2026-12-19T11:14:39.200Z", "adBreakDuration": 180000}]
```

## 4. Anuncios — cómo viajan y qué hacemos

Pluto es **AVOD: los breaks van cosidos en el propio HLS server-side**
(stitcher). En la ventana del media playlist que capturamos (5 segmentos) los
segmentos de anuncio aparecen como segmentos normales con sus
`#EXT-X-DISCONTINUITY` y sus `#EXT-X-KEY` propios (los `#EXT-X-CUE-OUT/CUE-IN`
o SCTE-35 acompañan a la entrada de cada break; `session.json` los anuncia
antes con `adBreaks[]`). **Decisión de producto: se pasan tal cual.** El
modelo de Pluto es gratis con anuncios; el relay del core ya traga HLS de
terceros y reescribe lo relativo; filtrar breaks sería romper el contrato del
servicio. Documentado en el README del plugin.

## 5. Lo que NO hace falta (y lo que no)

* **Login**: no hace falta nada para live, VOD, EPG, búsqueda o masters
  (boot anónimo basta). El login de Pluto (Auth0 `authentication-plutotv.us.auth0.com`
  con Arkose en el `SignIn`) solo aporta watchlist/perfil → Fase 2 opcional.
* **Cookies**: solo para `streamingUrl`; como la ruta del stitch es un patrón
  puro (`/v2/stitch/hls/{channel|episode}/{id}/master.m3u8`), el plugin puede
  prescindir de ellas y usar `streamingUrl` solo como confirmación.
* **Geobloqueo**: con `marketCountry=ES` desde IP española todo responde;
  los masters llevan `country=ES` en el jwt (no probado fuera de ES).

## 6. Trazas de la verificación (19-dic-2026, IP ES)

```
boot v4/start                          → 200 (17 KB, sessionToken exp+24h)
pluto.tv/api/tn/app-shell/graphql/     → 200 channelCategories (19 cats ES)
  "       "       "                     → 200 ChannelsMany (total 160, now/next OK)
  "       "       "                     → 200 movieDetail(6995bc0c…) «Amenazados»
  "       "       "                     → 200 showHome(south-park-es) 25 temporadas
  "       "       "                     → 200 fullEpisodes(s1) 12 eps con contentId
  "       "       "                     → 200 searchVODContent("rambo") / ("south park")
  "       "       "                     → 200 searchVideoCarousel("south park") 4 canales
  "       "       "                     → 200 streamingUrl(channel 67b4aff3…) → /v2/stitch/hls/channel/…/master.m3u8
  "       "       "                     → 200 streamingUrl(vod 6995bc0c…) → /v2/stitch/hls/episode/…/master.m3u8
ipv4.pluto.tv/…/v2/stitch/hls/channel/67b4aff3…/master.m3u8?jwt={boot} → 200, 5 variantes + subs
ipv4.pluto.tv/…/v2/stitch/hls/episode/6995bc0c…/master.m3u8?jwt={boot} → 200, 5 variantes
ipv4.pluto.tv/…/v2/stitch/hls/episode/60f7cd71…/master.m3u8?jwt={boot} → 200 (episodio S1E1 South Park)
{stitcher-viejo}/stitch/hls/channel/{id}/master.m3u8?{stitcherParams}&sessionToken → 200 ×3 canales
{playout}/v3/session.json?clientTime → 200 (clips[] + adBreaks[180000 ms])
navegador real (playwright): flujo completo capturado — StreamingUrl GET con
  persisted-hash → playout master → segmentos AES desde siloh-ns1.plutotv.net
```

## 7. El escaparate on-demand — las rejillas A-Z del portal (0.1.2, verificado 19-dic-2026)

**Qué alimenta las páginas on-demand.** `pluto.tv/{lang}/movies/` y
`pluto.tv/{lang}/shows/` (el path `/on-demand/…` del brief redirige a 404:
los hubs reales son `/es/movies/` y `/es/shows/`) son páginas Next.js. Sus
datos viajan por el mismo gateway GraphQL del §2, pero **desidratados en el
SSR**: el HTML lleva un `__NEXT_DATA__` con el estado de React Query
(`props.pageProps.dehydratedState.queries`). Cada estante es un *carousel*
(`carousel-data-es`) y cada categoría lleva además una **rejilla A-Z completa**
(`poster-grid-data-es`): p. ej. Comedia → «Comedia A-Z», `total: 133`.

**El GraphQL de las rejillas solo se puede andar por documento persistido.**
La operación es `GetHybridCarouselData($carouselParams: CarouselParams!,
$token: String!) { carouselData(…) }`. Con `query` completo por POST (la vía
del §2) el gateway responde `INTERNAL_SERVER_ERROR` **siempre** — incluso
desde el propio contexto de la página con cookies: `carouselData` solo
ejecuta el documento persistido, identificado por
`extensions.tnPersistedDocumentHash`. El navegador manda GETs/POSTs con la
hash; las hashes viven en el bundle `_app-*.js` del portal junto al AST del
documento:

```
__meta__:{hash:"0a56f781…fdf36"},kind:"Document",definitions:[…GetHybridCarouselData…]
```

Se extraen del bundle con una regex sobre `__meta__:{hash:"([0-9a-f]{64})"},
kind:"Document",definitions:[{kind:"OperationDefinition",…,value:"<Op>"`
(192 operaciones en el bundle del 19-dic; `buildId` de la época:
`Tgd-8vnt9cRWam1rDSCs4`). Las dos que usa el plugin:

| Operación | hash | variables |
|---|---|---|
| `GetHybridCarouselData` | `0a56f7811c0ccf92d504578cf6bf7178a0f18ac39752d6693a32b370269fdf36` | `{carouselParams, token}` |
| `browseNav` | `be59960ad0404c325e483ad10707728a54bb88256d38c33e8c4f94799b95db68` | `{extraParams: params comunes}` → `movieBrowseNav`/`showBrowseNav` (9 hubs ES cada uno; el primero es «Destacado», sin página de categoría) |

**El ritual de la rejilla (todo anónimo, verificado en vivo):**

1. `GET https://pluto.tv/es/movies/category/{cat}/` → en `__NEXT_DATA__`, la
   entrada `poster-grid-data-es` del estado deshidratado: `token` opaco
   (URL-encoded) + `carouselParams{position, carouselPresentationStyle:"grid",
   title, model:"universalContent", carouselType:"grid", start:"0", rows:"24"}`
   + los 24 items de la primera página (`state.data.items`, `totalCount`).
2. Para la página 2+, POST al gateway con `{operationName:
   "GetHybridCarouselData", variables: {carouselParams(start=str(n)), token},
   extensions: {tnPersistedDocumentHash}}`. **El token se manda tal cual,
   URL-encoded**: decodificarlo (`%2F`→`/`) hace al resolver 500. `rows` queda
   clavado por el token (pedir `rows=100` → 500); `start` avanza de `rows` en
   `rows`. La respuesta: `carouselData.result{total, hasMore, data[]}` con
   teselas del mismo corte que `searchVODContent` (MovieCarouselItem /
   ShowCarouselItem). El walk termina en `hasMore:false`.
3. El token nace con el SSR de la página y caduca (≈1 h): cada construcción
   del catálogo trae su página fresca. El gateway tropieza a veces con un
   500 sobre un token bueno → dos reintentos antes de rendir la página.

**Orden estable.** Dentro de cada categoría la rejilla es A-Z literal
(«3 Holiday Tails», «3 Times A Charm», «4 Wedding Planners»…); las categorías
van en el orden del `browseNav` del portal. Es el orden que sirve el
`browse()` del plugin: cortable en ventanas `[offset, offset+limit)` exactas
y estables entre llamadas, que es el contrato del core.

**Trazas de la verificación (19-dic-2026, IP ES, anónimo):**

```
GET  pluto.tv/on-demand/movies            → 301 → /es/movies/ (404: el path viejo)
GET  /es/movies/                          → 200, __NEXT_DATA__ con 17 queries
     carousel-data-es «el-cine-mas-visto-de-2026» total 23 hasMore true
GET  /es/movies/category/comedy/          → 200; poster-grid «Comedia A-Z» total 133
POST gateway GetHybridCarouselData start=0/24/48/72/96/120 (rows 24)
     → 24+24+24+24+24+13 = 133 únicos, hasMore:false al final — cero duplicados
     token decodificado → INTERNAL_SERVER_ERROR (la trampa que costó dar con ella)
     token del collection (hubCarousels) → también 500: solo vale el de
     poster-grid-data-es; y el SSR consume el suyo, no hay replay del SSR
POST gateway browseNav {extraParams}      → 200: movies(horror, action-adventure,
     drama, sci-fi-fantasy, comedy, thriller, romance, documentary) ·
     shows(crime, reality, comedy, drama, sci-fi-fantasy, kids-family,
     documentary, lifestyle)
GET  /es/shows/category/crime/            → 200; rejilla «Crimen A-Z» (teselas show
     con href /shows/{slug}/ → refs show:{slug} del plugin)
plugin vod_catalog("movie")               → 661 títulos · vod_catalog("show") → 560
     ventanas browse(60,0)/browse(60,60)/browse(25,130) = cortes exactos, estables
```

**Lo que NO funcionó (registrado para nadie re-cave el túnel):** el
`mediaBrowse(start,size)` del bundle no existe en el schema del gateway
(GRAPHQL_VALIDATION_FAILED); los hosts del mapa de boot
(`service-carousel-builder`, `service-hub-builder`, `service-vod`,
`service-media-catalog`, `service-media-search`) responden 404 a todas las
rutas viejas de la comunidad (`/carousel/v5/…`, `/v1/vod/surfaceId/…`,
`/v4/hubs/…`); `searchVODContent` con query vacía no devuelve nada; y los
chevrons/«Ver todo» de las páginas no disparan carouselData cliente — solo
la rejilla con su «Cargar más».

## 8. Dónde queda cada cosa

* Evidencia cruda de la fase 0 (boot, masters, session.json, capturas):
  `/tmp/opencode/pluto/` durante la sesión de trabajo; respuestas recortadas
  viajan como fixtures de `va-pluto/tests/`.
* Evidencia del escaparate (§7): `grid_comedy_evidence.json`,
  `persisted_hashes.json` (las 192 ops del bundle), `evidence_movie_tiles.json`
  y `evidence_show_tiles.json` en el mismo `/tmp/opencode/pluto/`; recortes
  como fixtures `grid_page.json` / `grid_more.json` / `grid_shows_page.json`.
