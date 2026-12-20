# va-pluto — Pluto TV for Video Assistant

Experimental plugin that turns [Pluto TV](https://pluto.tv) (Paramount's free,
ad-supported FAST service) into a content source for
[Video Assistant](https://github.com/adocampo/video-assistant):

| Provider | What it lists |
|---|---|
| `pluto_live` | The live channels of the market (160 in ES) with now/next EPG, searchable by channel and by what's on right now |
| `pluto_movies` | Movies on demand: the portal's real catalog as a paginated showcase (661 titles in ES, 0.1.2) + search + full ficha (synopsis, cast, rating, poster) |
| `pluto_series` | Series on demand: same real showcase (560 titles in ES) + search + ficha + episodes per season (resolving the series plays its first episode) |

**No account, no password.** Everything — live, VOD, EPG, search, streams —
works anonymously. That's the whole product: Pluto's free tier is ad-supported
and its API is built for anonymous devices.

## The deal: ads stay in

Pluto is AVOD: the ad breaks are **stitched server-side into the HLS itself**
(the stitcher inserts them as regular segments with their own
`#EXT-X-DISCONTINUITY`/`#EXT-X-KEY`; the playout session even announces them
as `adBreaks[]`). The plugin passes the master playlist through untouched —
filtering breaks would be breaking the service's contract, not a feature.
If you want zero ads, that's a different (paid) service.

## Configuration

Both options are optional, first source that provides them wins (plugin
config via `PUT /api/plugins/va_pluto/config`, or environment):

| Key | Env | Default | What it does |
|---|---|---|---|
| `country` | `VASS_PLUTO_COUNTRY` | `ES` | Market asked for (channels, EPG, VOD catalog). The stream geo-check runs where the VA server egresses. |
| `language` | `VASS_PLUTO_LANGUAGE` | `es` | Portal locale (titles, descriptions). |

## Own endpoints (`/api/x-pluto`)

| Route | What it returns |
|---|---|
| `GET /channels` | live channels with now/next EPG |
| `GET /categories` | the market's channel categories |
| `GET /channels/{videoContentId}/epg` | now/next of one channel |
| `GET /status` | version, market, boot state, token expiry, `login: false` |
| `POST /login` | always `501` with the reason — the plugin has no session (see Known limits) |
| `GET /resolve?ref=live:…` / `movie:…` / `show:…` / `ep:…` | HLS URL for one of the plugin's refs |
| `GET /detail?ref=movie:…` / `show:…` / `ep:…` | the ficha (`page=` picks a season for shows) |

## A browsing source (0.1.1+, real catalog in 0.1.2)

The providers implement `browse(query, limit, offset)` and declare `media`
(`tv` / `movie` / `show`), so Pluto shows up as a source in Navegar and as a
provider filter in Películas/Series — like va-tve. (0.1.0 shipped with
`"capabilities": {"browse": false}` following the original brief; the owner
asked for the sources on 19-dic, so the opt-out is gone.)

**0.1.2 — `browse` without a query is the portal's own catalog, not a search
slice.** Each on-demand category page of pluto.tv (Terror, Acción, Comedia…
for movies; Crimen, Realities, Series… for shows) carries a poster-grid
carousel («Comedia A-Z»…) with the whole category. The plugin reads the
page's dehydrated first page + token, walks the rest through the portal's
persisted `GetHybridCarouselData` (evidence in RESEARCH §7), and serves the
exact `[offset, offset+limit)` slice the core's paging contract asks for —
A-Z order inside each category, categories in the portal's nav order,
deduped across categories. Verified live 19-dic: 661 movies / 560 series in
ES, page 2 with zero repeats, ~7 s cold build cached 45 min. `browse` *with*
a query keeps delegating to the search. Search, playback and Discover's live
sampling work as before.

## How the Pluto API works (December 2026)

The classic public hosts the community mapped years ago (`service.pluto.tv`,
`guide-api-staging.pluto.tv`) are **dead** (NXDOMAIN). The new portal is a
Next.js app; full research with live evidence in
[`RESEARCH-pluto-api.md`](RESEARCH-pluto-api.md). The short version:

* **Session**: `GET https://boot.pluto.tv/v4/start` (anonymous) →
  `sessionToken`, a device JWT valid 24 h. The plugin refreshes it every 6 h.
* **Data**: `POST https://pluto.tv/api/tn/app-shell/graphql/` with full
  queries (anonymous, `Origin/Referer: pluto.tv`): `channels` (grid +
  `currentListing`/`upcomingListing` = the now/next EPG), `channelCategories`,
  `movieDetail`, `showHome`, `fullEpisodes`, `searchVODContent`. The showcase
  calls (`browseNav`, `GetHybridCarouselData`) ride the same gateway but only
  as **persisted documents** (`extensions.tnPersistedDocumentHash`, hashes
  from the portal's `_app` bundle — see RESEARCH §7).
* **Streams**: the playout gateway —
  live `GET ipv4.pluto.tv/api/tn/video/playout/v2/stitch/hls/channel/{videoContentId}/master.m3u8?jwt={sessionToken}`,
  VOD `…/v2/stitch/hls/episode/{contentId}/master.m3u8?jwt=…` (movies are
  stitched as episodes too). The old boot stitcher (`servers.stitcher` +
  `stitcherParams`) still answers and rides as live fallback.
* **Images**: raw CMS paths (`files/ptv/…`) become
  `https://wwwimage-us.plutostatic.tv/thumbnails/photos/w400-q80/…`.

## Trying it without installing (drop-in)

The module is self-contained: copy the file and its manifest into VA's plugins
directory and it hot-loads on the next rescan:

```bash
cp va_pluto/__init__.py   "$VASS_DATA_DIR/plugins/va_pluto.py"
cp va_pluto/manifest.json "$VASS_DATA_DIR/plugins/va_pluto.manifest.json"
```

Or install it like any catalog plugin:
`pip install git+https://github.com/adocampo/video-assistant-plugins.git#subdirectory=va-pluto`.

## Known limits

* **Geo**: verified from a Spanish IP with `marketCountry=ES`. The masters
  carry the country in the JWT; behavior from another country is untested —
  set `country` to your market and expect the catalog to follow the IP.
* **Ads**: see "The deal" above. They are part of the stream.
* **Login (fase 2, not shipped)**: a Pluto account (Auth0 + Arkose) only adds
  a watchlist/profile. Nothing here needs it; if it ever ships, it will be an
  optional config block, never a requirement. Since 0.1.3 the plugin says so
  out loud: `GET /status` declares `login: false` (the core's settings page
  hides the login section by that flag) and `POST /login` answers `501` with
  this same explanation, instead of the bare 405 a missing route would give.
* **Showcase hashes**: the poster-grid walk needs the portal's persisted
  document hashes (`PERSISTED_HASHES`). If a portal redeploy rotates them the
  showcase degrades to each category's first page (search and playback keep
  working); refresh the hashes from the portal's `_app-*.js` bundle — the
  recipe is in RESEARCH §7.

## Tests

`python3 -m pytest` — offline: the GraphQL gateway, the boot call, the portal
pages and the grid pages are mocked at their seams with trimmed live
responses (ES market, 2026-12-19) saved in `tests/fixtures/`.
