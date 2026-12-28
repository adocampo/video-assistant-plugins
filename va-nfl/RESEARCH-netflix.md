# Netflix — investigación para `va-nfl`

**Estado: FASE 0 en curso.** Nada de lo de abajo está verificado en vivo
todavía: es el mapa de memoria (proyectos `nflix`/Edge, conocimiento del
protocolo) que el probe (`tools/probe.py`) tiene que confirmar o matar con
una sesión real. Cuando una sección se verifique, se marca ✅ con fecha y
evidencia, al estilo de `RESEARCH-movistarplus.md`. Sin credenciales aquí:
la sesión vive en `.netflix-creds` (no commitear).

## ✅ 0-bis. Verificado en vivo (26-dic, sesión real del dueño, Playwright)

Con las cookies exportadas (NetflixId + SecureNetflixId + gsid + nfvdid +
dsca) y el mismo User-Agent de origen, TODO lo de abajo está medido en vivo
desde España con la cuenta del dueño (Angel, ES, miembro desde 2015, 3
perfiles). El navegador sin cabeza cae en el selector de perfil: hay que
aceptar cookies y picar perfil antes de que la SPA dispare sus llamadas
(hecho en `tools/capture_graphql.py`).

- **Sesión exportada sobrevive a otro navegador/IP** (el servidor VA): ✅
  `GET /browse` → 200, sin redirigir a login. El pegado de cookies es una
  semilla válida, no un billete de un viaje.
- **El sitio ya NO es Remix**: no hay `netflix-cachekit-data`. El estado
  viaja en `netflix.reactContext` (bloque JSON con escapes `\xNN` que hay
  que decodificar). Ahí salen `userInfo` (guid del perfil, país, esn,
  authURL) bajo `models.memberContext.data`. El probe ya lo parsea.
- **El navegador exportado ya tiene ESN** (`NFCDFF-LX-…`, deviceTypeId
  1700): la sesión web es un dispositivo registrado. Relevante para el
  emparejamiento (§2bis): no partimos de cero.
- **API = GraphQL con persisted queries** en `POST https://www.netflix.com/graphql`
  (content-type json, body `{operationName, variables, extensions.persistedQuery{id,version}}`).
  Operaciones capturadas (docIds vivos a 26-dic):
  - `SearchPageQueryResults` — búsqueda. Respuesta `PinotDefaultQuerySearchPage`
    con secciones; cada resultado trae `suggestionEntityId` tipo
    `Video:70170287`, carátula `nflxso.net/.../....webp`, título. **Búsqueda
    funcionando, metadata rica.**
  - `GalleryPage` (docId `0c4094cc-2587-4364-a4ed-b686d868996c`) — rejillas
    paginadas (galleryId + endCursor): la vía del catálogo navegable.
  - `DetailModal` / `MiniModalQuery` — ficha del título.
  - `CLCSInterstitialLolomo` — las filas de casa (Mi lista, Seguir viendo…).
- **Cadena de reproducción** (lo importante): `POST /playapi/cadmium/manifest/1`
  con `{params:{viewableId, drmType:"widevine", usePsshBox:true, profiles:[…dash…],
  clientVersion:"6.0067.142.911", …}}` → respuesta con `audioTracks`,
  `videoTracks`, streams con URLs firmadas de `*.nflxvideo.net`, y dentro
  la info de **licencia Widevine**. Verificado con viewableId 81578475
  (auto-play de un tráiler): URLs de CDN reales en la respuesta.
- **La licencia es MSL, no Widevine crudo.** Las llamadas de licencia/eventos
  van por `POST /msl/playapi/cadmium/…` y `/nq/msl_v1/nrdjs/pbo_tokens/…`
  (aleProvision). Esto **confirma la sospecha del §0**: el relay estilo
  Movistar (petición Widevine crua + bearer) NO aplica a Netflix; hay que
  hablar MSL. Ver §0 y la decisión A/C.

**Consecuencia para el plugin**: la capa de metadatos (búsqueda, catálogo,
fichas, Mi lista) es 100% viable ya, solo GraphQL + cookies. La decisión de
playback (A: netflix.com en el renderer; C: MSL + CDM en el servidor) sigue
abierta y es la que manda en el diseño del `resolve`.

## ✅ 0-ter. Veredicto PoC-A (26-dic): Netflix ACEPTA el Chrome del Show 8

Experimento (banco de Athena, sin tocar el renderer): el Chrome 159 ARM64 del
bench (`/opt/google/chrome/chrome`, trae `WidevineCdm` dentro) en headless +
CDP, con las cookies del dueño inyectadas, abriendo `watch/80057281`:

- **Vídeo reproduciendo: 1920×1080, sin pausa, sin error** (L3 sin tope de
  SD en la web de Netflix, al menos en esta cuenta/plan).
- Licencia MSL (`msl/playapi/cadmium/licensedmanifest`) → 200.
- El motor antifraude no pidió re-auth con la sesión exportada + misma IP.

**Decisión del dueño (26-dic)**: A queda como PoC demostrado; **el producto
es la C** — configurar una sola vez en Video Assistant y que suene en
cualquier aparato (A obligaría a montar cookies/perfil en cada dispositivo,
justo lo que no se quiere). La C necesita: cliente MSL en Python (portar de
nflix/Kodi-plugin), un CDM L3 en el servidor VA (dump del Chrome del propio
servidor con pywidevine), y servir HLS descifrado desde el router del
plugin (entonces lo reproduce hasta el Show 5). Llamadas exactas a imitar,
ya capturadas: `nq/msl_v1/nrdjs/pbo_tokens/…` (tokens),
`playapi/cadmium/manifest` (manifiesto), `msl/playapi/cadmium/licensedmanifest`
(licencia).

## ✅ 0-quater. La ruta cambia de signo (26-dic, tarde) — A es el producto

Lo que se descartó y por qué, para que no se repita la excavación:

- **C (descifrar en el servidor) se aparca.** El shim del CDM
  (`tools/cdm-shim/`) llega a generar el challenge válido, pero la clave
  privada del dispositivo **no aparece nunca en claro** en memoria ni en
  volcados (VMP). Intentar esquivarlo extrayendo claves de contenido de la
  memoria del CDM es un bypass de DRM: fuera de alcance, y el propio
  `techo5-va-webplayer` lo prohíbe en su contrato. El shim queda como
  evidencia de lo que sí funciona, no como semilla de producto.
- **A deja de estar descartada.** El motivo por el que se rechazó («habría que
  montar cookies/perfil en cada aparato») se cae: `techo5-va-webplayer` ya
  pone un Chrome con Widevine en los Echo Show Linux, y PoC-A demostró
  1080p. El producto es: **credenciales una sola vez en VA**, y cada aparato
  con su propia sesión de navegador, iniciada por VA sin que el usuario vea
  un formulario. Sin compartir sesión entre aparatos (eso es lo que pudre el
  asunto). El login en el aparato es *headless, sin cesión de pantalla*:
  primero sesión, y la pantalla solo cuando ya hay película que enseñar.
- Pendiente de diseño (no de DRM): perfil persistente por aparato en el
  renderer + comando `login`, y que las credenciales **no viajen por
  `addon_command`** (HA guarda argumentos).

## ✅ 0-quinquies. Verificado en vivo (26-dic, sin navegador)

- **El catálogo no necesita navegador.** Las queries del sitio son
  *persisted queries* de GraphQL (`POST /graphql`, `extensions.persistedQuery`
  con `id`+`version:102`), y se reenvían tal cual con las cookies:
  | operación | id persistido | para qué |
  |---|---|---|
  | `SearchPageQueryResults` | `2bf091af-73ec-457e-a56a-9e66a799c5a6` | resultados de búsqueda (sección `PinotGallerySection`, 48 tarjetas con `unifiedEntityId`, carátula, año, tipo) |
  | `DetailModal` | `42535bbd-83bd-4498-8534-02516dce0ca2` | ficha (sinopsis, reparto, edad, temporadas, carátula/fondo) |
  | `GalleryPage` | `0c4094cc-2587-4364-a4ed-b686d868996c` | estanterías de browse (aún sin usar) |
  Los plantones viven en `va_nfl/ops/*.json`, volcados por
  `tools/capture_ops.py` (el capture viejo truncaba el body a 4 KB y perdía
  el id). **Ojo**: si el navegador está en el gate de perfil, el sitio solo
  dispara `CLCSInterstitialProfileGate`; con la sesión ya encaminada al
  último perfil usado, la búsqueda responde sin más.
- **Healthcheck de sesión**: `GET /browse` → 200 es miembro, 302 a
  `/login?nextpage=…` es anónimo. Una petición, sin efectos.
- **Login: verificado con cuenta real (26-dic, tarde).** El `POST /login` del
  formulario HTML **no aterriza**: con la contraseña correcta Netflix responde
  200 y la misma página. Lo que hace el sitio es CLCS — las credenciales viajan
  dentro de `POST /graphql` (`CLCSSendFeedback`/`CLCSScreenUpdate`, con el
  blob `serverState`) y por delante pasa un reCAPTCHA *enterprise* invisible
  (`www.google.com/recaptcha/enterprise/*`). Con un navegador real (Playwright
  headless, mismo Chrome) el login **funciona**: en ~12 s acaba en `/browse`
  200 y caen las cookies de miembro (`gsid`, `NetflixId`, `SecureNetflixId`).
  Ahí está el login del plugin (`Session._browser_login`): rellena la página,
  toma las cookies y el catálogo sigue siendo httpx puro, sin navegador.
  Consecuencia práctica: **hace falta un navegador en el host de VA** para
  iniciar sesión (una vez cada semanas); sin él, el plugin lo dice.
- **`netflix.com/tv2` no sirve para la ruta A**: es la mitad *humana* del
  emparejamiento de TVs; la mitad *de dispositivo* (el que genera el código)
  es el protocolo propio de las apps de TV, y en la web los endpoints vienen
  ofuscados por build (`/api/v6/<hash>/<token>`). No hay nada que reutilizar
  desde un navegador normal y corriente.

## ✅ 0-sexies. La ruta del navegador (27-dic) — Shaka + relay MSL, VIVA

El dueño pidió que el web player de VA reproduzca Netflix como reproduce
Movistar (27-dic). Dicho y hecho: **`resolve` ahora devuelve un MPD DASH y
una ruta de licencia**, y el navegador reproduce con su propio Widevine.
La ruta A (netflix.com en el navegador del render, Echo Show) sigue intacta:
el core ya bifurcaba — dispositivos webplayer van por `playback_requirements.
navigate`, el navegador va por `resolve`.

La cadena, verificada de punta a punta (Chrome local con Widevine L3,
`nf:81610575`): ficha → Play → Web → MPD por el relay del core → licencia
MSL → **960px sonando en tiempo real, seek a 600 s aterriza en 605 s**.

- **MSL (`va_nfl/msl.py`)**, portado de plugin.video.netflix (MIT): handshake
  `ASYMMETRIC_WRAPPED` con RSA propio (sin mstoken), master token ~2 semanas
  sellado en el vault (`msl_data`), ESN `NFCDCH-LX-…` generado una vez.
  Auth = las cookies NETFLIXID de la sesión del plugin.
- **Manifiesto**: MSL `licensedmanifest/1` *sin challenge* → snake_case. Los
  perfiles que traga PBCS son los `*-dash` de Kodi (H264 + heaac + webvtt);
  los `nrdjs` los rechaza con PBCS-462.
- **El DASH (`va_nfl/dash.py`) tiene su miga, todo verificado en vivo**:
  - El `sidx` de Netflix es una **variante propia**: timescale en +16,
    first_offset en +24, **recuento u32 en +28** (el estándar es u16 en +26),
    y las referencias son `(bytes, duración, flags)` — el orden del estándar
    invertido. Con las duraciones del sidx el timeline es exacto (suma
    10234.8 s = la película; contrastado contra `tfdt` de los fragmentos).
  - El audio trae el sidx **vacío**: tamaños del `ssix` (parejas
    level/size por subsegmento) y duración constante HE-AAC (2.006 s,
    verificado con tfdt: buffered 2.01 s exacto).
  - El init segment lo pide Shaka como **`<Initialization range=…/>` hijo de
    SegmentList** (el formato de los Netflix-Manifests de la era Shaka); con
    el atributo `SegmentBase@initialization` no lo ve y appenda moof sin moov
    → 3014 a cascoporro.
  - `mfhd.baseMediaDecodeTime` de Netflix es el número de segmento (no el
    tiempo): el tiempo real vive en `tfdt`. Y entre el ssix y el media del
    audio mete una caja `uuid` "Netflix" de ~97 KB que hay que saltar.
- **Licencia (`va_nfl/play.py`)**: el challenge de Shaka viaja raw por el
  relay del core → el plugin lo mete en sobre MSL (`pbo_licenses/router`,
  params con `drmSessionId`/`challengeBase64`/`xid`) → Netflix responde →
  la licencia vuelve byte a byte al CDM del navegador. **El plugin nunca ve
  claves**: es mensajero, no descifrador (la ruta C sigue aparcada).
  La licencia anterior se libera al empezar la siguiente (Netflix cuenta
  licencias concurrentes).
- **Extensión `.mpd` obligatoria** en la URL de resolve: es la señal con la
  que el relay del core sirve DASH (dash+xml + allow-list de hosts del
  manifiesto) en vez de pipearlo como binario.
- El MPD sale de ~6 MB (133 k SegmentURLs con sus rangos): se construye en
  ~2.7 s (16 cajas de índice) y se cachea con la vida del manifiesto.

## ✅ 0-septies. El gate del EOL y su forma viva (28-dic)

Tarde entera persiguiendo un `DEVICE_EOL_FINAL` en la licencia. Dos lecciones
carísimas, ambas verificadas en vivo:

1. **El CDM del perfil de pruebas estaba quemado.** El perfil Firefox de
   pruebas (`.ff-harness-profile`) había pedido cientos de licencias; su
   Widevine (`gmp/Linux_x86_64-gcc3/gmp-widevinecdm/id/…`) entró en lista
   negra y TODO challenge salía EOL, pasara el mensaje el gate o no. Con el
   perfil limpio (`ff-clean-harness`, Widevine del perfil real del dueño)
   el mismo código reproduce y hace seek. **Antes de sospechar del mensaje,
   mirar si `keyStatuses` llega a `usable` en el navegador de pruebas.**
2. **La forma viva de la licencia** (capturada con un hook sobre
   `crypto.subtle.encrypt`, que ve el envelope MSL en claro antes de
   cifrarse): headerdata `{sender, timestamp, messageid, nonreplayable:true,
   nonreplayableid:1, renewable:false, handshake:false, capabilities,
   useridtoken}`; el `useridtoken` lo emite **aleProvision** (payload
   `{"provisionRequest": "{\"ver\":1,\"scheme\":\"A128CBC-HS256\",
   \"type\":\"SOCKETROUTER\",\"keyx\":{\"scheme\":\"CLEAR\"}}"}` en el router
   `nq/msl_v1/nrdjs/pbo_tokens/^1.0.0/router?reqName=aleProvision`) y va
   ligado al `mtserialnumber` del mastertoken que lo pidió: hay que
   provisionar con el mastertoken propio (`MSLClient.provision()`), no vale
   cosechar el del navegador. La licencia añade `drmContextId` al href del
   manifiesto y la query lleva `reqId` + `mainContentViewableId`.
   El manifiesto puede llevar el challenge (`challenges.default[]`) y
   responder la licencia inline — aún no se usa inline, pero viaja.
3. **El ESN del sitio gana**: `session.client_info()` rasca de la página el
   ESN que Netflix asignó a la sesión y la identidad de UI (`uiversion`,
   `client_version`, navegador/so); un ESN auto-generado con prefijo
   inventado es un dispositivo que Netflix no conoce.
4. Caprichos del gate: declarar `compressionalgos: ["LZW"]` hace que
   responda comprimido (UnicodeDecodeError) → siempre `[]`. El 400 vacío del
   router nq es un rechazo del envelope, no un error MSL.

## 0. Hipótesis de arquitectura (lo que decide esta investigación)

El dueño quiere **lo de Movistar**: `resolve` devuelve manifiesto DASH +
`license_url` al endpoint propio del plugin, y el Shaka del web player
pede la licencia a través del relay. Con Movistar funciona porque el
licenciero de Telefónica acepta la petición Widevine cruda + un bearer.

**El problema conocido de Netflix:** su flujo de licencia no es una petición
Widevine crua. El player de Netflix envuelve todo en **MSL** (Message
Security Layer): mensajes JSON firmados con claves generadas por el cliente
en arranque de sesión, con un blob **SLD** que solo un CDM genera a partir
del PSSH propio de Netflix. Si eso sigue siendo así, el relay estilo
Movistar es imposible sin un CDM en el servidor, y las rutas reales serían:

- **A** — el renderer abre `netflix.com/watch/<id>` (el CDM y el JS de
  Netflix hacen todo; requiere cambiar el `CheckURL` del renderer y un
  perfil de cookies en el aparato).
- **C** — descifrado en el servidor (CDM L3 + MSL + HLS limpio, estilo
  `nflix`): suena en cualquier aparato, pero es el proyecto gordo.

**Pero** nada de esto está medido. El probe debe responder con datos:

- [ ] ¿El endpoint de licencia acepta una petición Widevine cruda + cookies
      (el sueño Movistar-style), o exige MSL? (probar con cuerpo basura y
      leer el error: un error MSL lo delata)
- [ ] ¿Qué formato tiene el PSSH del manifiesto de Netflix? (¿caja
      propietaria con system id Widevine `1077efec-c0b2-4d02-ace3-3c1e52e2fb4b`?)
- [ ] ¿El Chromium del Show 8 (Cocina, Widevine L3) pasa por dispositivo
      Netflix válido? (prueba manual: abrir netflix.com en el renderer con
      cookies inyectadas)

## 1. Hosts y linaje (memoria — verificar)

- `www.netflix.com` — el sitio (React/Remix desde ~2023). Las rutas
  «Remix» contestan datos de loader con `?_data=…` en JSON.
- `shakti.netflix.com` — API GraphQL con **persisted queries** (los docId
  viven en el JS del sitio y rotan; hay que capturarlos del tráfico real,
  no adivinarlos). Headers de cliente típicos: `X-Netflix.clientType`,
  `X-Netflix.navigationId`.
- `playback.netflix.com` / rutas `paths.playout*` del cachekit — la cadena
  de reproducción (manifest + licencia).
- CDN de streams: `*.nflxvideo.net` (los manifiestos suelen venir ya
  firmados por URL).

## 2. Sesión (cookies)

- No hay API de login con usuario/clave para terceros: la sesión se
  **exporta de un navegador logueado**. Cookies que importan (copiar TODAS
  del dominio `netflix.com`): `NetflixId`, `nsA`, `__Host-Netflix.session`,
  `nlbi_*`, `crn`, `flightsId`… Las vitales son las tres primeras.
- Caducidad: la sesión web aguanta semanas o meses (`NetflixId`/`nsA` caducan
  al año), pero Netflix puede invalidarla si detecta fingerprint raro (otro
  IP/UA brusco). **El probe debe usar el mismo User-Agent que el navegador
  de origen**, y en casa jugamos con ventaja: el servidor VA sale por la
  misma IP residencial que el navegador del dueño.
- **Diseño anti-pegado (pide el dueño, 25-dic)**: el pegado de cookies tiene
  que ser un evento raro, no una rutina:
  1. El plugin **sigue las cabeceras `Set-Cookie`** de cada respuesta y
     actualiza su copia de la sesión (Netflix rota varias cookies; quien
     las sigue vive tanto como un navegador).
  2. **Healthcheck** periódico (p. ej. diario, `GET /browse`): si la sesión
     muere, `/status` lo dice honrado (`logged: false` + motivo) y la SPA
     ofrece re-pegar. Nunca un fallo seco a mitad de reproducción.
  3. [ ] **Login automático cifrado** (el sueño del re-login estilo Movistar):
        proyectos como `netflix-dl` reimplementan el POST de login del sitio
        (usuario+clave → AES con clave del page → sesión nueva). Probar en
        vivo si sigue vivo; si funciona, el plugin guarda credenciales y se
        re-nueva solo de verdad.
  4. Último recurso si 3 muere: perfil Playwright headless en el servidor
     (un login interactivo único, renovación de por vida). Gordo; no
     empezar por aquí.
- [ ] Verificar: ¿sobrevive la sesión exportada a otra IP (el servidor VA)?
      (misma IP residencial que el navegador de origen — medir cuántas
      semanas aguanta sin queja)
- [ ] Verificar: ¿qué endpoint dice «estoy logueado y quién soy» sin
      adivinar docIds? (candidato: el `netflix-cachekit-data` embebido en
      `/browse`)
- [ ] Verificar: ¿qué cookies rota Netflix en `Set-Cookie` y con qué
      periodicidad? (define la lógica del punto 1)

## 2bis. Login por código de emparejamiento (la idea del dueño, 25-dic)

Hacer el quite del TV: el plugin pide un código, el dueño lo mete en
`netflix.com/tv` desde el móvil, el servidor recibe su sesión. Ventajas
frente al pegado: sesión **dedicada de dispositivo** (no compite con el
navegador del dueño, las sesiones de TV aguantan muchísimo, revocable
desde la pantalla de cuenta de Netflix), y cero DevTools.

Lo que se sabe de terceros (sin verificar aún):

- **Lado usuario** (documentado por reproducir): `POST https://www.netflix.com/tv2`
  con `flow=websiteSignUp`, `flowMode=enterTvLoginRendezvousCode`,
  `tvLoginRendezvousCode=<código>`, `isTvUrl2=true`, `action=nextAction` y
  el nonce `authURL` embebido en el HTML de `/tv2`. Éxito = redirección a
  `/browse` o a `/tv/out/success`.
- **Lado aparato** (el nuestro — LA pregunta): pedir el rendezvous code y
  pollear hasta que el usuario lo valide, recibiendo luego las cookies de
  sesión. **El detalle a medir: ¿necesita el aparato un NetflixId previo
  mintado con CDM (así arrancan las apps de TV de verdad, ver NF-MSL:
  `nfvdid` → intercambio Widevine → mintCookies), o hay variante web sin
  CDM?** Si necesita CDM, el emparejamiento cae en la ruta pesada y se
  queda como idea para una fase lejana.
- Referencias del mundillo: `NF-MSL` (emulación SHIELD Android TV completa,
  exige .wvd), `CastagnaIT/plugin.video.netflix` (Kodi; login por
  usuario/clave vía CLCS lleva años vivo — consolida el escalón 2 de la
  escalera de login).

**Escalera de login del plugin** (de mejor a peor UX):

1. Código de emparejamiento (si el lado aparato vive sin CDM).
2. Usuario/contraseña vía CLCS (auto-renovación total; frágil).
3. Pegado de cookies (suelo de emergencia; siempre funciona).

Ojo: esto resuelve **login**, no playback — un TV de Netflix también habla
MSL para licencias. La pregunta A/C del §0 es independiente.

## 3. Catálogo y metadatos (memoria — verificar)

- **Búsqueda**: `GET www.netflix.com/search/filter?q=…` (loader Remix) o
  persisted query de shakti. Debe dar: id numérico, título, tipo
  (movie/series), año, sinopsis, arte.
- **Mi lista / Seguir viendo**: bloques del `home` de Remix o shakti
  (`myList`, `continueWatching`).
- **Ficha**: `GET www.netflix.com/title/<id>` (loader Remix): temporadas,
  episodios, duraciones, subtítulos/audio disponibles, match, madurez.
- **Arte**: `img.netflix.com` / `codenetflix…` — URLs públicas sin sesión
  (verificar).
- Refs del plugin: `nfl:<titleId>` (prefijo propio, `ref_prefixes=["nfl:"]`).

## 4. Cadena de reproducción (la parte incierta — verificar a fondo)

**ACTUALIZADO 26-dic (spike MSL)**: la cadena actual del navegador web NO es
la del pymsl de 2019 (su endpoint `nq/msl_v1/cadmium/pbo_manifests` está
**muerto: 404**). La forma viva, capturada en Playwright:

1. **Manifiesto: JSON plano con cookies** — `POST /playapi/cadmium/manifest/1`
   (body verificado: viewableId, profiles, drmType widevine, usePsshBox) →
   respuesta **en claro** con audioTracks/videoTracks, URLs de CDN y el
   PSSH. Sin MSL. ✅ verificado dos veces (auto-play del navegador +
   replay del body).
2. **Licencia: MSL** — `POST /msl/playapi/cadmium/licensedmanifest/1` con
   la challenge Widevine dentro; los tokens MSL se negocian en
   `POST /nq/msl_v1/nrdjs/pbo_tokens/^1.0.0/router` (reqName=aleProvision,
   handshake con RSA del cliente — AsymmetricWrapped, sin CDM para el
   handshake).
3. **El CDM es inevitable para la licencia**: la challenge la firma un CDM y
   la respuesta viene envuelta para él. Opciones medidas:
   - `libwidevinecdm.so` de Chrome **solo exporta la API C++ nueva**
     (`CreateCdmInstance`, `VerifyCdmHost_0` — ojo: VMP) → hay que escribir
     un shim C++ (g++ y cmake listos; headers de la API en
     deadblue/chromium-cdm-proxy). El truco del host: pasar a
     `VerifyCdmHost_0` el Chrome real del disco para que la atestación
     salga como un Chrome legítimo.
   - Plan B: Android L3 con KeyDive (pide móvil rooteado).
4. [ ] Probar el shim: clientid → challenge → licencia → claves → descargar
   un segmento y descifrarlo (verificación H.264).
5. [ ] Geobloqueo: verificado de paso — todo desde la IP de casa, sin queja.

## 5. Lo que NO hay (a diferencia de Movistar)

- **Sin TV en vivo** (salvo eventos esporádicos): no hay canales ni EPG,
  no hay sección «Ahora». El plugin será movies + series puros.
- Sin catálogo anónimo: sin sesión no hay ni búsqueda (Movistar dejaba
  navegar sin login; Netflix no).

## 7. Política de perfiles (decisión del dueño, 26-dic)

**Por ahora TODO Netflix usa el perfil de Angel**: la sesión exportada viaja
ligada a su guid (el del perfil elegido, campo `pg` del NetflixId; el guid
vivo no viaja al repo),
y el plugin no ofrece cambio de perfil. El PoC-A corrió, por tanto, como
Angel. Cuando el aparato sepa discernir quién le habla (apuntado en el
TODO de techo5-adocampo), llegará el mapeo hablante→perfil (p. ej. Aidan →
Infantil) — rama futura, no atañe al MVP del plugin.

## 6. Pasos del probe (orden de ataque)

0. `probe.py pair` — **no necesita sesión**: buscar el endpoint del lado
   aparato (pedir rendezvous code + pollear). Si responde sin CDM previo,
   el plan de login del dueño (§2bis) vive y el pegado de cookies pasa a
   ser solo el suelo de emergencia. Si exige NetflixId mintado, se anota
   y seguimos con el pegado.

1. `probe.py whoami` — sesión viva, perfiles, shakti version/hash.
2. `probe.py search "<título>"` — búsqueda funcionando.
3. `probe.py list myList` / `continueWatching` — los bloques de casa.
4. `probe.py title <id>` — ficha completa de una peli y de una serie.
5. `probe.py play <id>` — hasta donde llegue: additions → playout →
   manifiesto (volcar PSSH a `probe-out/`), y el intento de licencia con
   body basura para leer el formato de error.
6. Decisión A/C con evidencia, y si el sueño Movistar-style vive, fase de
   plugin a tope.
