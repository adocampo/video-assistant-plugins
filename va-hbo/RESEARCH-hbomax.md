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

## 3 · Estado

- [x] Esqueleto v0.0.1: bóveda, provider frío (hbo_movies/hbo_series),
  puerta /status /login /logout, scrub de contraseña del KV. Tests 4/4.
- [ ] Recon de login (Playwright) — **espera credenciales del dueño**.
- [ ] Recon de catálogo.
- [ ] Recon de playback (manifiesto + licencia).
- [ ] Cableado: estanterías, búsqueda, ficha, resolve + /license.
