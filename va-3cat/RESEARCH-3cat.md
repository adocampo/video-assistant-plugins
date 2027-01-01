# 3Cat (CCMA) — recon notes for va-3cat

Las reglas, las de siempre: **nada de sortear DRM** (aquí no hay ni que
sortear nada), los fallos se ven, nada de datos personales en el repo.
Verificado en vivo desde Cataluña (geo `ESPANYA`) el 2027-01-01.

## 0 · Qué es

**3Cat** (https://www.3cat.cat/3cat/) es la plataforma de la CCMA —
Televisió de Catalunya: TV3, El 33, SX3, Esport3, 324 y Bon Dia.
**Sin login y sin DRM**: HLS claro (y DASH) con geo por tramos. El
escenario es el de `va-pluto`/`va-tve`: catálogo público + streams
abiertos, el plugin es mensajero.

## 1 · Geo

- `GET https://dinamics.ccma.cat/geo.json` → `{"geo": "ESPANYA"}`.
  Valores vistos: `CATALUNYA`, `ESPANYA`, `TOTS` (internacional).
- Cada stream responde con una lista de URLs por geo; el cliente elige la
  que coincide con la suya (fallback razonable: `ESPANYA` → `TOTS`).
  Casa: geo `ESPANYA`. El Echo está en casa → misma geo, sin líos.

## 2 · Directos (verificado 2027-01-01)

`GET https://api-media.3cat.cat/pvideo/media.jsp?media=video&versio=vast&idint=<ident>&profile=pc_3cat&format=dm`

Idents que responden: `tv3`, `c33`, `sx3`, `esport3`, `324`.
(`bondia` no tiene media por este ident.)

La respuesta trae `media: [{geo, format, url}]` (HLS; con `format=dm`
también DASH etiquetado) más un mini-EPG en `informacio`:
`arafem` (lo que se emitió) y `despresfem` (lo que viene) con título,
programa, horas y caducidad. El 324 solo ofrece geo `TOTS` (abierto
mundial). TV3 en `ESPANYA` sirve `tvc-hls` (versión española); en
`CATALUNYA`, `tv3-hls`.

El master HLS es multibitrate 480p→1080p, audio Català / Versió
Original / audiodescripción y subtítulos en catalán. H.264 + AAC —
perfecto para Shaka en el Show.

Hosts: `directes3-tv-cat|es|int.3catdirectes.cat` (los viejos
`directes-tv-*.ccma.cat` aún vivos). **Usar siempre lo que dice la API,
no fijar hosts a mano.**

## 3 · Catálogo

API de bloques (los «frontals» del frontal web):

- `GET https://api.3cat.cat/v2/tot?_format=json&frontal=<bloc>&perfil=pc&per_page=N&page=P`
  - `trescat-tresplay-novtotweb` → los ~200 programas del «Tots» (A–Z),
    item `PTVC_PROGRAMA` con `nombonic` (slug), entradeta, canales,
    código ético, paginación.
  - `trescat-tresplay-carrouhome` → el carrusel de portada (destacados).
  - Otros vistos en el HTML: `...carrouapp`, `...fastchanne...`.
- Episodios de un programa:
  `GET https://api.3cat.cat/videos?_format=json&perfil=pc&ordre=capitol&origen=llistat&tipus_contingut=PPD&programatv_id=<id>`
  (el `id` sale de `programes_grec`/`programatv_id`; `tipus_contingut`
  `PPD` = programa bajo demanda).
- Destacados/radio: `GET https://api.3cat.cat/arafem?_format=json&tipus=tv|video|radio&version=1.0`.
- Búsqueda: **no hay API pública**. `v2/cerca` existe pero pide
  parámetros que nadie documenta (500 con todo lo probado); la web
  resuelve el cercador por servidor (SSR) sin exponer la ruta. El
  plugin filtra en local sobre lo que los bloques dejan ver
  (destacados + novedades, ~50 programas). Limitación conocida.
- Los bloques `v2/tot` traen mezcla de `tipologia`
  (`PTVC_PROGRAMA`, `DTY_VIDEO_MM`, `WCR_PROGRAMA`, `WCR_AUDIO_MM`,
  `DTY_DESTACAT`): el plugin solo trata como programa lo que es
  `PTVC_PROGRAMA`. Parámetros de paginación reales: `items_pagina`
  (hasta 2000) y `pagina`; `per_page`/`page` también colapsan.

## 4 · VOD (playback de un vídeo)

Mismo `media.jsp` con `idint=<id vídeo>` (los `video/<digits>` de las
URLs de 3cat.cat) → `media[]` por geo con HLS/DASH. Verificado por
streamlink/yt-dlp (extractor `CCMA` actualizado a `api-media.3cat.cat`).

## 5 · Cosas por decidir del diseño

- **Páginas del plugin**: Directes (5 canales con su EPG de un vistazo) +
  catálogo por bloques (destacados, A–Z con paginado) + ficha de programa
  con episodios. Búsqueda si se encuentra el endpoint.
- **Geo**: pedir `geo.json` una vez y cache; si la respuesta no trae la
  geo propia, decirlo claro (el fallo se ve), no callar.
- **Edat**: los `codis_etic` (CE_07, CE_12…) — mostrarlos en la ficha;
  el control parental es del VA, no nuestro.
- **Caducidad**: el VOD caduca (los `data_caducitat`); resolver en el
  momento del play, no cachear URLs.

## 6 · Referencias

- streamlink plugin `tv3cat.py` (live + VOD, mismo media.jsp).
- yt-dlp extractor `CCMA` (dominio nuevo 3cat.cat).
- gist de joanfont (api.3cat.cat/videos por programa).

## 7 · Login: el emparejamiento de TV (verificado 2027-01-02)

El portal tiene flujo de dispositivo (como Plex/YouTube TV) para las apps
de Smart TV, y es el que usa el plugin — nada de meter contraseña a mano:

- **Página**: `https://www.3cat.cat/login-tv/?a=<CODI>` — pide código de
  TV + correo + contraseña. Su lógica vive en
  `statics.3cat.cat/tv3/js/tv/login/app.min.js` (leída entera).
- **Nodo de emparejamiento**: Firebase REST abierto
  `https://apps-de-la-ccma.firebaseio.com/pairing/<CODI>.json` — PUT/GET/
  PATCH sin autenticar (las reglas lo permiten; verificado con curl).
  El dispositivo escribe `{"data": <ms>}`; la página añade `cookie` y
  espera `success`.
- **Login de la página**: Azure AD B2C ROPC — POST
  `https://registre-usuari.3cat.cat/d3ba85fd-fc05-464a-9540-545c63b2fdf5/b2c_1a_ropc_auth_1/oauth2/v2.0/token`
  con `client_id=96f86615-a9fd-4bd3-b653-e399f9f94159`,
  `grant_type=password`, scope `openid offline_access <client_id>`.
  El `id_token` trae `extension_ccmaIdint`, nombre y correo.
- **La sesión** que la página deja en el nodo: `encodeURIComponent(JSON)`
  con `a`=access_token, `r`=refresh_token, y `c/i/n/e/u` en base64
  (apellido, ccmaIdint, nombre, email, email). El plugin la parsea y la
  guarda en config (`cat3_session`).
- **Config** de CCMA de donde salen host y client_id:
  `statics.3cat.cat/js/jitpub-init.min.js` (`azureResourceHost`,
  `loginPairingB2cAppId`).

Pendiente con sesión real: qué API consume el access_token para el
progreso de visionado (candidato: `deliverty2.ccma.cat/deliverty-api`,
véase `apiDELIVERTY` en jitConfig) y la «meva llista».

## 8 · «Estic veient» — el progreso de cuenta (verificado 2027-01-02)

- **Leer**: `GET api.3cat.cat/usuaris/llistes/obtenircontinguts?_format=json
  &tipus_llista=continuareproduint&vista=HISTORIC&usuari_id=<ACCESS_TOKEN>`
  — sí, el token B2C viaja como query param (el truco de la propia librería
  `resume-media.min.js`; `uuid=` vacío, `items_pagina` hasta 200). Responde
  `{contingut_id, tc, tipologia, data_creacio}`; `tc` = segundos de
  posición (tc == duración significa visto). Títulos en lote:
  `api.3cat.cat/videos?_format=json&perfil=pc&id=<id,id,…>`.
- **Escribir**: no por web. `afegircontingut`/`esborrarcontingut` solo
  aceptan `tipus_llista ∈ {permestard, favorits, custom, newsletter}` —
  las listas de favoritos, no el progreso. El progreso lo escriben las apps
  oficiales por su API privada; `resume.js` no tiene ni un POST. La sincronía
  que puede ofrecer el plugin es por tanto **de 3Cat hacia VA** (leer y
  reanudar), no al revés.
