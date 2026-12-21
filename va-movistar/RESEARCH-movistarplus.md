# Fase 1 — La API de Movistar Plus+ (`ver.movistarplus.es`) — investigada en vivo, 21-dic-2026

Todo lo de aquí está **verificado en vivo desde España con una cuenta real**
(curl/Python puro + Playwright con Chrome/Widevine L3). No hay credenciales en
este documento: viven en `.movistar-creds` (no commitear). El cliente Python de
la investigación (`/tmp/movistar/movi.py`) reproduce login+catálogo+playback
**sin navegador**.

## 0. DNS y linaje — el detalle que rompe lo viejo

* `play.movistarplus.es` → **NXDOMAIN** global (verificado DoH Google +
  Cloudflare). El "enlace nuevo" que pregonea algún modal del portal es un
  callejón: el site real y único es **`ver.movistarplus.es`**.
* El portal es linaje **yomvi**: todo el JS vive bajo `/js/yomvi/*` y la API
  habla con el backend Telefónica `*.sve.video.telefonicaservices.com`
  (herencia Digital+ / SVE).
* **`ws-directory.json`** es el mapa maestro de endpoints:
  `https://sd.cdn.sve.video.telefonicaservices.com/VoD/vod.sve.video.telefonicaservices.com/prod_k8s_2606100/ws-directory.json`
  (GET anónimo, 200). De ahí salen todas las rutas de abajo, incluidas las
  tres licencierías DRM:
  - Widevine: `https://wv-ottlic-f3.imagenio.telefonica.net/TFAESP/wvls/contentlicenseservice/v1/licenses`
  - PlayReady: `…/pr-ottlic-f3…/TFAESP/prls/contentlicenseservice/v1/licenses`
  - FairPlay: `…/fp-ottlic-f3…/TFAESP/fpls/contentlicenseservice/v1/licenses`
* Hosts de API (todos verificados):
  - `soter-pf.sve.video.telefonicaservices.com` — auth, initData, tokens CDN/c-token.
  - `soterpe-pf.sve.video.telefonicaservices.com` — sesiones de reproducción (setUp/keepAlive/tearDown).
  - `soteroc-pf.cdn.sve.video.telefonicaservices.com` — catálogo (canales/EPG/browse/ficha/búsqueda).
  - `clientservices.dof6.com` — capa legacy SSP (dispositivos/sesiones).
  - `*.emisiondof6.com` — CDN de streams (manifests DASH/HLS).

## 1. Login — `POST /service/oidc/connect/token` (exige firma, verificado 200)

```
POST https://soter-pf.sve.video.telefonicaservices.com/service/oidc/connect/token?deviceClass=webplayer
Content-Type: application/x-www-form-urlencoded
Authorization: OPPlus Basic=<base64(did:webplayer)>,Signature=<blob>

grant_type=password&username=<email>&password=<pass>&scope=api
&client_id=491aafabb70d4644954d8fb21e0b93b1&client_secret=secret
```

* `did` = UUID del cliente (generado por nosotros, sin registro previo).
* **Sin 2FA/OTP**: email+password directo. Respuesta: `access_token` JWT,
  `expires_in: 86400` (24 h), **sin refresh_token** → al caducar, re-login con
  credenciales (el plugin debe guardar credenciales en su config, patrón va-tve).
* El gateway responde **401 HTML** si la firma no es válida (probado con token
  plano sin Signature). Es el **único endpoint que exige firma**; el resto de
  la API acepta el Bearer sin firmar.

### La firma OPPlus (OAuth1-style, rota estática)

En lugar de ingeniería inversa del bundle ofuscado (`hushlib`, 221 KB), se
extrajo la firma **dinámicamente** hookendo `crypto.subtle` en Playwright y se
verificó por match HMAC contra capturas reales:

* Clave HMAC-SHA1: **`mldVDYwX6pO40DRNiPBjpWQCzSYofaM4`** (estática en el JS
  público del portal), consumer_key **`web_2606`**.
* Base string: `METHOD&urlencode(host+path)&urlencode(params ordenadas alfabéticamente k=v)`.
* Params firmadas: `{Basic|Bearer}=<token_raw>` + query params de la URL +
  (body params solo en el login, scheme Basic) + `consumer_key`, `nonce`
  (b64 de 9 aleatorios + ms), `signature_method=HMAC-SHA1`, `timestamp` (s),
  `version=1.0`.
* Cabecera: `Authorization: OPPlus <Scheme>=<token>,Signature=` + base64 de
  `consumer_key="…",nonce="…",signature_method="HMAC-SHA1",signature="…",timestamp="…",version="1.0"`.
* Implementación completa y funcional: `/tmp/movistar/movi.py::opplus_header` (~25 líneas Python).

## 2. Post-login — tres tokens más (todos verificados 200)

Con el token de login (Bearer firmado en `soter-pf`, aunque estos tres
aceptan también Bearer plano):

1. `GET /service/login/webplayer/accountInfo?legacy=true` → `accountNumber`
   (`00QSp…`, lo llamamos `{ACCOUNT}`).
2. `POST /service/login/devices?deviceType=webplayer&accountId={ACCOUNT}` →
   `deviceId` (32 hex). Activación/reactivación del dispositivo.
3. `POST /service/login/initData?legacy=true` con body
   `{"accountNumber":…, "deviceId":…, "streamDRM":"Widevine", "streamFormat":"DASH", …}` →
   la caja de juguetes del playback:
   * `accessToken` — **token delegado de playback** (el que usa el player para
     sesiones/cdn/c-token; NO el de login).
   * `legacyAccessToken` — capa SSP `clientservices.dof6.com`.
   * `sspToken` — JWT `DevAuthN` (~680 B) que el player manda como
     `nv-authorizations` en licencias **live**. Claims: accountId, deviceId,
     `sessionControl: maxSessions 3`, `watermarking: True`, exp ~24 h.
   * `id_perfil` (`SUSCRI2`), `suscripcion` (lista `UT-*`), `demarcation: 0`.

## 3. Anónimo vs. con sesión (matriz verificada)

| Endpoint | Anónimo | Con sesión |
|---|---|---|
| `POST …/oidc/connect/token` (login) | **401 sin firma** | 200 firmado |
| canales / EPG / browse / ficha / búsqueda | **200** (mismo payload) | 200 |
| manifest DASH/HLS (CDN) | **403** | 200 con `x-tcdn-token` |
| licencia Widevine | — | 200 con `nv-authorizations` |

El catálogo entero (incl. fichas con `UrlsVideo` de playback) es **público**.
Lo único que exige cuenta es el playback (tokens CDN + licencia + sesión).
Para el plugin: se puede construir todo el catálogo sin login y solo pedir
credenciales al dar play (igual que va-pluto para live, pero con DRM).

## 4. Catálogo — `soteroc-pf.cdn.sve…/service/contents/webplayer/…` (anónimo, 200)

Todos con `?mdrm=true&tlsstream=true&demarcation=0&v=11`. Verificados en vivo:

* **Canales**: `GET /SUSCRI2/contents/channels?…&startover=U7D` → **86 canales**.
  Campos clave por canal: `Dial`, `Nombre`, `CodCadenaTv`, `ServiceUid`, `Uid`,
  `CasId`, `Logos[]` (varios tamaños/estados), `HDR`,
  `PuntoReproduccion` = URL del `.mpd` (p. ej. LA 1 →
  `https://tvela1-dash-movistarplus.emisiondof6.com/manifest.mpd`).
* **EPG**: `GET /SUSCRI2/contents/epg?preOffset=0&postOffset=7200&…` → array por
  canal con `Pases[]`: `Titulo`, `FechaHoraInicio/Fin`, `Duracion`, `Imagen`,
  `Ficha` (URL directa a la ficha del evento, `catalog=events`), `Grabable`,
  `DisponibleVOD`. (4.3 MB para 2 h — paginar por ventana.)
* **Shelves/escaparate**: `GET /contents/browse?profile=SUSCRI2&sort=MA&start=1&end=30&filter=MA-GBLCICLO{n}&…`
  → `Contenidos[]` + `totalCount`. El `n` del filtro es el id de estante del
  portal (`/listas/{n}` ↔ `MA-GBLCICLO{n}`). Items: `DatosEditoriales{Id,
  Titulo, TipoContenido (Individual/Serie), SubTipoContenido, Imagen}`.
* **Ficha peli**: `GET /contents/{id}/details?mediaType=FOTOH&mode=VODRU7D&…`
  → `Titulo, Anno, Sinopsis, Actores[], Directores[], Genero, NivelMoral,
  Valoracion, Imagen, VodItems[]`. **`VodItems[0]`** lleva `CasId` y
  `UrlsVideo{dash, hls}` (el `dash` es la ruta manifiesto sin token).
* **Ficha serie**: `mediaType=FOTOV` → `Temporadas[]` con URL `Ficha` por
  temporada → `Episodios[]` (cada uno con `DatosEditoriales{Id,Titulo,
  Temporada,Duracion,Imagen}` + `VodItems[]` igual que pelis).
* **Búsqueda**: `GET /users/contents/search?term=la+luz&mode=VODRU7D&profile=anonimo&…`
  → `Contenidos[]` con `TipoContenido` (Individual/Serie). Anónima.
* **Sin ids TMDB/IMDB** en ningún payload: el plugin irá con metadatos propios
  (título/año/género), como va-pluto.

Rutas del portal (para referencia del scrapeo de estantes): `/canales` OK;
`/ficha/{slug}/?id={id}`; **no existen** `/canal/{slug}` ni `/directo/{slug}`
(404). El reproductor vive dentro de ficha y canales, no en rutas propias.

## 5. Playback — la cadena completa (verificada en vivo)

Chrome real (Widevine L3) reproduciendo "La luz" (id 3426541) + réplica en
Python puro. Orden exacto que sigue el player (Shaka, `js/yomvi/player/multidrm.js`):

```
[a] setUpStream   POST https://soterpe-pf…/service/session/webplayer/{ACCOUNT}/session
                    Authorization: OPPlus Bearer=<accessToken delegado de initData>
                    body VOD:  {"contentID":3426541,"streamType":"AST","heartbeatInterval":907}
                    body LIVE: {"channelCode":"TVE","channelId":1,"streamType":"CHN",
                                "heartbeatInterval":907,"isPremium":false}   (channelId = ServiceUid)
                  → 201 (scope de sesión; heartbeat keepAlive PUT cada 907 s)

[b] token CDN     POST https://soter-pf…/service/tcdnidserver/{ACCOUNT}/devices/webplayer/cdn/token/refresh
                    Authorization: OPPlus Bearer=<delegado>   body {}
                  → 200 {"access_token": JWT ES256, scope "cdn", exp ~12 h}

[c] c-token (solo VOD)
                  POST https://soter-pf…/service/condacc/c-token
                    Authorization: OPPlus Bearer=<delegado>
                    body {"casId":"11486876","contentId":"3426541","streamType":"AST","storable":false}
                  → 200 {"access_token": JWT HS256 "ContentAuthZ", exp ~2 h}

[d] manifest      GET {PuntoReproduccion o VodItems.UrlsVideo.dash}
                    x-tcdn-token: <token de [b]>
                  → 200 DASH (VOD: type=static, 1 Period, 14 Representations,
                     avc1+mp4a, PSSH Widevine con KID y CasId;
                     LIVE: type=dynamic, wvtt, KIDs rotan por Period)
                  sin x-tcdn-token → 403

[e] licencia      POST https://wv-ottlic-f3.imagenio.telefonica.net/TFAESP/wvls/contentlicenseservice/v1/licenses
                    Content-Type: application/octet-stream
                    nv-authorizations: <c-token de [c]>   (VOD)
                    nv-authorizations: <sspToken de initData>   (LIVE — ver multidrm.js)
                    body: PSSH/license-request binario del CDM
                  → 200 licencia Widevine (632 B, KID 6624a74f-…) — **PROBADO 200**
```

* La licencia **exige sesión [a] activa para ese contenido**: con sesión de
  "La luz" abierta, la licencia de otra peli devolvió
  `400 {"errorCode":4027,"message":"Invalid request"}` (UNGRANTED_REQUEST).
* El PSSH Widevine va embebido en el manifest (`<cenc:pssh>` bajo el
  `ContentProtection` `urn:uuid:edef8ba9-…`); en live hay varios (PlayReady
  primero) — elegir el que contenga el `cenc:default_KID`.
* Watermarking Nagra activo en live (el PSSH live lleva "Nagra"+CasId).

### Contrato de licencia propuesto para el core (fase 3)

`resolve()` del plugin devuelve:

```json
{
  "url": "https://vod-dash-movistarplus.emisiondof6.com/…/manifest.mpd",
  "license_url": "https://wv-ottlic-f3.imagenio.telefonica.net/TFAESP/wvls/contentlicenseservice/v1/licenses",
  "keySystem": "com.widevine.alpha",
  "headers": { "x-tcdn-token": "<cdn jwt>", "nv-authorizations": "<c-token o sspToken>" }
}
```

El core ya sabe pedir licencias Widevine con headers extra (patrón del
reproductor Shaka del portal: `servers['com.widevine.alpha']` + request filter
que inyecta `nv-authorizations` en LICENSE y `x-tcdn-token` en MANIFEST/SEGMENT).
Ojo: el plugin debe hacer [a] antes de `resolve` y mantener el heartbeat
mientras dure la reproducción (o documentar que al pausar >15 min hay que
re-abrir sesión).

## 6. Sesiones y concurrencia — el talón de Aquiles

* `GET https://soterpe-pf…/service/session/webplayer/{ACCOUNT}/sessions` (Bearer
  delegado) → lista las sesiones activas en todas las ventanas/dispositivos
  webplayer: `{id, streamType, contentId, isPlaying, device{id,…}}`.
* `DELETE …/session/{sessionId}` **solo funciona con el token del dispositivo
  que creó la sesión** (con otro token da 400 "value is not valid"; con el
  propio, cerrar por id numérico `0`).
* Límite real observado: **2 streams simultáneos "Out of Home"** → el 3º
  `setUpStream` devuelve `403 {"errorCode":40302, "max concurrent streams per
  user has been reached (Out of Home)"}`. Una sesión huérfana (navegador
  cerrado sin tearDown) bloquea slot hasta el GC del servidor.
* Legacy de emergencia: `DELETE https://clientservices.dof6.com/movistarplus/accounts/{ACCOUNT}/devices?qspVersion=ssp`
  (Bearer `legacyAccessToken`) → 204 "cerrar sesiones" (capa SSP; **no**
  libera los slots de soterpe — verificado).
* Consecuencia para el plugin: **siempre** tearDown al terminar (beacon
  `soterb-pf…` es lo que hace el portal al cerrar pestaña) y reutilizar
  deviceId estable en config para poder limpiar sesiones propias.

## 7. Riesgos y notas para fase 2

1. **Firma con clave estática**: funciona hoy, pero es un contrato no público;
   Telefónica puede rotar `web_2606`/clave. Aislar el firmador en un módulo.
2. **Token 24 h sin refresh** → el plugin guarda credenciales y re-loguea al
   401 (no guardar JWT en disco si no es cifrado; regenerar barato).
3. **Geo-bloqueo UE**: `legacy.dof6.com/condacc/geolocation/valid` en wsdir;
   sspToken lleva `geoBlockExempt: False`. Fuera de UE el playback revienta
   (documentar, como va-tve).
4. **Concurrencia 2 streams**: colisiona con la TV real del usuario. El plugin
   debe avisar si setUpStream 403/40302 y ofrecer cerrar sesiones propias vía
   `GET /sessions` + `DELETE`.
5. **Manifests sin token = 403**: nada de pre-fetch agresivo de manifests; el
   cdn-token (~12 h) y c-token (~2 h) se cachean por sesión.
6. **EPG pesado** (4.3 MB/2 h): pedir ventanas cortas (`postOffset=3600`).
7. **HLS también existe** (`UrlsVideo.hls`, hlsv4): alternativa para backends
   sin DASH, misma licencia Widevine (verificar en fase 2 si el stitcher HLS
   acepta los mismos headers).
8. **OneTrust/consent** solo afecta al navegador, no a la API.
9. El portal **no expone perfiles múltiples** en la API usada (perfil único
   `SUSCRI2`); kid profiles existen (`isKidProfile`) pero fuera del alcance.

## 8. Dónde queda cada cosa (evidencia de la fase 1)

* Cliente Python working (login+catálogo+playback): `/tmp/movistar/movi.py`.
* Sesión viva de la investigación: `/tmp/movistar/session.json` (no commitear).
* ws-directory completo: `/tmp/movistar/wsdir.json`.
* Capturas Playwright (login, firma, playback, licencia):
  `login_capture.json`, `sig_capture.json`, `license_capture.json`,
  `live_capture.json`, `playback_final.json`.
* Manifests reales: `vod_manifest.mpd` (La luz), `vod2_manifest.mpd`
  (Outcome), `live_manifest.mpd` (LA 1).
* Pruebas de contenido: pelis 3426541 (La luz) y 4282096 (Outcome); serie
  4050335 (Legítima defensa, ep 4050343); live LA 1 (`channelCode=TVE`,
  `channelId=1`).
* Licencia Widevine **200 probada** en VOD (632 B). Live: cadena verificada
  hasta manifest 200; la licencia live queda pendiente de re-verificación con
  sesión CHN propia (los slots estaban bloqueados por sesiones huérfanas de
  la captura; ver `proof_result.txt`).
