# RESEARCH: Disney+ — la API viva, probada el 28-dic-2026

Todo lo de aquí está **verificado en vivo** contra una cuenta real desde el
servidor de desarrollo, salvo donde se marque «[sin probar]». La horma es
RESEARCH-netflix.md: la cuenta vive en VA, sellada; el catálogo se lee con la
sesión del plugin; el reproductor del navegador trae su propio Widevine (el
relay es mensajero, nunca sorteo).

## 0 · El mapa de la casa (dos identidades conviven)

Disney+ migró la identidad a **login.disney.com** (OAuth/OIDC, JWT ES256), pero
el viejo **bamgrid** sigue vivo para catálogo y DRM. El flujo real de la web:

1. El comercio (www.disneyplus.com/identity, Next.js) hace el OAuth contra
   `login.disney.com` con email+contraseña. La puerta de la contraseña está
   tras «Escribe la contraseña» en `/identity/login/passwordless`.
2. A la vez vuela la mutation bamgrid `login` contra
   `disney.api.edge.bamgrid.com/v1/public/graphql` — que **devuelve actionGrant
   y los perfiles**, pero solo cuaja con la sesión de identidad ya abierta:
   lanzándola sola (token de dispositivo anónimo) responde
   `idp.error.identity.bad-credentials` aunque la contraseña sea buena.
   → **El login necesita un navegador de verdad** (igual que Netflix con CLCS).
3. El botín vive en `localStorage['DTCI-DISNEYPLUS.WEB-PROD.token']`: JSON con
   `access_token` (JWT, iss login.disney.com, ~1 h), `refresh_token` (larga
   vida) y `access_token_type: "Account"`.

### Refresh (probado con httpx pelado, 200)

```
POST https://login.disney.com/token
  grant_type=refresh_token&refresh_token=…&client_id=DTCI-DISNEY-OP-TOKEN.GC.SERVER
```

⚠️ **Trampa compartida** (documentada en omniplay #579): refrescar el
refresh_token puede invalidar la sesión del navegador que lo usó. El plugin
debe **hacerse su propio login y encadenar su propio refresh**; jamás refrescar
desde una sesión robada del navegador del dueño. Nota: `login.disney.com` no
bloquea a httpx; `www.disneyplus.com` sí (Akamai: respuestas de 0 bytes).

### apikey pública del navegador (la lleva el HTML del login, no el bundle)

```
ZGlzbmV5JmJyb3dzZXImMS4wLjA.Cu56AgSfBTDag5NiRA81oLHkDZfu5L3CKadnefEAY84
```

Va en `Authorization: Bearer …` de los endpoints de dispositivo bamgrid
(`graph/v1/device/graphql`). Sale del `__NEXT_DATA__` del `/login` (campo
`sdk.clientApiKey`), junto a `clientId: disney-svod-3d9324fc`.

## 1 · Registro de dispositivo y sesión bamgrid (probado)

```
POST https://disney.api.edge.bamgrid.com/graph/v1/device/graphql
  Authorization: Bearer {apikey}
  mutation registerDevice($input: RegisterDeviceInput!) { registerDevice(registerDevice: $input) { grant { grantType assertion } } }
  input: {deviceFamily:"BROWSER", applicationRuntime:"browser", deviceProfile:"browser",
          attributes:{operatingSystem, operatingSystemVersion, brand, model, manufacturer}}
→ extensions.sdk.token.accessToken   (token de dispositivo, 200 OK con httpx)
```

El canje clásico del actionGrant en `global.edge.bamgrid.com/token`
(jwt-bearer) está **muerto**: `unsupported_grant_type`. La sesión bamgrid se
obtiene ahora del token de identidad directamente: los endpoints públicos de
bamgrid aceptan el access_token de login.disney.com como Bearer.

## 2 · Perfiles (probado)

```
POST https://disney.api.edge.bamgrid.com/v1/public/graphql   (Bearer identidad)
  query { me { account { profiles { id name attributes { isDefault } } } } }
```

Una cuenta de prueba tiene un perfil por defecto y varios con nombre. El
plugin elige el suyo **por nombre** (config `profile`); con la config vacía se
queda con el perfil por defecto de la cuenta (`attributes.isDefault`).

Cambio de perfil — la forma es un cruce de dedos (el argumento se llama como
el campo):

```
mutation { switchProfile(switchProfile: {profileId: "…"}) { __typename } }
```

Devuelve en `extensions.sdk.token.accessToken` un **token nuevo con el perfil
en contexto**; ese es el que hay que usar para catálogo y reproducción. (En la
web el clic del tile hace esto; en headless el clic no cuaja — por API es
limpio.)

## 3 · Catálogo: explore v1.7 (probado)

```
GET https://disney.api.edge.bamgrid.com/explore/v1.7/search?query=…
    Authorization: Bearer {token con perfil}
```

200 con `data.page.containers[].items[]`: `type:"view"`, `id` (uuid = mediaId),
`visuals.title`, sinopsis (brief/medium/full), géneros, año, clasificación
(14+…), artwork con imageIds por ratio. Sin el perfil en contexto da 400
`invalid-request` — de ahí que la web insista en elegir perfil.

### Home / carriles: la cadena explore deeplink→page→set (probado 28-dic)

No es Falcon: los carriles salen del propio **explore** (versión v1.21 que usa
la web, capturada con espía Playwright). La cadena, con Bearer (perfil en
contexto):

```
GET /explore/v1.21/deeplink?refId=movies&refIdType=deeplinkId&action=browse
   → actions[type=browse].pageId          (para la home: refId=home)
GET /explore/v1.21/page/{pageId}?enhancedContainersLimit=30
   → data.page.containers[]  cada uno un set con items[] y visuals.name
GET /explore/v1.21/set/{setId}?pageSize=30&page=1
   → data.set.items[]   (paginado)
```

`refId` vale `home`, `movies`, `series` (las pestañas de arriba de la web). El
título del carril está en `visuals.name` (no en `title`). Los items son los
mismos `view` que en search, así que `_card` los sirve tal cual. Esto es lo
que llevan `sections()`/`section()` del provider: pelis 16 carriles, series
11, en el orden de la web. (El `svc/content/Page` del SDK v7.0 es la misma
verdad por otra puerta; explore basta.)

### Imágenes (probado, 200)

```
https://disney.images.edge.bamgrid.com/ripcut-delivery/v2/variant/disney/{imageId}/scale?width=665&aspectRatio=1.78&format=jpeg
```

## 4 · Reproducción (cadena probada en vivo 28-dic, falta el clic final)

La cadena moderna (misma que omniplay `disney_play.rs`), **probada de punta a
punta menos el canje de licencia** (que exige el CDM del navegador):

1. `getPage` de `entity-<id>` → acción `playback` → `deeplinkId`.
2. `getDeeplink` (`refId=<deeplinkId>`, `refIdType=deeplinkId`, `action=playback`)
   → `resourceId` (base64 con mediaId/availId).
3. POST **mediaPayload** `disney.playback.edge.bamgrid.com/v7/playback/ctr-regular`
   con el cuerpo del cliente Chrome (H.264/AAC, 720p, FMP4, `encryption:[ctr]`)
   y las cabeceras del SDK → `stream.sources[0].complete.url`: un **HLS firmado**
   (`dvt3=exp=…`) con variantes relativas (`r/…m3u8`) y segmentos `.mp4` CENC-CTR.
   ⚠️ Sin las cabeceras `x-application-version: 1.1.2`, `x-bamsdk-client-id`,
   `x-bamsdk-version: 36.0.8`, `x-bamsdk-platform: javascript/linux/desktop`,
   `x-bamsdk-platform-id: browser` responde 400 «header … was not found».
4. Licencia Widevine: POST **crudo** (octet-stream) a
   `disney.playback.edge.bamgrid.com/widevine/v1/obtain-license` con el Bearer de
   sesión + las mismas cabeceras SDK. Un challenge dummy responde 400
   `bad-license-request` (no 401): **el Bearer basta**, el challenge lo pone el
   navegador. El `#EXT-X-KEY` del HLS lleva el PSSH de Widevine
   (`KEYFORMAT="urn:uuid:edef8ba9-…"`) como data-URI: Shaka lo digiere nativo.

El plugin (`play.py`) cablea `resolve()` (devuelve url + `license_url` a su
propio `/api/x-dsn/license` + `keySystem`) y el endpoint `/license` reenvía el
challenge con un Bearer fresco (así una renovación a la hora de película sigue
viva). El relay del core (el de Movistar) pasea manifiesto y segmentos; el CDN
está firmado por URL, así que `headers` viaja vacío y el Bearer solo pisa la
licencia. **El CDM vive en el navegador** (Shaka del web player): VA es mensajero.

Pendiente de cerrar en el navegador real (headless no trae Widevine): el clic de
play de punta a punta. Series: el ref es la serie; resolver al episodio (getSeason
→ episodio → su playback) queda para el siguiente paso — las pelis van directas.

## 5 · El login del plugin

Mientras no se reproduzca el OAuth PKCE a pelo (posible: `login.disney.com` no
bloquea httpx, pero lleva DPoP/PKCE y no lo he andado), el plugin hace como
va-nfl con Netflix: **login con navegador real** (Selenium/Playwright headless
con Xvfb — probado hoy de punta a punta: consentimiento → email → «Escribe la
contraseña» → password → botín en localStorage), y de ahí:

```
loot.access_token → switchProfile(perfil de la config) → token con perfil → catálogo
loot.refresh_token → login.disney.com/token → renovación silenciosa
```

El perfil se elige **por API** (sección 2), no por clic: en headless el clic
del tile no cuaja y por API es determinista.

## 6 · Lo que queda (siguiente sesión)

- [x] Carriles del home: salen del explore deeplink→page→set (ver §3), no de
      Falcon. Providers con `sections()`/`section()` sobre las páginas movies
      y series. Probado en el navegador de punta a punta.
- [ ] `mediaPayload` E2E: deeplink → manifiesto → licencia con el web player
      (Shaka) de verdad; el relay como el de va-nfl (mensajero).
- [ ] Progreso (httpEnvelope) lo justo para que no corten.
- [ ] `session.py`: login por navegador (¿playwright como va-nfl?), vault,
      refresh, switchProfile; `provider.py`: search/detail sobre explore.
- [ ] Kids: si la cuenta tiene un perfil infantil, montar el estante Infantil
      de va-nfl sobre él es casi gratis (otro provider con su `profile`).
