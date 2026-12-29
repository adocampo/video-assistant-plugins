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

## 4. Estado del recon

- [ ] Sesión viva obtenida (pendiente: credencial del dueño).
- [ ] Plugin cableado (session/login/provider/play).
- [ ] Prueba de reproducción real del dueño en el web player.

## 5. Decisiones de diseño tomadas

- Región configurable (`region` en el manifest, default `es`): el dueño lo
  pidió explícito — cada usuario configura su país.
- OTP: el plugin **no sortea** el SMS; pide el código una vez por la UI
  (`/api/x-prm/otp`) y recuerda el dispositivo autorizado. Si Amazon vuelve a
  pedir código, el estado lo dice claro (los fallos se ven).
