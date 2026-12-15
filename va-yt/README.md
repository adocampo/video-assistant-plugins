# va-yt — YouTube for Video Assistant

Experimental plugin that turns YouTube into a content source for
[Video Assistant](https://github.com/adocampo/video-assistant) **without a
Google API key**: everything goes through [`yt-dlp`](https://github.com/yt-dlp/yt-dlp),
which is the package's only extraction dependency.

| Provider | What it lists |
|---|---|
| `youtube` | any video: search (`ytsearch`), refs `yt:<video_id>` |
| `youtube_live` | the **currently live** streams of the channels you add (24/7 radios, event channels) — they show up in the TV view as «YouTube · Live» |

The ref `yt:<video_id>` is the plugin's stable interface with the rest of the
house: when the core grows its «watch trailer» button on detail cards, it
resolves the TMDB trailer key as `yt:<key>` through this same provider.

## Configuration

All three keys are optional (`PUT /api/plugins/vass-youtube/config`, or the
form on the plugin card):

| Key | What it does |
|---|---|
| `search_language` | locale hint sent to YouTube (`hl` in the `PREF` cookie + `Accept-Language`), e.g. `es`. Empty = YouTube default. Best effort: it nudges the results, it doesn't translate them. |
| `safe_search` | `on` applies YouTube's restricted mode to searches. yt-dlp's default search *forces* censorship off, so the plugin requests the results page itself (`sp=EgIQAQ==`) with the `PREF=f2=8000000` cookie — verified to actually drop results. |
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
  (VOD and live alike), so Echo/Panel show what is actually playing, and
  VOD announces honest tracks: one muxed audio (a progressive file carries
  exactly one) plus the real subtitle list — manual tracks first, automatic
  ones filtered to the eligible languages — served as sidecar WebVTT
  (`/vod/…/subs/N.vtt`) that the web mounts as a `<track>`; dumb players
  can't display sidecar subs, so they simply play without them.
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
* Personal/domestic use: no accounts, no downloads, no DRM, no uploads.
* Age-restricted videos may fail without a logged-in account; that is
  YouTube's, not the plugin's.

## Own endpoints (`/api/x-yt`)

| Route | What it returns |
|---|---|
| `GET /status` | plugin + yt-dlp versions, config summary, lives right now |
| `GET /channels` | the live items the TV grid gets (5-min cache) |
| `GET /hls/{vid}/{tok}/master.m3u8` + `/seg` | the live relay (only Google's video hosts; the token is minted by `resolve`) |
| `GET /vod/{vid}/{tok}/media.{ext}` | the VOD relay: re-proxies the googlevideo file with the Range normalized (open-ended → bounded) and the UA/Referer applied; `?start=N` answers the cut version (TS, copy) for devices that can't jump |
| `GET /vod/{vid}/{tok}/subs/N.vtt` | one subtitle track as WebVTT, re-proxied (the timedtext origin needs the same headers as the media) |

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
