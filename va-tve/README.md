# va-tve — RTVE Play for Video Assistant

Experimental plugin that turns Televisión Española (RTVE Play) into a content
source for [Video Assistant](https://github.com/adocampo/video-assistant):

| Provider | What it lists |
|---|---|
| `tve_live` | Live TV channels (La 1, La 2, 24 h, Clan, Teledeporte, RTVE Play thematic channels) with now/next EPG |
| `tve_movies` | Movies from the RTVE Play catalog (showcase: latest "Somos cine") |
| `tve_series` | Series and fiction (showcase: the "Series" group, sorted by recent activity) |
| `tve_docs` | Documentaries from the portal, including the ARTE channel |
| `tve_kids` | Kids VOD (Clan) |

## Configuration

**myRTVE credentials (optional).** Live streams and public VOD work without
a session; the plugin still supports myRTVE login in case RTVE tightens its
`requireLogged`. Nothing is hardcoded — first source that provides them wins:

1. Plugin config (`PUT /api/plugins/va_tve/config`):
   `{"patch": {"username": "you@mail.es", "password": "…"}}`
2. Environment of the VA process (for testing):
   `VASS_TVE_USER` / `VASS_TVE_PASSWORD` (`VASS_TVE_EMAIL` also accepted).

Login uses the same flow as the portal: Gigya (`accounts.eu1.gigya.com`, with
RTVE's public apiKey) and the session cookies the RTVE website itself sets on
`.rtve.es`. Force and inspect it via `POST /api/x-tve/login` and
`GET /api/x-tve/status`.

**Geoblocking.** RTVE's HLS streams are geo-fenced to Spain: the VA server
must be in Spain (or egress through a Spanish tunnel).

## Own endpoints (`/api/x-tve`)

| Route | What it returns |
|---|---|
| `GET /channels` | live TV channels with now/next EPG |
| `GET /channels/{permalink}/epg` | EPG (before / now / next) of one channel |
| `GET /status` | version, login state, whether credentials are present |
| `POST /login` | force the myRTVE login with the current config |
| `GET /resolve?ref=live:la-1` | HLS URL for one of the plugin's `ref`s |

## How the RTVE API works (December 2026)

* **Channels + EPG**: `api.rtve.es/api/lives/agr-directos/{1,10187}/directos.json`
  lists the live streams with `idGolumi` and the grid's `now`/`next`; the
  per-channel fine EPG comes from `www.rtve.es/api/lives/directos/{permalink}.json`.
* **Live**: each channel publishes its HLS at `rtvelivestream.rtve.es`. RTVE
  serves two sibling variants: `…_drm.m3u8` (FairPlay) and the **unencrypted**
  `….m3u8`; the plugin always resolves the latter. No token required.
* **VOD**: search uses `api.rtve.es/api/search/programs?search=` (the classic
  API's `q` is ignored); movies/series are classified by `programType`
  ("Contenedor Películas", "Series Diarias"…), `mainTopic` and `GEN_CINE*`
  genres, and episodes (or the full movie) come from `programas/{id}/videos.json`.
  The play URL comes from the `ztnr.rtve.es/ztnr/{id}.m3u8` redirect; when the
  target is the `_drm` variant, the twin path without `_drm` is used — RTVE
  serves it unencrypted even for assets flagged `hasDRM` (verified December 2026).
* **Login**: Gigya → `UID`, `Username`, `jwt_rtve` cookies on `.rtve.es`
  (the same ones the browser portal sets).

## Trying it without installing (drop-in)

The module is self-contained: copy the file and its manifest into VA's plugins
directory and it hot-loads on the next rescan:

```bash
cp va_tve/__init__.py        "$VASS_DATA_DIR/plugins/va_tve.py"
cp va_tve/manifest.json      "$VASS_DATA_DIR/plugins/va_tve.manifest.json"
```

Or install it like any catalog plugin:
`pip install git+https://github.com/adocampo/video-assistant-plugins.git#subdirectory=va-tve`.

## Known limits

* Live channels resolve to the plain master HLS; very dumb DLNA players that
  can't swallow multiple variants may choke (to improve with a `?variant=`
  config option).
* VOD flagged `hasDRM` plays through the twin non-`_drm` path (clean fMP4).
  If RTVE ever closes it, those titles become unplayable — the rest of the
  catalog keeps working.
* The movies/series split depends on RTVE's CMS `programType` values; the odd
  show may land in the wrong category.
