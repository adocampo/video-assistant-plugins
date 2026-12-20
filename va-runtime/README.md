# va-runtime — Runtime TV for Video Assistant

Experimental plugin that turns [Runtime TV](https://www.runtime.tv) (Sony's
free, ad-supported FAST service) into a content source for
[Video Assistant](https://github.com/adocampo/video-assistant):

| Provider | What it lists |
|---|---|
| `runtime_live` | The live channels of the market (21 in ES) with now/next EPG, searchable by channel and by what's on right now |
| `runtime_movies` | Movies on demand: the portal's real catalog as a paginated showcase (994 titles in ES) + search + full ficha (synopsis, cast, rating, vertical poster + backdrop) |
| `runtime_series` | Series on demand: same real showcase (69 titles in ES) + search + ficha with season markers and per-season paging (resolving a series plays its first episode) |

**No account, no password.** Everything — live, VOD, EPG, search, streams —
works anonymously. That's the whole product: Runtime's free tier is
ad-supported and its API is built for anonymous devices.

## The deal: ads stay in

Runtime is AVOD: the ad breaks are **stitched server-side into the HLS
itself**. Live channels ride out of the ad-server (`stream.ads.ottera.tv`)
with their breaks already inline; VOD fichas even announce their
`ad_breaks[]` in seconds and the stream opens with Ottera's bumper. The
plugin passes the master playlist through untouched — filtering breaks would
be breaking the service's contract, not a feature. If you want zero ads,
that's a different (paid) service.

## Configuration

The one option is optional (plugin config via
`PUT /api/plugins/va_runtime/config`, or nothing at all):

| Key | Default | What it does |
|---|---|---|
| `language` | `es` | Locale asked of the portal (titles, descriptions). |

The market itself follows the **IP the VA server egresses from**: Runtime
geo-checks both the catalog (`allowed_countries`) and the stream (the signed
master is bound to the IP that asked for it). Verified from a Spanish IP;
from another country expect that country's catalog, or nothing.

## A browsing source

The providers implement `browse(query, limit, offset)` and declare `media`
(`tv` / `movie` / `show`), so Runtime shows up as a source in Navegar and as
a provider filter in Películas/Series — like va-pluto and va-tve.

**`browse` without a query is the portal's own catalog, not a search slice.**
The home of runtime.tv is a row of shelves («Nuevo en Runtime», «Las más
vistas», «Series», genre shelves…) and each shelf is a collection the API
serves whole. The plugin walks them in the portal's order with
`order=position`, splits movies from series, dedupes across shelves and
serves the exact `[offset, offset+limit)` slice the core's paging contract
asks for. The 45-min cache is what pins the order between calls — a few
shelves are randomized by the portal itself and even `order=position` moves
there (evidence in RESEARCH §2). Verified live 20-dic: **994 movies / 69
series** in ES, windows 0-60 / 60-120 / 130-155 exact with zero repeats,
~4 s cold build. `browse` *with* a query keeps delegating to the search.

**Fichas.** `detail()` ships the full block the unified templates squeeze:
title, clean `year` (the core enriches against TMDB by title+year), synopsis,
cast as a list, vertical poster **and** widescreen backdrop, age (`+16`-style
from the multi-system ratings), genres. Series fichas carry **season
markers** on every episode (`season`/`episode` from the API's `show_info`)
plus `seasons` and the `season` the page answered — the core's SeasonList
expands by them and pages **per season** (Runtime filters server-side with
`group_by=season&group_filter=N`).

**Streams.** `resolve()` returns `{url, headers}` with the master HLS, fresh
on every play: Runtime signs the master URL for the asking IP and it expires
in ~25 min, so nothing is cached — the relay's own fetches (same box, same
IP) are what the signature was minted for. Live masters carry the now-show as
title/thumbnail/description and `file: {live: true, container: hls}`.

## Own endpoints (`/api/x-runtime`)

| Route | What it returns |
|---|---|
| `GET /channels` | live channels with now/next EPG |
| `GET /channels/{videoId}/epg` | now/next of one channel |
| `GET /status` | version, language, API state |
| `GET /resolve?ref=live:…` / `movie:…` / `show:…` / `ep:…` | HLS URL for one of the plugin's refs |
| `GET /detail?ref=movie:…` / `show:…` / `ep:…` / `live:…` | the ficha (`page=` picks a season for shows) |

## How the Runtime API works (December 2026)

runtime.tv is a Drupal site over the **Ottera** platform: anonymous GETs to
`https://api-ott.runtime.tv/{action}` with two headers the portal itself
sends (`ottera-cs-auth`, a public per-site token embedded in every page, and
`ottera-referrer`). Data comes from `getconfiguration` (the shelf list),
`getreferencedobjects` (shelves, a show's episodes), `getvideosegments` (the
EPG) and `search?key=…`; the master HLS is extracted from the PlayKit JS
that `embeddedVideoPlayer` answers (`playerSources.hls = [{url: '…'}]`).
Full research with live evidence in
[`RESEARCH-runtimetv-api.md`](RESEARCH-runtimetv-api.md).

## Trying it without installing (drop-in)

The module is self-contained: copy the file and its manifest into VA's plugins
directory and it hot-loads on the next rescan:

```bash
cp va_runtime/__init__.py   "$VASS_DATA_DIR/plugins/va_runtime.py"
cp va_runtime/manifest.json "$VASS_DATA_DIR/plugins/va_runtime.manifest.json"
```

Or install it like any catalog plugin:
`pip install git+https://github.com/adocampo/video-assistant-plugins.git#subdirectory=va-runtime`.

## Known limits

* **Geo**: verified from a Spanish IP. The signed masters are bound to the
  IP that asked; behavior from another country is untested — the catalog and
  the stream both follow the egress IP.
* **Ads**: see "The deal" above. They are part of the stream.
* **Signed URL expiry**: masters live ~25 min. Every play resolves fresh;
  a session keeps running because the media playlists are either unsigned
  (live) or re-signed by the delivery lambda (VOD) on each fetch.
* **Login (fase 2, not shipped)**: a Runtime account only adds
  favorites/watchlist (the API has `authenticate` + favorites endpoints).
  Nothing here needs it; if it ever ships, it will be an optional config
  block, never a requirement.
* **The public `cs_auth_token`**: if runtime.tv ever rotates the token baked
  into its pages, the plugin's constant goes stale (401 «Signature
  invalid»). Re-read it from the HTML — recipe in RESEARCH §0.

## Tests

`python3 -m pytest` — offline: the Ottera API is mocked at its two seams
(`_get` for the JSON actions, `_get_js` for the player) with trimmed live
responses (ES market, 2026-12-20) saved in `tests/fixtures/`. The suite
refuses real HTTP by construction.
