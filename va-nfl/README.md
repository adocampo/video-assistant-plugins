# va-nfl — Netflix for Video Assistant

**v0.1 is the credentials and the catalogue.** You sign in once, here, in
Video Assistant. The plugin keeps the session, renews it, and serves Netflix
as a searchable source with real metadata. Playback is deliberately not wired
yet: it rides the browser of the device that asked (the Echo's Chrome, Widevine
and all), and until that handoff exists `resolve` says so instead of pretending.

## What it does

| | |
|---|---|
| Search | Netflix's own persisted GraphQL query, replayed with the session — titles, boxart, year, kind |
| Ficha | synopsis, cast, genres, age rating, seasons |
| Session | sealed cookies in the plugin's vault; reloaded on startup; health-checked every 15 min |
| Credentials | typed once in *Video Assistant → Plugins → Netflix* |

No live TV: Netflix has none, so there is no channel guide here.

## Where the password lives

The core keeps plugin config in the SQLite KV **in the clear** (its own
comment says so). A Netflix password buys a whole member session, so this
plugin does not leave it there:

```
<VASS_DATA_DIR>/va-nfl.key     32 random bytes, 0600
<VASS_DATA_DIR>/va-nfl.vault   AES-GCM sealed items, 0600
```

The SPA writes the form into the KV and the plugin moves it into the vault on
its next pass (15 s), so the plaintext window is short, not zero. Clearing the
account in the UI deletes the sealed password and the session with it. The
proper fix is core-wide and is noted for that lane.

## Endpoints (admin)

| | |
|---|---|
| `GET /api/x-nfl/status` | vault, session state, what is missing |
| `POST /api/x-nfl/login` | sign in with what VA holds (the honest error comes back as 502) |
| `POST /api/x-nfl/check` | is the session still alive |
| `POST /api/x-nfl/logout` | drop the session and the sealed cookies |

A refused login is retried at most every 15 min: a typo must not become a
lockout.

## Known limits, said out loud

- **The login path is unverified against a real account.** Netflix answers 200
  with the login page for nearly every refusal, so the plugin reports exactly
  that rather than inventing a reason. If the plain form POST does not land,
  the fallback is driving the real login page with a browser.
- **Netflix can demand a human** (a code, a captcha, a changed password). The
  plugin cannot answer that and says so instead of looping.
- **No playback yet** — see `RESEARCH-netflix.md` §0-quater for why the
  server-side decryption route was abandoned and what replaces it.
- No icon in the package yet: the core rides its neutral glyph.

## Tests

```sh
python -m pytest
```

Fixtures are trimmed from live captures (26-dic); `tools/capture_ops.py`
re-captures the persisted queries when Netflix rotates its build.
