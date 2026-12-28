# HBO Max (Europe) — recon notes for va-hbo

Las reglas, las de siempre (el dueño las fijó con va-nfl y va-dsn): la
credencial vive una vez en VA (sellada en la bóveda del plugin), el login
es invisible para los dispositivos, **nada de sortear DRM** — el plugin es
mensajero: manifiesto + licencia; el CDM vive en el navegador. Los fallos
se ven. Nada de datos personales en el repo.

## 0 · Cuál HBO Max

El servicio del dueño es **HBO Max España** (Europa). Europa conserva marca
y backend propios: tras la fusión con Discovery+ la identidad es la de
**Warner Bros. Discovery** (Auth0 en `auth.wbd.com`), NO el stack viejo de
EE. UU. (`oauth.hbo.com` / `gateway.hbo.com` / `play.hbomax.com`, que los
proyectos americanos aún documentan — no sirve aquí).

## 1 · Pistas de la literatura (pendientes de verificar en vivo)

- **Identidad**: `auth.wbd.com` (tenant Auth0) con OAuth2 + PKCE hacia la
  web app (`hbomax.com` / `play.hbomax.com` en EU es otro cuento). El
  token de sesión sería un JWT del tenant; refresco con `refresh_token`.
- **Catálogo**: GraphQL. En EU se ha visto `api.max.com/graphql` (operaciones
  tipo `getEntityPage`, `getSearch`, filas por página). [verificar]
- **Playback** (horma `rosso` 3052/media, que pisa el stack americano):
  POST con `editId` + capacidades → respuesta con `manifest.url` (DASH
  `.mpd`) y `drm.schemes.widevine.licenseUrl`; la licencia es el challenge
  Widevine crudo (`application/x-protobuf`) a ese `licenseUrl`. En EU los
  hosts de CDN/licencia son `*.cdn.warnermediacdn.com` (Reino Unido/EU).
  [verificar en vivo — la ruta europea puede diferir]
- **Pistas de audio/subtítulos**: el MPD las anuncia (como va-movistar:
  DASH → el PSSH viaja en el MPD, no en un `#EXT-X-KEY` data-URI — el bug
  del relay de Disney no debería aplicarse, pero comprobarlo).

## 2 · Plan de recon (con credenciales del dueño)

1. Playwright (chromium headless — con Disney funcionó; Akamai también
   protege HBO) contra la web de HBO Max España: capturar la cadena de
   login (auth.wbd.com: authorize → login → callback → tokens) y qué
   guarda la web (localStorage/cookies) que basta para reconstruir sesión
   fuera del navegador.
2. Con la sesión en pie, capturar las llamadas reales: búsqueda, filas del
   home, página de entidad (ficha), y `startPlayback` de un título →
   manifiesto + licencia. Repetir con una serie (episodios).
3. Decidir la forma del ref (`hbo:<id>`), las estanterías y la ficha con lo
   que el GraphQL dé de sí (mismo contrato de card que va-dsn: title, year,
   synopsis, genres, duración, pistas con default de idioma).

## 3 · Hallazgos de la recon en vivo (28-dic, Playwright + Chrome real)

- **Akamai** rechaza el chromium headless (403 «Access Denied», referencia
  18.x) incluso con el Chrome del sistema: hay que **headful bajo xvfb**
  (el arnés de Disney+, otra vez). Con eso la web carga entera.
- **Entrada**: `www.hbomax.com/es` → «Sign In» → `auth.hbomax.com/login`
  → redirige a **`www.hbomax.com/auth/login?flow=login`** (el SDK «GI» de
  WBD, `gi-sdk-core-facility-login`…). Formulario: `phoneEmail`
  (`#sign-in-phoneEmail-input`) + `password` (`#sign-in-password-input`),
  submit «Continúa».
- **APIs europeas** (misma plataforma que EE. UU., mercado EMEA):
  - `default.any-any.prd.api.hbomax.com/v2_token` — el cambio de tokens
    (el equivalente al `oauth.hbo.com/v2/tokens` americano).
  - `default.beam-emea.prd.api.hbomax.com/…` — el mercado: `/users/me`,
    `/users/me/profiles`, `legal/v2/consentExperience`.
  - `default.any-emea.prd.api.hbomax.com/…` — CMS (`navigation-menu-web`,
    `geoblock-web`), `gauth/broker/partners`.
  - Cookie **`st`** en `.api.hbomax.com` — la sesión web;
    `GI_WEB_SDK_SONIC_DEVICE_ID` / `installation-id` — identidad de aparato.
- Pendiente con credenciales: capturar la cadena del POST del login (GI →
  `v2_token`) y qué hace falta para reconstruir la sesión en httpx puro
  (¿basta `st`? ¿el `v2_token` con password grant?), luego catálogo y
  playback (`editId` → manifiesto DASH + `licenseUrl`).

## 4 · Cadena de reproducción y catálogo — PROBADA en httpx puro (28-dic)

Con las cabeceras del cliente web (`x-disco-params: realm=bolt,bid=beam,features=ar`,
`x-disco-client: WEB:0.0.0:hbomax:22.2.2`, `x-device-info`, `x-wbd-preferred-language`)
todo el catálogo y el playback van fuera del navegador:

1. **Token anónimo**: `GET default.any-any.prd.api.hbomax.com/v2_token?realm=bolt`.
2. **Login**: `POST default.any-emea.prd.api.hbomax.com/login` con
   `{"credentials":{username,password,provider:"USERNAME_PASSWORD"}}` y el anónimo
   como Bearer → JWT largo (realm bolt, subdivision beam_emea). ⚠️ En httpx puro
   responde `arkose.required`: **el login va por Playwright** (Arkose lo resuelve
   él solo en el navegador, sin captcha visible). La sesión queda en la cookie
   `st` de `.api.hbomax.com`.
3. **Perfil**: `POST default.beam-emea.prd.api.hbomax.com/users/me/profiles/switchProfile`
   con `{"data":{"attributes":{"selectedProfileId":<id>,"profilePin":""},
   "id":"USERID:bolt:<uid>","type":"user"}}` (204). Los perfiles salen en
   `/users/me/profiles` con `attributes.profileName` (Moddocx = dd9dccb7-…);
   el cambio queda ligado a la sesión en el servidor.
4. **Catálogo** (`default.any-emea.prd.api.hbomax.com/cms/routes/…`, params
   `include=default&decorators=viewingHistory,isFavorite,contentAction,badges`):
   `home` / `movies` / `series` / `search?q=` / `movie|show/<id>`. JSON:API:
   `collection` (estante, `attributes.title`) → `relationships.items` →
   `collectionItem` → relación `show` → contenido (`show` con `showType`
   MOVIE/SERIES, `name`, `description`, `premiereDate`, imágenes por
   `relationships.images` → `image.attributes.src/kind`). La ficha trae
   `edit` (el principal = mayor `duration`) y `video`.
5. **Playback**: `POST default.any-any.prd.api.hbomax.com/any/playback/v1/playbackInfo`
   con el cuerpo del navegador (ver `pbi_body.json`; lo esencial: `editId`,
   `consumptionType:"streaming"`, `appBundle:"hbomax"`, `firstPlay`, `gdpr`,
   `playbackSessionId`, `applicationSessionId`, `userPreferences:{}`,
   `deviceInfo` completo con `player.sdk`+`mediaEngine`+`playerView`, y
   `capabilities.manifests.formats={"dash":{}}` + `codecs`). Sin
   `advertisingInfo` responde igual (plan sin anuncios). → `manifest.url`
   (DASH firmado, `?manifest-params=`), `drm.schemes.widevine.licenseUrl`
   (**pre-autenticado**, el auth va en la query), `videos[0]` con
   `audioTracks`/`textTracks`/`defaultAudioSelection` (¡el idioma del perfil!).
6. **Licencia**: POST crudo (`application/x-protobuf`) al `licenseUrl` → challenge
   malo responde 400 `{"errors":null}` (formato, no auth). Como en Movistar:
   el plugin es mensajero; el CDM vive en el navegador.

## 5 · Estado

- [x] Esqueleto v0.0.1: bóveda, provider frío (hbo_movies/hbo_series),
  puerta /status /login /logout, scrub de contraseña del KV. Tests 4/4.
- [x] Recon de login (Playwright): Arkose exige navegador real; el botín es
  la cookie `st` (JWT de ~10 años — no hay cadena de refresco, un 401 se
  resuelve volviendo a entrar con la credencial sellada).
- [x] Recon de catálogo: CMS JSON:API (ver §4.4). Búsqueda real =
  `cms/routes/search?contentFilter[query]=…` (la primera colección con
  items es la lista de resultados; las demás son recomendaciones). La
  paginación de una colección es `GET cms/collections/{id}` con
  `page[items.size]` (tope 30; no hay offset — la fila termina ahí,
  honesto). Episodios: elementos `video` con `videoType:EPISODE` y
  relación `edit`; la web lista hasta pelis como SERIES (Harry Potter).
- [x] Recon de playback (manifiesto + licencia): ver §4.5 y §4.6.
- [x] Cableado v0.1.0: `login.py` (Chrome headful bajo Xvfb privado,
  invisible al escritorio), `session.py` (st + perfil + device id sellado),
  `provider.py` (estantes/búsqueda/card), `play.py` (resolve: entidad →
  edit → playbackInfo → DASH + licencia pre-autenticada; announce con
  `defaultAudioSelection` del perfil). Ficha por announced_card.
  Smoke en vivo 28-dic: login automático del watchdog, búsqueda «Dune»,
  estantes de series, resolve de peli y serie con audio es-ES default,
  ficha pintada. Tests 11/11.
- [ ] Prueba de reproducción real en el web player (owner).
