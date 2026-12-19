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

Evidencia cruda (boot.json, masters, session.json, capturas del navegador) en
`/tmp/opencode/pluto/` durante la sesión de trabajo; las respuestas recortadas
viajan como fixtures de `va-pluto/tests/fixtures/`.
