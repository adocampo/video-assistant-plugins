# Video Assistant — plugin catalog

The community plugin catalog for [Video Assistant](https://github.com/adocampo/video-assistant)
(VA), in the spirit of Music Assistant's community catalog. This repo is
**never imported** by VA: it is read as a catalog, and each plugin is
`pip install`-ed from its own `pip` entry.

## How it works

`catalog.json` is the index. Each entry:

| Field | Meaning |
|---|---|
| `domain` | unique plugin id (matches the `vass.plugins` entry-point id) |
| `name` / `description` | what the UI shows |
| `stage` | `alpha` \| `beta` \| `experimental` \| `stable` |
| `version` | published version; when it differs from the installed one, the UI offers "Update" |
| `pkg` | pip package name |
| `pip` | install URL (`git+…`, with `subdirectory=` when the package lives here) |
| `documentation` | help link |

VA downloads this file (URL configurable in Settings → Plugins), lists what
can be installed, and on "Install" runs `pip install <pip>` in its own venv
and loads the plugin **hot**, with no restart.

## Plugins in this repo

| Plugin | Source folder |
|---|---|
| RTVE Play (`va_tve`) | [`va-tve/`](va-tve/README.md) — Televisión Española: live channels with EPG, series, movies, documentaries |
| YouTube (`vass-youtube`) | [`va-yt/`](va-yt/README.md) — video search and live channels via yt-dlp, no Google API key |

`va-hello/` is a worked example of the plugin API. It is deliberately **not**
listed in the catalog — use it as the template for your own plugin.

## Contributing a plugin

See [CONTRIBUTING.md](CONTRIBUTING.md): what a plugin looks like, the
`register(api)` contract, and how to get your entry into `catalog.json`.

## Trust

Same deal as MA: a plugin is third-party code that runs **inside** the VA
process. Only an admin can install, and everyone points at the catalog they
trust (this one by default). A broken plugin never takes VA down: the plugin
system isolates it with a circuit breaker, and it shows up in the UI as such.
