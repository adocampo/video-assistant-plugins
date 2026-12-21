# va-movistar — Movistar Plus+ for Video Assistant

Experimental plugin that turns [Movistar Plus+](https://ver.movistarplus.es)
(Telefónica's premium platform) into a content source for
[Video Assistant](https://github.com/adocampo/video-assistant):

| Provider | What it lists |
|---|---|
| `movistar_live` | The 86 channels of the platform with now/next EPG (1 h guide window), searchable by channel and by program |
| `movistar_movies` | Movies on demand: the portal's curated shelves as a paginated showcase (289 titles at capture) + search + full ficha (clean title/year, cast, poster/backdrop for TMDB matching) |
| `movistar_series` | Series on demand: same showcase (97 titles) + search + ficha with season markers and per-season episode paging (resolving a series plays its first episode) |

**It needs your account.** The catalog browses anonymously, but everything
playable is Widevine (CENC, DASH) behind a paid login: put your Movistar
Plus+ email + password in the plugin config. The login token lives 24 h with
no refresh; the plugin keeps credentials in config and re-runs the chain
transparently on any 401. Streams are geo-blocked (Spain; the account also
enforces an out-of-home cap of **2 concurrent streams** shared with your TV —
the plugin opens one session per playback, heartbeats it, and closes it on
tearDown, shutdown, or after a bounded lifetime).

## Configuration

| Key | What it does |
|---|---|
| `email` | Movistar Plus+ account (the portal login) |
| `password` | Its password |

The plugin also persists two ids it mints: `did` (the client uuid) and
`device_id` (the server-assigned playback device — see the license rules
below). Nothing else touches disk; tokens live in memory only.

## Own endpoints (`/api/x-movistar`)

| Route | What it returns |
|---|---|
| `GET /status` | version, login state (`login: true/false`, `logged`, `user`), device id, open sessions |
| `POST /login` | force the login chain (uses the configured credentials) |
| `GET /channels` | live channels with now/next EPG |
| `GET /sessions` | the account's playback sessions owned by this device |
| `DELETE /sessions/{idx}` | tear one down (frees a stream slot) |
| `GET /resolve?ref=live:…` / `movie:…` / `show:…` / `ep:…` | the playback contract for one ref |
| `GET /detail?ref=movie:…` / `show:…` / `ep:…` | the ficha (`page=` picks a season) |
| `POST /license?h=…` | **the plugin's license relay** (see below) |

Refs: `live:{Uid}`, `movie:{id}`, `show:{id}`, `ep:{showid}:{season}:{epid}`.

## The DRM contract (live-verified 21-dic, RESEARCH §9–§10)

`resolve` runs the portal's own playback chain (setUpStream → cdn-token) and
returns:

```json
{"url": "<manifest>",
 "license_url": "http://127.0.0.1:<PORT>/api/x-movistar/license?h=…",
 "keySystem": "com.widevine.alpha",
 "headers": {"x-tcdn-token": "…"}}
```

Two platform quirks shaped this, both proven against the live licensor:

1. **The licensor is stingy with tokens.** The delegated token behind a
   c-token rots in ~2 min for the licensor (stale → `4027`) and a c-token is
   **single-use** for licenses (second POST with the same one → `4006`). A
   header set frozen at resolve time can never survive until Shaka actually
   asks. So `license_url` points at the plugin's **own** endpoint: every
   license request re-mints initData → c-token (VOD) / sspToken (live)
   seconds before forwarding the CDM body to Telefónica's licensor, passing
   its answer through untouched. The core needs no new knowledge — its
   license relay just POSTs to the URL the resolve declared.
2. **A plain license request is granted exactly once per device.** Any second
   license on the same device — even different content, fresh session, fresh
   token — 400s with `4027`; the portal's own second license rides a policy
   block signed by its Nagra SDK, which a naive player cannot reproduce.
   The plugin therefore **reactivates the account device at the top of every
   resolve** (the server replaces the slot with a fresh id — the portal
   itself rotates between sessions), so each playback starts on a device
   that has never licensed anything.

Consequences worth knowing:

* **One playback at a time per plugin instance**: a second resolve rotates
  the device and the first stream's session goes with it.
* **No license renewals**: a second license request on the same device (what
  a player would do at a key rotation) 4027s. The recovery is a fresh
  resolve — the core should treat a license failure as "re-resolve the ref".
* **Live manifests carry several `default_KID`s** (one per video ladder);
  the player must stay on a single AdaptationSet — a second license request
  for the same channel 4027s.
* setUpStream answers `403/40302` when the account's 2-stream cap is full;
  the plugin's error message names the way out (close its own sessions via
  `GET/DELETE /api/x-movistar/sessions`).

## Evidence (21-dic-2026, full run in `verify` harness)

Real login (owner account) → 86 channels with EPG, 289 movies / 97 series,
search, series ficha with episodes; movie `3426541`: manifest 200 +
**Widevine license 200 (632 B)** through the relay; rewatch of the same
movie: auto-rotation → license 200 again; live LA 1: manifest 200 +
**license 200 (778 B)**; sessions verified open (`CHN`/`AST` with
`playing`) and all closed after. Offline: 28 pytest tests on captured
fixtures, no real HTTP.

## Known limits

* `stage: experimental` — the platform's DRM rules (above) are reverse-
  engineered from live traffic and can change without notice.
* The EPG window is 1 h (the portal's payload is ~4 MB/h); now/next only.
* No favorites, no downloads, no playback position sync with the portal.
* Geo: streams play where the account expects them (Spain; EU for some
  offers). The VA server's egress is what counts.
