# RESEARCH — Prime Video (web) para va-prm

> Recon en marcha. Todo lo marcado «verificar» se comprueba en vivo antes de
> escribir una línea de producción, como en RESEARCH-disneyplus.md y
> RESEARCH-hbomax.md. Reglas de la familia: credencial una vez en VA (sellada
> en la bóveda), login invisible para los dispositivos, **nada de sortear
> DRM** (el plugin es mensajero: manifiesto + licencia), los fallos se ven,
> aislamiento de plugin.

## 0. Lo que se sabe de partida (público, a verificar)

- Web: `https://www.primevideo.com` (internacional; la geografía la marca la
  cuenta/dirección, no hay `.es` propio). Idioma/ruta local: `/-/es/…`.
- Login: redirige a `www.amazon.com/ap/signin` con el `marketplaceId` del
  país (ES: `A1RKKUPIHCS9HF`, verificar). El primer acceso desde un
  dispositivo nuevo pide **OTP por SMS** (lo confirmó el dueño): el diseño
  necesita un canal para que el dueño meta el código una vez —
  `POST /api/x-prm/otp` — y la cookie resultante autoriza el dispositivo
  durante semanas/meses.
- Sesión: cookies de `amazon.com` (`at-main-pub-*`, `csrf`) que se intercambian
  por la sesión de `primevideo.com`.
- Repro web: el reproductor web (Shaka, Widevine) pide playback a un endpoint
  tipo `spout` y licencia a otro (verificar rutas). El CDM vive en el
  navegador del player — el plugin solo re-emite manifiesto y reenvía
  licencia, igual que va-hbo.
- TMDB watch-provider de Prime Video (ES): **119** (verificar con
  watch/providers/list?watch_region=ES).

## 1. Login (verificar en vivo)

- [ ] Flujo `/ap/signin`: campos ocultos, cookies previas, POST de credenciales.
- [ ] Paso OTP: ruta de verificación, cómo saber que espera código, caducidad.
- [ ] Intercambio amazon.com → primevideo.com (qué cookies viajan).
- [ ] Qué cookie es «la joya» (equivalente al `st` de HBO) y su caducidad real.
- [ ] Señales de bot (¿403 de Akamai a httpx puro? ¿hace falta Chrome real
      bajo Xvfb como en HBO, o basta httpx?).

## 2. Catálogo (verificar en vivo)

- [ ] Búsqueda: endpoint real tras la caja de buscar de `/-/es/search`.
- [ ] Estantes/home: JSON de storefront o GraphQL (`_ap/pvd/…/graphql`).
- [ ] Ficha: `gp/video/imls/v2/metadata` u otro; qué trae (títulos, episodios,
      audio/subs, ids IMDb/TMDB).
- [ ] Paginación y límites por página.
- [ ] Perfiles: cómo se elige/enumera perfil (`site-avatars` u otro).

## 3. Playback (verificar en vivo)

- [ ] Endpoint de playback (¿`/spout/watch`?): payload mínimo, `deviceType`,
      `acceptedMediaFormats` (DASH sí; HLS no sirve con Widevine — lección HBO).
- [ ] Manifiesto: ¿URL firmada de Amazon? ¿hace falta proxiar segmentos
      (BaseURL inyectado como en va-hbo)?
- [ ] Licencia: URL, cabeceras, si viene pre-autenticada (como HBO) o hay que
      portar cookies → puerta `/license` propia.
- [ ] Audio/subs: cómo anuncia pistas el manifiesto (¿`<Label>` vacío como
      HBO? entonces `_mpd_label_tracks` del relay también las viste).

## 3b. Lo VERIFICADO en vivo (29-dic, sesión del dueño)

- **Login**: la URL de signin la publica el SPA como `CrossDomainSSOUrl` en el
  JSON de la home (amazon.es, con `openid.return_to=…eu.primevideo.com…`; los
  `&` vienen escapados `\u0026`). Flujo `#ap_email → #continue → #ap_password →
  #signInSubmit`, luego **OTP SMS** (confirmado por el dueño y visto en vivo:
  `#auth-mfa-otpcode`). Tras el código, sesión en `primevideo.com` con cookies
  `at-main-av`, `sess-at-main-av`, `session-id`, `x-main-av`… (26 en total).
  El navegador real headful basta; httpx puro para el login: sin probar (la
  puerta es amazon.es).
- **Catálogo con httpx puro y las cookies**: TODO 200.
  - Home/estantes: `GET https://www.primevideo.com/region/eu/storefront`
    (Accept: json) → `body.containers[0].entities[]`: `displayTitle`, `gti`
    (`amzn1.dv.gti.…`), `link.url` (`/detail/<ID>`), `images.cover.url`,
    `entitlementCues.entitlementType` («Entitled» = con Prime).
  - Búsqueda: `GET https://www.primevideo.com/search?phrase=<q>` → misma
    forma `body.containers[0].entities[]` (10 resultados). OJO: el parámetro
    es `phrase`, NO `field-keywords` (este redirige a storefront vacío).
    Sugerencias: `GET /api/searchSuggestions?phrase=&type=CONTENT_CARDS`.
  - Ficha: `GET https://www.primevideo.com/detail/<ID>` (Accept: json) →
    `body.atf.state.detail.headerDetail/<gti>` (título), `seasons`,
    contenedores btf («Otros clientes también vieron», colecciones).
  - Perfiles: cookie `av-profile`; la caja de perfiles vive en el nav.
- **Playback (el hueso)**: `POST https://atv-ps-eu.primevideo.com/playback/prs/
  GetVodPlaybackResources?deviceID=pvweb-<uuid>&deviceTypeID=AOAGZA014O5RE&
  gascEnabled=true&marketplaceID=A3K6Y4MI8GDYMT&uxLocale=es_ES&firmware=1&
  titleId=amzn1.dv.gti.<gti>&nerid=<nerid>` con **body JSON**:
  `{"globalParameters":{"deviceCapabilityFamily":"WebPlayer","playbackEnvelope":
  "<JWE plenjwe: A256KW/A256GCM, kid a2z+pp_enc+superdraper_p1…>"}, …}`.
  El envelope lo cifra el JS del player (clave repartida por acm
  `atvweb-player-config`/`xpPlayerconfigs`, a investigar). GET o POST sin
  envelope → 404 de CloudFront (no es TLS: GetAppStartupConfig por httpx va
  200; curl_cffi chrome tampoco pasa sin el envelope).
  - Respuesta (200, verificada con Dune desde el navegador):
    `vodPlaylistedPlaybackUrls.result.playbackUrls.intraTitlePlaylist[0].urls[]`
    = MPDs DASH (`*.vod-dash.main.amazon.pv-cdn.net/…_corrected.mpd`, cdn
    cloudfront + failover), `fullTitleDurationMs`;
    `widevineServiceCertificate.result.encodedServiceCertificate`;
    `sessionization.sessionHandoffToken`.
  - **Licencia Widevine: PROXIABLE con httpx puro** (29-dic):
    `POST /playback/drm-vod/GetWidevineLicense?deviceID=…&deviceTypeID=…&
    gascEnabled=true&marketplaceID=…&uxLocale=…&firmware=1` con el reto de
    licencia como body (octet-stream) y las cookies de sesión → con body
    basura responde **400 {"message":"Invalid"}**, no 404: la puerta está
    abierta al relay igual que en va-hbo. El CDM vive en el navegador del
    player; el plugin solo reenvía el reto y la respuesta.
  - El único hueso que queda: el **playbackEnvelope** del POST de resources
    (JWE generado por el JS del player; la clave no está en las configs acm
    — embebida en el bundle). Vías: (a) mensajero navegador — el plugin abre
    la ficha en un contexto Playwright y le roba la respuesta 200 de
    GetVodPlaybackResources (MPD + service cert + handoff); (b) RE del JS
    del envelope (limpio pero hondo).
  - **Título con Prime ≠ alquilado**: los alquilados (MI: Fallout ES) no tienen
    botón Reproducir → sin playback. Probar siempre con «Entitled» (Dune).
- **TMDB**: Prime Video ES = provider **119** (verificar aún con where).

## 4. Estado del recon

- [x] Sesión viva obtenida (login + OTP del dueño, 29-dic).
- [x] Catálogo: storefront, búsqueda (`phrase`), ficha — httpx puro vale.
- [ ] Playback: reproducir el `playbackEnvelope` (JWE) sin navegador — o, si
      no, resolver playback con un navegador frío del plugin.
- [x] Playback resuelto (29-dic): **mensajero navegador headful** — el plugin
      abre la ficha con las cookies, pulsa Reproducir y captura la respuesta
      200 de GetVodPlaybackResources. Headless NO pasa el envoltorio (como
      el login de HBO). De la respuesta: `intraTitlePlaylist` trae segmento
      «Remote» (anuncios, ignorar) y «Main» con `urls[]` (MPD), `audioTracks`,
      `defaultAudioTrackId`; el MPD se descarga luego con httpx puro (CDN
      abierto). Licencia: proxy httpx directo (arriba).
- [x] Plugin cableado (session/login/provider/play) — 29-dic, smoke en vivo:
      restore del tarro sellado, search/storefront por httpx, resolve con el
      mensajero navegador (Dune: MPD 200 por httpx, 20 pistas de audio, la
      «es-es» sin default porque el default de Prime era en-us), licencia
      reenviada (400 «Invalid» al reto basura, vía el código del plugin).
      Rutas: /api/x-prm/{status,login,logout,otp,license}.
- [x] Prueba de reproducción real del dueño en el web player — 29-dic: en
      Chrome se ve el vídeo (Dune entero, reloj avanzando; el mensajero roba
      el handoff del player y la primera licencia sale con claves usable).
- [ ] Conocido: títulos con varios PSSH Widevine distintos (varias sesiones
      Shaka → varias licencias) solo tienen handoff para la primera; las
      siguientes salen output-restricted y el reloj puede pararse (visto en
      0STPPLXZ8A6W2FKDL0TZCE8GEZ). Mitigación futura: un handoff por licencia
      (recargar el mensajero N veces) o un único PSSH unificado en el MPD.

## 5. Decisiones de diseño tomadas

- Región configurable (`region` en el manifest, default `es`): el dueño lo
  pidió explícito — cada usuario configura su país.
- OTP: el plugin **no sortea** el SMS; pide el código una vez por la UI
  (`/api/x-prm/otp`) y recuerda el dispositivo autorizado. Si Amazon vuelve a
  pedir código, el estado lo dice claro (los fallos se ven).
