# va-tve — RTVE Play para Video Assistant

Plugin experimental que convierte Televisión Española en fuente de contenido
de [Video Assistant](https://github.com/adocampo/video-assistant):

| Proveedor | Qué lista |
|---|---|
| `tve_live` | Canales en directo (La 1, La 2, 24 h, Clan, Teledeporte, canales temáticos de RTVE Play) con EPG *ahora / después* |
| `tve_movies` | Películas del catálogo de RTVE Play (escaparate: últimas de Somos cine) |
| `tve_series` | Series y ficción (escaparate: agrupador «Series» ordenado por actividad reciente) |
| `tve_docs` | Documentales del portal, incluido el Canal ARTE |
| `tve_kids` | VOD infantil (Clan) |

## Configuración

**Credenciales myRTVE (opcionales).** El directo y el VOD público de RTVE se
sirven sin sesión; aun así el plugin soporta login con cuenta myRTVE por si
RTVE endurece el `requireLogged`. Sin hardcodear nada, en este orden de
preferencia:

1. Config del plugin (`PUT /api/plugins/va_tve/config`):
   `{"patch": {"username": "tu@mail.es", "password": "…"}}`
2. Variables de entorno del proceso de VASS (para probar):
   `VASS_TVE_USER` / `VASS_TVE_PASSWORD` (también se acepta `VASS_TVE_EMAIL`).

El login usa el mismo flujo que el portal: Gigya (`accounts.eu1.gigya.com`,
con la apiKey pública de RTVE) y las cookies de sesión que la propia web de
RTVE se pone en `.rtve.es`. Se puede forzar y consultar desde
`POST /api/x-tve/login` y `GET /api/x-tve/status`.

**Geodisponibilidad.** Los flujos HLS de RTVE están geocercados a España:
el servidor VASS debe estar en España (o salir por un túnel español).

## Endpoints propios (`/api/x-tve`)

| Ruta | Qué devuelve |
|---|---|
| `GET /channels` | canales de TV en directo con EPG ahora/después |
| `GET /channels/{permalink}/epg` | EPG (antes / ahora / después) de un canal |
| `GET /status` | versión, estado del login, credenciales presentes |
| `POST /login` | fuerza el login myRTVE con la config actual |
| `GET /resolve?ref=live:la-1` | URL HLS de un `ref` del plugin |

## Cómo funciona la API de RTVE (diciembre 2026)

* **Canales + EPG**: `api.rtve.es/api/lives/agr-directos/{1,10187}/directos.json`
  lista los directos con `idGolumi` y el `now`/`next` de la parrilla; el EPG
  fino por canal sale de `www.rtve.es/api/lives/directos/{permalink}.json`.
* **Directo**: cada canal publica su HLS en `rtvelivestream.rtve.es`. RTVE
  sirve dos variantes hermanas: `…_drm.m3u8` (FairPlay) y `…​.m3u8` **sin
  cifrar**; el plugin siempre resuelve la segunda. No requiere token.
* **VOD**: la búsqueda usa `api.rtve.es/api/search/programs?search=` (el `q`
  de la API clásica se ignora); la clasificación en películas/series se hace
  con `programType` («Contenedor Películas», «Series Diarias»…), `mainTopic`
  y géneros `GEN_CINE*`, y los episodios (o la película completa) salen de
  `programas/{id}/videos.json`. La URL de play se obtiene de la redirección
  de `ztnr.rtve.es/ztnr/{id}.m3u8`; si el destino es la variante `_drm` se
  usa la ruta gemela sin `_drm`, que RTVE sirve sin cifrar incluso en assets
  marcados `hasDRM` (verificado en diciembre de 2026).
* **Login**: Gigya → cookies `UID`, `Username`, `jwt_rtve` en `.rtve.es`
  (las mismas que se pone el portal del navegador).

## Probar sin instalar (drop-in)

El módulo es autocontenido: copia el fichero y su manifest al directorio de
plugins de VASS y se carga en caliente con un rescan:

```bash
cp va_tve/__init__.py        "$VASS_DATA_DIR/plugins/va_tve.py"
cp va_tve/manifest.json      "$VASS_DATA_DIR/plugins/va_tve.manifest.json"
```

O instálalo como cualquier plugin del catálogo:
`pip install git+https://github.com/adocampo/video-assistant-plugins.git#subdirectory=va-tve`.

## Límites conocidos

* Los directos se resuelven al master HLS «en claro»; aparatos DLNA muy
  tontos que no traguen variantes múltiples pueden atragantarse (a mejorar
  con un `?variant=` en el config).
* El VOD marcado `hasDRM` se reproduce por la ruta gemela sin `_drm` (fMP4
  limpio). Si RTVE algún día la cierra, esos títulos quedarán no reproducibles
  — el resto del catálogo seguirá igual.
* La clasificación películas/series depende de los `programType` del CMS de
  RTVE; algún programa raro puede colarse en la categoría equivocada.
