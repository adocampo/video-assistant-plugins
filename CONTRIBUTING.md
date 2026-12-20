# Contributing a plugin

A plugin adds content (or anything else VA can use) **without the core ever
knowing your plugin exists until it loads**. The rule that governs everything:

> A broken plugin adds zero functionality — and zero dysfunction, too.

The core never calls plugin code directly: every call goes through the
dispatcher in `vass/plugins.py`, with try/except, a timeout and a circuit
breaker. If your plugin explodes, it shows as `failed` in `/api/plugins` and
the rest of the system doesn't notice.

The full contract lives in
[`docs/plugins.md`](https://github.com/adocampo/video-assistant/blob/rebranding/docs/plugins.md)
in the Video Assistant repo (on the `rebranding` branch until it merges);
this guide is self-contained for the common case: a content provider.

## Anatomy of a plugin

A plugin is a Python package (or a single `.py` file) that exposes
`register(api)`. The `api` object is its only surface to the core:

| Method | What it does |
|---|---|
| `api.add_provider(provider, timeout=15)` | searchable/playable content |
| `api.add_router(router)` | your own FastAPI endpoints (relays, login, status) |
| `api.on_startup(fn)` / `api.on_shutdown(fn)` | background tasks (sync, healthchecks) |
| `api.config()` / `api.set_config(patch)` | your plugin's persistent config (own KV) |

`register` may be sync or async. Everything runs under timeouts: 30 s for
load/start/shutdown, 15 s per provider call (configurable per registration).

## The provider contract

```python
class Provider:
    id: str      # unique across all of VA, e.g. "youtube"
    title: str   # name shown in the UI

    async def search(self, query: str, limit: int) -> list[dict]: ...
    async def resolve(self, ref: str) -> dict: ...
```

* Each search item is a dict with at least `{"ref": str, "title": str}`.
  `poster` — and anything else you like — is passed through to the UI as-is.
  For live TV, items may also carry `live: True` and an `epg` block
  (`{"now": {...}, "next": {...}}`) so the TV view can show the guide.
* `ref` is **opaque to the core**: you mint it in `search` and only you
  interpret it in `resolve`.
* `resolve` returns `{"url": str, "headers": {...}?}` — what a player needs
  to swallow. VA relays the stream, so geo-blocks and UA checks are solved
  server-side, not on the TV.

### Minimal example

```python
class HolaProvider:
    id = "hola"
    title = "Greetings"

    async def search(self, query, limit):
        return [{"ref": f"hola:{query}", "title": f"Hello, {query}!"}]

    async def resolve(self, ref):
        return {"url": f"say:{ref.split(':', 1)[1]}"}

def register(api):
    api.add_provider(HolaProvider())
```

[`va-hello/`](va-hello/) is this example as an installable package — copy it
as your starting point.

### The wider contract (browse, detail, media)

`search` + `resolve` is the floor, not the ceiling. A content provider that
wants to be a full citizen of the UI adds three more things — the canonical
contract for all of them lives in
[`docs/plugins.md`](https://github.com/adocampo/video-assistant/blob/rebranding/docs/plugins.md)
in the core repo; this is the map, not the territory:

* **`media`** — a class attribute (`"tv"` / `"movie"` / `"show"`): what the
  provider's items are, so the Movies/Series grids know where to place it.
* **`browse(query, limit, offset=0)`** — the navigable catalog. The core
  pages it (`GET /api/plugins/browse/{provider}`): `offset` is the third
  positional with a default, the order must be stable between calls, and the
  slice must be the exact `[offset, offset+limit)`. **An empty query is the
  real showcase** — the portal's own shelves/grids, never a search slice
  (the search is for queries only; `va-pluto` and `va-runtime` are the
  working examples of walking a source's shelves into stable windows).
* **`detail(ref, page=0)`** — the ficha the unified templates squeeze: title,
  clean `year` (the core enriches against TMDB by title+year), synopsis,
  cast as a **list**, vertical `poster` and `backdrop`, `age`, `genres`;
  for series, `episodes[]` with `season`/`episode` markers plus `seasons`
  and the `season` a page answered (SeasonList expands and pages by them).
* **`capabilities`** in the manifest — only opt out of being a navigable
  source (`{"browse": false}`) if the content genuinely can't be browsed
  (the va-yt case). A source that can browse, browses.


## Two ways to load

1. **Entry-points** (how published plugins ship): in your package's
   `pyproject.toml`:

   ```toml
   [project.entry-points."vass.plugins"]
   vass-youtube = "vass_youtube"
   ```

   Users `pip install` your package into VA's venv (or install it from the
   catalog, which does exactly that) and restart.

2. **Drop-in** (best for development): a `*.py` file in
   `<VASS_DATA_DIR>/plugins/`, picked up by a rescan — no pip, no restart.
   Its manifest goes next to it as `<stem>.manifest.json`.

## The manifest

A packaged plugin carries a `manifest.json` **inside the package**:

```json
{
  "domain": "vass_hello",
  "name": "Hello World",
  "description": "Turns any search into greetings.",
  "version": "0.1.0",
  "provides": ["search"],
  "stage": "experimental",
  "documentation": "https://…/README.md"
}
```

`domain` must match the entry-point id. The manifest `version` wins over
`__version__`. An invalid manifest is ignored with a warning — it never
breaks the plugin.

## The icon

A plugin that wants a face ships **one square PNG** inside the package and
names it in the manifest:

```json
{ "icon": "icon.png" }
```

The policy the core's installer enforces (`vass/plugins.py: icon_problem`):

* **PNG**, **square**, and at an **accepted resolution: 240×240 or 512×512**.
  Anything else (non-square, wrong size, not a PNG) is **rejected** at
  install/update with a clear message; the plugin still installs and rides
  the neutral puzzle glyph until the art is fixed.
* Ship **one master square** — the core **scales it itself** to every size
  it uses (the corner badge on a card, the source row, the plugin card, the
  TV legend). Never a set of sizes: the core defines sizes and embedding,
  the plugin defines the brand, and neither crosses over.
* The catalog entry repeats the art as an absolute `icon` URL (the raw file
  on this repo) so marketplace rows wear the brand **before** install.

`python3 check_icons.py` (repo root) validates every plugin here against the
policy — the same rules the installer applies. Run it before the PR.

## What a plugin must NOT do

* Touch core internals: you only know the `api` object, scoped to your id.
* Steal another plugin's id, or register a duplicate `Provider.id` (both are
  rejected).
* Hang the event loop with long synchronous code — use the startup hooks and
  your own router; the provider contract is 100 % async.
* Assume it can't fail: 5 consecutive failures trip the circuit breaker and
  your plugin goes `failed` until a half-open retry (60 s later) succeeds.

## Getting into the catalog

1. Build and test your plugin against a running VA (drop-in is fastest).
2. Open a PR here adding your entry to `catalog.json`:
   * if the code lives in this repo, add a folder per plugin (see `va-tve/`)
     and point `pip` at `git+https://github.com/adocampo/video-assistant-plugins.git#subdirectory=your-pkg`;
   * if it lives in your own repo, point `pip` (and `documentation`) there.
3. Say in the PR what it does and how you tested it. The catalog is curated:
   entries are reviewed for the contract above and for honest `stage`
   labelling — start at `experimental` unless it's proven.

The `description` you write is what every user sees in the VA UI, in the
language of the catalog.

## Deploying: push before anyone can click «update»

**Rule: every commit that gets deployed to a live server must be pushed to
`origin/main` immediately after the deploy** — same session, no exceptions.

The human update path (HA add-on → catalog → `git+GitHub`) installs whatever
`origin/main` says. If the server was hand-deployed from a local checkout
that is ahead of origin, the next «update» click silently reinstalls the old
version under everyone's feet — the owner ate exactly that on 2026-12-16:
three commits ahead locally, one click, and the live box fell from 0.7.0
back to 0.6.0 (the session model had already migrated, so the owner briefly
looked logged out on top of the downgrade). Deployed-but-unpushed is a
downgrade waiting to happen.

The version trio must also agree before the push: `manifest.json`,
`pyproject.toml` and the plugin's entry in `catalog.json` all carry the
version, and the catalog is what HA offers to the world.
