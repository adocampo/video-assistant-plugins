#!/usr/bin/env python3
"""probe.py — cliente de investigación de Netflix para va-nfl (FASE 0).

Lee la sesión exportada del navegador y prueba, con evidencia en cada
paso, lo que RESEARCH-netflix.md tiene como hipótesis. Cada respuesta
cruda se guarda en probe-out/ para inspeccionarla sin repetir llamadas.

Uso (con el venv de video-assistant, que ya trae httpx):

    python tools/probe.py whoami
    python tools/probe.py search "stanger"
    python tools/probe.py list myList
    python tools/probe.py title 80057281          # Stranger Things
    python tools/probe.py play 80057281           # hasta donde llegue

El fichero .netflix-creds (no commitear) lleva la sesión exportada:
    línea 1: las cookies tal cual las copia DevTools (Cookie header entero)
    línea 2: el User-Agent del navegador de origen (opcional pero muy
             recomendado: la sesión exportada odia los fingerprints raros)
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import httpx

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
CREDS = ROOT / ".netflix-creds"
OUT = ROOT / "probe-out"

BASE = "https://www.netflix.com"


def load_session() -> tuple[dict[str, str], str]:
    if not CREDS.exists():
        sys.exit(f"Falta {CREDS} — exporta las cookies de netflix.com logueado "
                 "(ver docstring).")
    lines = [ln.strip() for ln in CREDS.read_text().splitlines() if ln.strip()]
    cookie = lines[0]
    ua = lines[1] if len(lines) > 1 else (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like "
        "Gecko) Chrome/131.0.0.0 Safari/537.36")
    headers = {
        "Cookie": cookie,
        "User-Agent": ua,
        "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
        "Referer": f"{BASE}/browse",
    }
    return headers, ua


def save(name: str, data: bytes | str) -> Path:
    OUT.mkdir(exist_ok=True)
    p = OUT / name
    p.write_text(data if isinstance(data, str) else data.decode("utf-8", "replace"))
    print(f"  [guardado → {p.relative_to(ROOT)}]")
    return p


def client() -> httpx.Client:
    headers, _ = load_session()
    return httpx.Client(headers=headers, timeout=20, follow_redirects=False)


def cachekit(html: str) -> dict | None:
    """El estado que Netflix embebe en la página. Dos linajes conocidos:
    Remix (`netflix-cachekit-data`) y akira (`netflix.reactContext`)."""
    m = re.search(r'<script[^>]*id="netflix-cachekit-data"[^>]*>(.*?)</script>',
                  html, re.S)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            return None
    i = html.find("netflix.reactContext =")
    if i < 0:
        return None
    j = html.find("{", i)
    depth, k, in_str, esc = 0, j, False, False
    try:
        while True:
            c = html[k]
            if in_str:
                if esc: esc = False
                elif c == "\\": esc = True
                elif c == '"': in_str = False
            else:
                if c == '"': in_str = True
                elif c == "{": depth += 1
                elif c == "}":
                    depth -= 1
                    if depth == 0: break
            k += 1
    except IndexError:
        return None
    raw = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)),
                 html[j:k + 1])
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


def logged_in(r: httpx.Response) -> bool:
    # Netflix manda a /login (o al picker de perfiles) cuando la sesión murió.
    loc = r.headers.get("location", "")
    return r.status_code == 200 or "/login" not in loc and "/profilechooser" not in loc


def cmd_whoami() -> None:
    c = client()
    r = c.get(f"{BASE}/browse")
    print(f"GET /browse → {r.status_code} {r.headers.get('location','')}")
    if not logged_in(r):
        sys.exit("La sesión está MUERTA (redirige a login). Exporta cookies de "
                 "un navegador recién logueado.")
    ck = cachekit(r.text)
    if not ck:
        save("browse.html", r.text)
        sys.exit("Sesión viva pero sin cachekit-data — inspecciona probe-out/browse.html")
    save("cachekit.json", json.dumps(ck, indent=2, ensure_ascii=False))
    # userInfo: el retrato de la sesión (quién, país, perfil, esn, authURL)
    ui = ((ck.get("models", {}).get("memberContext", {}).get("data", {})
           or ck.get("userInfo", {})).get("userInfo")
          or ck.get("userInfo", {}))
    if isinstance(ui, dict) and "data" in ui:
        ui = ui["data"]
    if isinstance(ui, dict):
        print("sesión:", {k2: v for k2, v in ui.items()
                          if isinstance(v, (str, int, bool))
                          and k2 not in ("authURL", "csPhoneNumber")})
    # Lo que buscamos: versión/hash de shakti, paths de playback, perfiles.
    def walk(obj, path=""):
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = k.lower()
                if any(w in kl for w in ("shakti", "playback", "playout", "profile", "member", "user")):
                    if isinstance(v, (str, int, float)):
                        print(f"  {path}{k} = {v}")
                    elif isinstance(v, dict) and len(str(v)) < 400:
                        print(f"  {path}{k} = {v}")
                if isinstance(v, (dict, list)):
                    walk(v, f"{path}{k}.")
        elif isinstance(obj, list):
            for i, v in enumerate(obj[:6]):
                if isinstance(v, (dict, list)):
                    walk(v, f"{path}[{i}].")
    walk(ck)
    print("\n→ cachekit completo en probe-out/cachekit.json: de ahí salen los "
          "docIds/paths que el plugin usará.")


def cmd_search(q: str) -> None:
    c = client()
    # Vía Remix loader primero; si falla, la página pelada a inspeccionar.
    for data in ("routes/_search", "routes/search/filter"):
        r = c.get(f"{BASE}/search/filter", params={"q": q, "p": 0, "_data": data})
        print(f"GET /search/filter?_data={data} → {r.status_code}")
        if r.status_code == 200 and r.text.strip():
            save(f"search-{q}.json", r.text)
            try:
                j = r.json()
                print(json.dumps(j, indent=2, ensure_ascii=False)[:3000])
                return
            except json.JSONDecodeError:
                pass
    r = c.get(f"{BASE}/search/filter", params={"q": q})
    save(f"search-{q}.html", r.text)
    print(f"GET /search/filter (sin _data) → {r.status_code}; inspecciona probe-out/")


def cmd_list(which: str) -> None:
    # myList / continueWatching: de momento los bloques viven en el home de
    # Remix o en shakti. El probe deja el home entero capturado para minarlo.
    c = client()
    r = c.get(f"{BASE}/browse", params={"_data": "routes/browse"})
    print(f"GET /browse?_data=routes/browse → {r.status_code}")
    save(f"browse-loader-{which}.json", r.text)
    print(f"→ busca '{which}' en probe-out/browse-loader-{which}.json "
          "(y en cachekit.json si el loader no responde)")


def cmd_title(tid: str) -> None:
    c = client()
    r = c.get(f"{BASE}/title/{tid}", params={"_data": "routes/title"})
    print(f"GET /title/{tid}?_data → {r.status_code}")
    save(f"title-{tid}.json", r.text)
    r2 = c.get(f"{BASE}/title/{tid}")
    ck = cachekit(r2.text)
    if ck:
        save(f"title-{tid}-cachekit.json", json.dumps(ck, indent=2, ensure_ascii=False))
    print(f"→ ficha cruda en probe-out/title-{tid}*.json")


def cmd_play(tid: str) -> None:
    """Hasta donde llegue la cadena: additions → playout → manifiesto →
    licencia (con body basura para leer el formato de error)."""
    c = client()
    ck_path = OUT / "cachekit.json"
    if not ck_path.exists():
        sys.exit("Corre `whoami` primero (necesito los paths del cachekit).")
    ck = json.loads(ck_path.read_text())
    flat = json.dumps(ck)
    urls = sorted(set(re.findall(r'https://[^"]+?(?:playback|playout|manifest|licen)[^"]*?', flat)))
    print("URLs de playback encontradas en el cachekit:")
    for u in urls[:20]:
        print(f"  {u}")
    # additions: la ruta vive en paths.playbackAdditions (nombre por verificar)
    m = re.search(r'"playbackAdditions"\s*:\s*"([^"]+)"', flat)
    if not m:
        print("\n→ no encuentro playbackAdditions en el cachekit; minar "
              "probe-out/cachekit.json a mano (paso 5 del RESEARCH)")
        return
    add = BASE + m.group(1).replace("{titleId}", tid).replace("{}", tid)
    r = c.get(add)
    print(f"\nGET additions → {r.status_code}")
    save(f"additions-{tid}.json", r.text)
    print(r.text[:1500])


CMDS = {
    "whoami": (cmd_whoami, 1),
    "search": (cmd_search, 2),
    "list": (cmd_list, 2),
    "title": (cmd_title, 2),
    "play": (cmd_play, 2),
}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in CMDS:
        sys.exit(__doc__)
    fn, nargs = CMDS[sys.argv[1]]
    if len(sys.argv) < nargs + 1:
        sys.exit(f"uso: probe.py {sys.argv[1]} <arg>")
    fn(*sys.argv[2:])
