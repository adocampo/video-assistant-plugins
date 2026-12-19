# va-yt — YouTube for Video Assistant

Experimental plugin that turns YouTube into a content source for
[Video Assistant](https://github.com/adocampo/video-assistant) **without a
Google API key**: everything goes through [`yt-dlp`](https://github.com/yt-dlp/yt-dlp),
which is the package's only extraction dependency.

| Provider | What it lists |
|---|---|
| `youtube` | any video: search (`ytsearch`), refs `yt:<video_id>` |
| `youtube_live` | the **currently live** streams of the channels you add (24/7 radios, event channels) — they show up in the TV view as «YouTube · Live» |
| `youtube_sugeridos` | **Sugeridos**: the account's own TV home feed (`FEwhat_to_watch`) — YouTube's own recommended mix, ads skipped (login required) |
| `youtube_subs` | **Suscripciones**: the channels your account follows, as entities — each row opens the channel's card: its videos grid through innertube, every row with its views and the date YouTube's own words give it (see «Channel dates» below), real pages via «cargar más» (login required) |
| `youtube_wlater` | **Ver más tarde**: the whole playlist, paged through YouTube's own continuation tokens (login required) |
| `youtube_history` | **Historial**: what the account has been watching, paged. The TV feed's rows say channel and views but no date, so they honestly carry none (login required) |
| `youtube_liked` | **Vídeos que me gustan**: the liked feed, paged (login required) |
| `youtube_continue` | **Continuar viendo**: the videos left half-watched — the history rows YouTube itself marks with a resume progress; each row announces `progress_pct` (YouTube's own number) and `resume_seconds` when the tile states the duration (login required) |
| `youtube_playlists` | the account's playlists as entities (ref `pl:<browseId>`); each opens its card, whose videos page through the playlist's own continuation (login required; a source, not a hub tab) |

The ref `yt:<video_id>` is the plugin's stable interface with the rest of the
house: the core's TMDB cards offer their **Trailer** because this plugin
declares `ref_prefixes = ["yt:"]`, and the ref plays through the same
resolve/relay as anything else the plugin publishes.

## Hub sections (Ajustes → Plugins → YouTube)

The `youtube` provider declares the core's hub contract (`sections()` +
`section(id, limit, offset=0)`), so the Plugins tab shows a YouTube card
whose tabs are, in order: **Sugeridos** (the landing page — it declares
`main: true`), **Suscripciones**, **Ver más tarde**, **Historial**, **Vídeos
que me gustan** and **Continuar viendo**. Each rides the same account feed as its
provider twin — one cache, one session — and without a login each shows the
same honest `yt:login` row. An apartado that can't be read answers with the
reason (the core turns it into a clear 404) — never a grid padded with loose
videos.

Rows that carry YouTube's own resume mark announce **`progress_pct`** (the
tile's `percentDurationWatched`, verbatim) and, when the tile also states
the duration, **`resume_seconds`** (pct × duration — where YouTube itself
would resume). A row without the mark announces nothing: the core paints no
bar and plays from zero. The core paints the bar and resumes through the
`start=` the relay already honors (contract in the core's INBOX, 18-dic).

With the **`discover_continue`** checkbox ON (default **off**) and a live
session, the Continuar viendo section declares `"discover": true` in
`sections()` — the signal for the core to mount those rows in Discover's
continue-watching row. Off (the default) the flag doesn't exist and
Discover never sees the plugin.

The personal sections declare **per-row actions** (the core's mutation
contract), all riding the single `POST /api/x-yt/section/mutate` route below
with the unsubscribe's discipline (verification by re-reading YouTube through
no cache, `dry_run` that sends nothing): Ver más tarde offers *Quitar de Ver
más tarde*, Vídeos que me gustan offers *Quitar «me gusta»*, Historial offers
*Quitar del historial* (0.14.0: the tile's own feedbackEndpoint token →
`/feedback`), Continuar viendo offers *Quitar de Continuar viendo* (0.14.0:
the TV bookkeeping finishing the video — the section is the half-watched
tiles), and every section whose rows are plain videos (Sugeridos, Historial,
Continuar viendo) offers the two ADDs — *Me gusta* and *Añadir a Ver más
tarde*. The video card (`detail()`) announces the same two ADDs as its own
`actions` (pseudo-section `detalle`, contract proposed to the core 19-dic).

The manifest declares `capabilities: {"browse": false}`: YouTube is searched
and played, not navigated, so it stays out of Navegar, the «add source»
popup and the provider filters (`/api/plugins/browse/youtube` answers 404).
Search, playback and the Discover «Ahora» row are untouched.

## Login (optional, TV-code style)

The personal providers need a signed-in session, and the plugin gets one
without ever seeing your password: the **OAuth device flow**, the same one a
television runs.

1. `POST /api/x-yt/login/start` → `{url, code}` — the core shows the code.
2. You open that URL (youtube.com/activate works too) on any other screen and
   type it.
3. `GET /api/x-yt/login/status` (or `POST /login/finish` to poll now) flips to
   `authorized` when Google confirms; the plugin then trades the token for
   the account's **web cookies** and stores them as a `cookiefile` for
   yt-dlp — extraction behaves exactly like a signed-in browser tab.

`POST /api/x-yt/logout` clears the session. `GET /api/x-yt/status` carries
`logged`/`user`/`login_error` for the core's source card — and it also
**drives the flow**: the generic convention (POST /login + status polling)
is all some screens call, so the status poll is what asks Google for the
token once the code has been typed. Every explicit `POST /login` starts a
**fresh** code: a retry never re-offers one Google already burned. Without a
session each section grid shows one honest row pointing at the login button
instead of pretending to be empty. The OAuth client is the public one from
YouTube's own TV app (nothing to register).

**What the token buys (and what it doesn't, since late 2025):** Google's
`get_cookies` exchange no longer trades a TV token for a web session — it
answers with visitor crumbs behind a consent redirect. So the personal
feeds ride the path the TV app itself rides: **innertube browse with the
token as the TVHTML5 client** — the home feed (`FEwhat_to_watch`, the
Sugeridos), subscriptions (`FEsubscriptions`), history (`FEhistory`),
watch-later (`VLWL`) and liked (`VLLL`) come back as playable tiles. The
account's own uploads have no TV browseId and the section is gone (owner's
18-dic lot): until Google returns the exchange, or a manual cookie import
ships, the plugin never stores the visitor crumbs as if they were a session.

## Multiple accounts

The plugin keeps a **list** of Google accounts (`yt_accounts` + `yt_active`
in its config); the active one authenticates every feed, section and play.
A `POST /login` while already signed in is how you **add** one: the flow
completes into a new entry, the stored ones ride untouched, and the new one
takes the wheel. `GET /accounts` lists them (name, active, whether real
cookies came with the session), `POST /accounts/active {"id":…}` switches,
`POST /accounts/remove {"id":…}` forgets one (removing the active hands the
house to the next survivor). `POST /logout` clears every account at once.
A pre-0.7 single session migrates on first read into account one — tokens
and cookies intact, no re-login.

## Configuration

All keys are optional (`PUT /api/plugins/vass-youtube/config`, or the
form on the plugin card):

| Key | What it does |
|---|---|
| `search_language` | locale hint sent to YouTube (`hl` in the `PREF` cookie + `Accept-Language`), e.g. `es`. Empty = YouTube default. Best effort: it nudges the results, it doesn't translate them. |
| `safe_search` | `on` applies YouTube's restricted mode to searches. yt-dlp's default search *forces* censorship off, so the plugin requests the results page itself (`sp=EgIQAQ==`) with the `PREF=f2=8000000` cookie — verified to actually drop results. |
| `sync_watched` | `on` (**default**): every video played through VA is marked watched on the YouTube account (the TV app's own bookkeeping: a downgraded-TV-client `/player` mints the account session, then the playback + watchtime pings with `final=1` record it — fire-and-forget, a sync failure never touches the play). `off` keeps plays private from the account. |
| `discover_continue` | `off` (**default**): the half-watched list stays inside the plugin's tabs. `on`: the Continuar viendo section declares `discover: true` so the core can mount those rows in Discover's continue-watching row (needs a logged-in session; without it the flag doesn't appear). |
| `channels` | comma-separated channel URLs or `@handles` for the live provider, e.g. `@LofiGirl, https://www.youtube.com/@NHK`. |

## How it works (December 2026)

* **Search**: `ytsearchN:query` with `extract_flat` — id, title, duration,
  channel, thumbnails and `live_status` without touching the player API.
  Results are cached 1 min.
* **VOD playback**: the best **progressive** (muxed) mp4 (h264+aac — what
  ExoPlayer and the Echo Show's ffmpeg digest) served through the plugin's own
  relay (`/api/x-yt/vod/…`). Two reasons not to hand the raw googlevideo URL
  to a player: devices can't put `User-Agent`/`Referer` on a stream, and
  googlevideo answers **403** to a request with no Range or an open-ended
  `bytes=0-` — exactly what ffmpeg and ExoPlayer send (only bounded ranges go
  through, and a Range over ~3-4 MB is a 403 too, verified December 2026).
  The relay normalizes every request to a bounded range (probing the file
  size once) and stitches the answer from 2 MB upstream fetches paced to
  ~2x the stream's bitrate — a browser-shaped footprint is what keeps
  Google's per-IP bucket calm; a greedy download-like burst gets 403'd for
  minutes. It carries the headers itself.
  Resolution cache 1 h (the URLs Google hands out expire in ~6 h).
* **Live playback**: YouTube live has no muxed format — its HLS master
  (with audio renditions, up to 1080p) is served through the plugin's own
  mini-relay (`/api/x-yt/hls/…`), because the core's relay only follows the
  host of the resolved URL and Google's segments live on other
  `*.googlevideo.com` hosts. **This needs `VASS_PUBLIC_URL`** (the core's own
  public URL) to be set in the VA process.
* **Live listing**: each configured channel's `/streams` tab as a flat
  playlist, keeping the entries with `live_status == "is_live"` (the `/live`
  tab is a single-video redirect: flat mode returns no playlist there).
  Cached 5 min. No EPG: the «now» is the live's own title.
* **What the device sees**: `resolve` announces `title`/`thumb`/`duration`
  and the watch page's own `description` (capped at 4000 chars — the core
  paints it in the ficha), so Echo/Panel show what is actually playing, and
  VOD announces honest tracks: one muxed audio (a progressive file carries
  exactly one) plus the real subtitle list — manual tracks first, automatic
  ones filtered to the eligible languages — served as sidecar WebVTT
  (`/vod/…/subs/N.vtt`) that the web mounts as a `<track>`; dumb players
  can't display sidecar subs, so they simply play without them. When the
  extraction carries an HLS master, resolve also announces `qualities`
  (`[{"q": 240, "label": "240p"}, …]` — only the heights the relay really
  offers): the core hangs its resolution selector on that list and rides
  the choice back as `?q=` on the master URL.
* **The ficha knows its channel and its file (0.10.0)**: every resolve (and
  the video detail) announces `channel_ref` (`ch:UC…`, the same ref the
  Suscripciones grid mints) and `channel_name` when the extraction knows
  them — the core paints the uploader's name clickable and opens that
  channel's card (owner's 18-dic lot). And `file` carries what the file
  really is for «Detalles del archivo»: `duration`, `resolutions` (the
  heights actually offered, best first), `video_codec`/`audio_codec`
  (normalized labels — `H.264`, `AAC` — free from the formats already
  fetched), `container` (`hls`/`mp4`/…), `size_mb` when the format knows
  it, and `live: true` for a live. Every key is optional and nothing is
  invented: what the extraction doesn't know isn't announced, and the core
  hides what isn't there.
* **Channel dates (0.8.4)**: every row carries the date YouTube's own words
   say for it — the owner's rule, twice on 17-dic. The words are buckets
   («hace 1 mes» is a 30-day window, «hace 1 año» a whole year: Charisteas
   #141..#112 really span oct-2025..mar-2026 yet all say «hace 1 año», and
   no client — WEB, MWEB, TV, search, even youtube.com's own HTML — says
   more per row), and the approximation is accepted on purpose: the bucket's
   newest day becomes the row's date. What must never happen again is the
   first capture — 40 rows sharing «17 de diciembre de 2025» — so runs of
   rows sharing a bucket are **re-spaced across the bucket's own window**
   (step = window/(k+1), capped at a week): a 30-day window holding 5
   weekly rows spaces them ~5 days; the grid is strictly decreasing at the
   channel's rhythm, across page borders too. On top: the channel **RSS
   feed** (one cheap cached request) states the exact publish time of the
   latest 15 uploads — those rows carry the true day and anchor what
   follows; absolute words («13 de nov. de 2025») are exact wherever they
   appear; a final pass guarantees no row repeats or outdates its
   predecessor. Absence only where a row literally carries no date words.
   Verified live on Charisteas p1–3: 90/90 rows dated, strictly decreasing,
   ~7-day rhythm (RSS days exact against yt-dlp; bucket days inside
   YouTube's own window). A tripwire logs if ≥12 rows ever share one date.
* **Personal hub mirrors YouTube (0.9.0, reorganized 0.12.0)**: the hub's
   apartados are YouTube's own surfaces in YouTube's own words. The 0.9.0
   set (Pódcasts, Listas, Tus vídeos…) shuffled in the 18-dic lot: the tabs
   are now the owner's six — Sugeridos (landing), Suscripciones, Ver más
   tarde, Historial, Vídeos que me gustan, A media — and the paged feeds
   ride the TV client's own continuation tokens: page 0 browses, page N
   replays the token page N-1 left behind, so «cargar más» brings the
   feed's real next videos instead of stopping at fifteen — and every tile
   row carries its views and date from the tile's own words (the same
   reader the channel grid uses; shorts included, they ride a
   reelWatchEndpoint). Playlists stay a source (ref `pl:VL…`, each opening
   its own card) without a tab of their own.
* **The 0.12 hub: real Sugeridos, honest A media, row actions, watched
   sync (owner's 18-dic lot)**:
   - *Sugeridos* was empty because its cookie path (`/feed/recommended`)
     answers nothing for a device-flow session; the TV home browse
     (`FEwhat_to_watch`) is live with the same bearer (probed 18-dic) and
     is what the section rides now — with the home's ad slots skipped.
   - *A media* is back as its own apartado, this time on YouTube's own
     signal: the TV history tiles carry `percentDurationWatched` on the
     half-watched rows (probed 18-dic), so the section is exactly those
     rows — no continue-watching browseId exists on the TV client (every
     candidate answered 400).
   - *Row actions* ride one route (`POST /section/mutate`, see below):
     unlike is `like/removelike` verified by re-reading the like button
     from `/next`; quitar de Ver más tarde finds the row's own
     `playlistSetVideoId` in the watch-later pages and removes with
     `browse/edit_playlist` `ACTION_REMOVE_VIDEO`, verified by re-reading
     the list. A row whose setVideoId the client won't hand over is said
     honestly — no POSTing guesses.
   - *Watched sync* (`sync_watched`, default on): a successful resolve
     fires `/next` + `isVideoWatched` in the background — idempotent,
     deduped per video per 6 h, and silent by design: its failure never
     reaches the play or the answer. (Honest correction, same 18-dic:
     the re-check proved this wire dead — the TV bearer's `/next` answers
     200 but never marks. Replaced in 0.13.0, see below.)
* **Continuar viendo (0.13.0, owner's 18-dic refinement)**: the apartado
   «A media» — our words — becomes **Continuar viendo**, YouTube's own
   name for the surface it mirrors (id `continuar-viendo`). Every row the
   TV tile marks now announces its progress: `progress_pct` is the tile's
   `percentDurationWatched` verbatim and `resume_seconds` (pct × duration,
   where the tile states the duration) is exactly where YouTube resumes —
   a row without the mark announces nothing. The same marks now ride every
   TV feed page as it's built, so Historial rows carry them where the tile
   carries them. The **`discover_continue`** checkbox (default off) lets
   the owner opt the section into the core's Discover continue-watching
   row via `"discover": true` on the section declaration — off, the flag
   doesn't exist. And the watched-sync got the verification it was
   missing: it **failed and got fixed**. The 0.12.0 `/next` ping answers
   200 but never marks (the TV bearer's `/next` is a read in practice).
   The wire is now the TV app's own bookkeeping: `/player` with the
   *downgraded* TV client (TVHTML5 5.x + old Cobalt UA — the only TV
   client that hands out `playbackTracking` without a BotGuard poToken)
   mints the account session (`ei`/`vm`/`of`), then a playback ping (a
   lone watchtime ping is silently ignored) and a watchtime ping with
   `final=1` record the view. Proven live 18-dic through the plugin's
   own `_mark_watched`: history tiles moved 10 %→100 % and 93 %→100 %,
   and the marked video leaves the continue-watching feed.
* **The 19-dic lot (0.14.0)**: three things. *The ceiling is the source's*:
  the relay used to cut every VOD master at 720p (three places, all ours),
  so no device could ever watch 1080 — now every h264 rung stays and the
  VP9/AV1 rungs above the tallest h264 ride along (YouTube's 1440p/4K are
  VP9-only; verified live against a real master: served ladder
  [144…1080 h264, 1440, 2160], real 1080p segments flowing through the
  relay). The `?q=` floor still decides the oven's entry point. *Four new
  row actions*: quitar del historial (every FEhistory tile carries its own
  removal as a feedbackEndpoint token — 15/15 of a live page; `/feedback`
  honors it, `isProcessed` is the yes), quitar de «Continuar viendo» (the
  0.13.0 bookkeeping finishing the video: 100 % is out of the 0<pct<100
  filter), and the two ADDs — *Me gusta* (`like/like`, the counterpart of
  removelike) and *Añadir a Ver más tarde* (`edit_playlist`
  ACTION_ADD_VIDEO — the history tiles' own menu action). The ADDs are
  idempotent (already there answers verified without sending) and ride
  Sugeridos/Historial/Continuar viendo plus the ficha (`detalle`). *The
  unlike bug got fixed*: the second unlike re-read the section's cached
  pages, still saw the row, and honestly reported "sent but still there"
  for a change that HAD landed — now every mutation's verification purges
  the feed's pages and walks before re-reading, and gets one
  invalidate-and-retry before admitting a miss.
* **The 19-dic street evidence (0.14.1)**: the owner tested in the hot and
  caught what endpoint-existence probes cannot: a 200 that changes nothing.
  Live round-trips on the real account (state restored after each) found
  the two real bugs. *The WL ADD field*: `edit_playlist` ACTION_ADD_VIDEO
  with `videoId` answers STATUS_SUCCEEDED and adds **nothing** — the TV
  tiles' own menu uses **`addedVideoId`**, and with it the video enters the
  list (live-proven add→verify→remove→verify). *The unlike's verification
  source*: the `/next` button flipped honestly while the section's cached
  VLLL pages served the old list on reload — the video «came back». Now
  every mutation verifies against the section's own list (VLLL for
  like/unlike, VLWL for watch-later, FEhistory for history/continue):
  purge pages and walks, re-scan, and YouTube's own 2–5 s write lag gets
  two retries before a false. Also proven live: `/feedback` with a real
  tile token (isProcessed:true, tile gone), removelike/like landing in
  VLLL, and the TV's VLWL NOT being sorted by add date (a fresh row can
  sit pages deep — the verification scans the whole list).
* **Seek**: the relay stitches from any Range offset, so a player that
  seeks natively (ExoPlayer, ffmpeg, the browser) just re-opens with
  `Range: bytes=N-` and lands where it asked. A dumb device without a seek
  command gets the relaunch cut: the same media URL with `?start=N` is
  index-seeked by ffmpeg (`-ss` before `-i`, copy, TS out) — no re-encode.

## Honest limits

* **If YouTube tightens extraction, the answer is updating yt-dlp** — that is
  the deal of a no-API-key design:
  `pip install -U yt-dlp` in VA's venv (or «Update» from the marketplace once
  the catalog carries the bump). The plugin never fights the core.
* One-URL playback means **progressive quality** (itag 18/22 — usually 360p,
  sometimes 720p). The higher runtimes are DASH with video and audio split,
  and a single URL can't carry both. When the default clients stopped giving
  progressive formats for some videos, the resolver retries with the
  `android_vr` client. Live is the exception: its HLS master goes up to
  1080p with audio.
* Personal/domestic use: the optional login reads your own feeds
  (subscriptions, home feed, watch-later, history, liked, half-watched) —
  no downloads, no DRM, no uploads. The writes are the owner's explicit
  ones: `POST /unsubscribe` (leaving a channel), `POST /section/mutate`
  (the row actions above — only when the core's row button is pressed) and
  the watched-sync the `sync_watched` setting turns on. Each
  one carries the verification above; nothing else ever touches the
  account.
* Age-restricted videos may fail without a logged-in account; with the TV-code
  login they start working — that is YouTube's, not the plugin's.

## Own endpoints (`/api/x-yt`)

| Route | What it returns |
|---|---|
| `GET /status` | plugin + yt-dlp versions, config summary, lives right now, `logged`/`user`/`login_error`, and the account list (`accounts`/`active`) |
| `POST /login/start` · `GET /login/status` · `POST /login/finish` · `POST /logout` | the TV-code login flow (see above); `POST /login` is the core's generic convention and answers 425 with the code in the message — and when a session exists, it starts the flow that ADDS another account |
| `GET /accounts` · `POST /accounts/active` · `POST /accounts/remove` | the multi-account list, switch and forget (see above) |
| `GET /channels` | the live items the TV grid gets (5-min cache) |
| `GET /hls/{vid}/{tok}/master.m3u8` + `/seg` | the live relay (only Google's video hosts; the token is minted by `resolve`). `?q=<height>` on a VOD master lifts the entry point of the ladder: the first variant becomes the lowest one at or above that height — the core's oven maps the master's first variant. The default floor is **360** (the Show-5 trial, December 2026: the little Show digests 360 without blinking; `?q=240` stays the honest retreat) |
| `GET /vod/{vid}/{tok}/media.{ext}` | the VOD relay: re-proxies the googlevideo file with the Range normalized (open-ended → bounded) and the UA/Referer applied; `?start=N` answers the cut version (TS, copy) for devices that can't jump |
| `GET /vod/{vid}/{tok}/subs/N.vtt` | one subtitle track as WebVTT, re-proxied (the timedtext origin needs the same headers as the media) |
| `POST /unsubscribe` | **a mutation** (owner's 18-dic lot): `{"channel": "ch:UC…", "dry_run": bool?}` unsubscribes the active account from that channel through innertube (the browser's own endpoint, the TV token as auth). Strict contract: the channel must be in the subscription list (404 otherwise), and the answer carries `verified` — the list re-read from YouTube after the call, the channel gone. `dry_run` proves the wiring without sending a byte. Errors: 400 no session/bad ref, 404 not subscribed, 502 YouTube refused |
| `POST /section/mutate` | **the row actions** (the core's mutation contract): `{"section": "ver-mas-tarde"|"me-gustan"|"historial"|"continuar-viendo"|"sugeridos"|"detalle", "ref": "yt:<id>", "action": "remove"|"unlike"|"like"|"watch-later", "dry_run": bool?}` — the section declares which actions it offers (see the per-row actions above). One route for every declared mutation, same discipline as the unsubscribe: the browser's own innertube action (`like/removelike`, `like/like`, `browse/edit_playlist` with the row's own setVideoId, `/feedback` with the history tile's own token, the watchtime bookkeeping for continue-watching), `verified` from a fresh re-read of the **section's own list** (VLLL / Ver más tarde / history) through **no cache** — pages and walks purged first, YouTube's own 2–5 s write lag gets two retries before a false; only `true` removes the row from the grid, `dry_run` sends not even a read. The ADDs (`like`, `watch-later`) are idempotent: already there answers verified `true` with `sent: false`. Errors: 400 no session / section doesn't declare the action / bad ref, 404 the row isn't in the section, 502 YouTube refused or won't hand the row's own id |

## Installing

From the catalog (VA Settings → Plugins), or by hand:

```bash
pip install "git+https://github.com/adocampo/video-assistant-plugins.git#subdirectory=va-yt"
```

Drop-in for development (hot-rescan, no restart):

```bash
cp vass_youtube/__init__.py       "$VASS_DATA_DIR/plugins/vass_youtube.py"
cp vass_youtube/manifest.json     "$VASS_DATA_DIR/plugins/vass_youtube.manifest.json"
```

## Tests

```bash
cd va-yt && python3 -m pytest
```

yt-dlp is mocked at the single extraction seam: the suite runs offline and
covers search items and refs, the safe-search URL, headers that travel, the
resolve cache, the live flat listing (empty config contributes nothing; one
entry per video_id), the HLS rewrite relay and the VOD relay's range
normalization.
