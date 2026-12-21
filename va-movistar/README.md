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
the plugin runs a strict session carousel so those two slots are never
leaked, see "The session carousel" below).

## Configuration

| Key | What it does |
|---|---|
| `email` | Movistar Plus+ account (the portal login) |
| `password` | Its password |

The plugin also persists ids it mints: `did` (the client uuid), `device_id`
(the server-assigned playback device — see the license rules below) and
`device_history` (the last devices a rotation retired, so their sessions
stay recognisable and closable). Nothing else touches disk; tokens live in
memory only.

## Own endpoints (`/api/x-movistar`)

| Route | What it returns |
|---|---|
| `GET /status` | version, login state (`login: true/false`, `logged`, `user`), device id + history, open sessions |
| `POST /login` | force the login chain (uses the configured credentials) |
| `GET /channels` | live channels with now/next EPG |
| `GET /sessions` | the account's playback sessions — **all devices** (your TV included) |
| `DELETE /sessions/{idx}` | tear one down by its index in `GET /sessions` (only sessions this plugin's devices own can close — the API enforces it) |
| `POST /stop` | tear down every session the plugin holds (each with its own device's token); the core's playback stop should call this |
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

## The session carousel (the 21-dic leak, fixed)

The account allows **2 concurrent streams** and the server is slow to GC an
abandoned one (live-verified: an orphan was still listed 70+ min after its
last heartbeat). A leaked session therefore blocks the user's own TV — and
with both slots stuffed, `setUpStream` **and `initData`** answer 403, which
is exactly how "~3 plays and then playback error forever" happened on
21-dic: the plugin rotated devices while heartbeats kept feeding sessions of
devices it no longer held tokens for, and a `DELETE` only honors the token
of the device that opened the session (RESEARCH §6). The carousel rules:

* **Every slot carries its device and that device's delegated token**; its
  teardown always `DELETE`s with it — on replacement, on stop
  (`POST /stop`), at shutdown. Verified: `GET /sessions` empty after each stop.
* **Rotation never orphans**: before the server replaces the device, the old
  device's sessions are closed with its own token; if any close fails the
  rotation is refused with an honest error instead of leaking the slots.
* **The heartbeat dies with its slot**: a session whose device is no longer
  the plugin's is never heartbeated (no more zombie keepAlives).
* **Full account = honest error**: a 403/40302 (or an initData 403, which
  means the same) names how many sessions are open, what the sweep closed,
  and to stop the other devices or wait for the server GC — never a generic
  playback error.
* **Startup sweep**: closes leftovers of the current device *and* of the
  devices a rotation retired (`device_history`): `initData` still answers
  200 for a retired device, so its orphans are closable — proven live on
  the 21-dic Nat Geo orphan (initData 200 → DELETE 204). The `DELETE`
  index is the device's **own** numeric id (a second setUp on one device
  reuses scope 0 — live-verified), not the position in `GET /sessions`;
  the plugin maps one to the other so the sweep lands even with the TV's
  sessions listed. One limit: with **both** slots already full there is no
  room to mint the retired device's token, so those wait for the GC; the
  carousel prevents that state.

The core has no play/stop hook for plugins yet: until its stop calls
`POST /api/x-movistar/stop` (requested in the INBOX), the carousel
self-heals anyway — every resolve closes the previous device's sessions
before rotating, and bounded lifetimes + the startup sweep catch the rest.

## Evidence (21-dic-2026, full run in `verify` harness)

Real login (owner account) → 86 channels with EPG, 289 movies / 97 series,
search, series ficha with episodes; movie `3426541`: manifest 200 +
**Widevine license 200 (632 B)** through the relay; rewatch of the same
movie: auto-rotation → license 200 again; live LA 1: manifest 200 +
**license 200 (778 B)**; sessions verified open (`CHN`/`AST` with
`playing`) and all closed after. Offline: 39 pytest tests on captured
fixtures + a stateful fake of the §6 semantics, no real HTTP.

Carousel (the 21-dic incident, re-verified live after the fix): 4
consecutive plays — live LA 1, VOD *La luz*, live LA 2, VOD *Outcome* —
each stopped via the plugin's stop path; after **every** stop the account's
`GET /sessions` held zero sessions of the plugin's devices (a foreign
session from another device stayed untouched, as designed). The owner's
Nat Geo orphan from the incident (device retired ~16:03) was still listed
at 17:16 — GC real > 70 min — and the sweep mechanism closed it on demand:
`initData(retired device)` → 200, `DELETE /session/0` with that token →
204.

## Known limits

* `stage: experimental` — the platform's DRM rules (above) are reverse-
  engineered from live traffic and can change without notice.
* The EPG window is 1 h (the portal's payload is ~4 MB/h); now/next only.
* No favorites, no downloads, no playback position sync with the portal.
* Geo: streams play where the account expects them (Spain; EU for some
  offers). The VA server's egress is what counts.
* The server's GC of abandoned sessions is slow (**> 70 min measured**):
  anything the plugin cannot close (a foreign device's session, or a
  retired device's when both slots are already stuffed so no token can be
  minted for it) waits for that GC. The carousel is built so the plugin
  never creates such a leak.
