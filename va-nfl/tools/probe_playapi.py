#!/usr/bin/env python3
"""probe_playapi.py — ¿qué dice hoy el manifiesto de Netflix con la sesión del plugin?

Responde las tres preguntas que deciden el diseño del relay de licencia:
  1. ¿`POST /playapi/cadmium/manifest/1` sigue contestando en claro con
     cookies? (verificado 26-dic; hoy con la sesión del vault)
  2. ¿Qué URL de licencia publica el propio manifiesto (`links.license.href`)?
     Eso dice si vive el flujo cadmium (pbo_license) o solo el nrdjs
     (licensedmanifest).
  3. ¿Qué forma tienen los PSSH y las URLs de segmento? (define el MPD)

    python tools/probe_playapi.py [viewableId]   # 81578475 = tráiler ST
"""
from __future__ import annotations

import asyncio
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from va_nfl.session import Session, Vault  # noqa: E402

# Los perfiles DASH que pide el navegador normal (sin HEVC/AV1/DD+: el
# Widevine L3 del navegador los reproduce igual, pero Shaka los prefiere así)
PROFILES = ["heaac-2-dash", "heaac-2hq-dash", "h264hpl31-dash",
            "h264hpl40-dash", "hrf", "hif", "llt", "simplesdh",
            "nflx-cmisc", "BIF240", "BIF320"]


async def main(viewable_id: str) -> None:
    vault = Vault()
    s = Session(vault)
    ok = await s.restore()
    print(f"sesión: restore={ok} state={dict(s.state)}")
    if not ok:
        return
    http = s._http()

    # 1 · el manifiesto plano
    body = {"params": {"viewableId": viewable_id, "drmType": "widevine",
                       "usePsshBox": True, "profiles": PROFILES,
                       "clientVersion": "6.0067.142.911"}}
    r = await http.post("/playapi/cadmium/manifest/1", json=body)
    print(f"\n→ manifest/1: {r.status_code} ({len(r.content)} bytes)")
    if r.status_code != 200:
        print(r.text[:400])
        return
    d = r.json()
    (ROOT / "probe-out" / "manifest-live.json").write_text(
        json.dumps(d, indent=1, ensure_ascii=False))
    res = d.get("result", d)
    print("  claves:", sorted(res.keys())[:16])
    links = res.get("links") or {}
    for name, link in links.items():
        href = (link or {}).get("href", "")
        print(f"  link {name}: {href[:130]}")
    for kind in ("videoTracks", "audioTracks", "subtitlesTracks"):
        tracks = res.get(kind) or []
        print(f"  {kind}: {len(tracks)}")
        for t in tracks[:2]:
            streams = t.get("streams") or [{}]
            st = streams[0]
            cp = st.get("contentProtection") or {}
            pssh = cp.get("pssh") or []
            segs = st.get("segments") or []
            print(f"    codec={t.get('codec')} lang={t.get('language')} "
                  f"streams={len(streams)} segs={len(segs)} "
                  f"pssh={len(pssh)} "
                  f"sysid={(pssh[0].get('systemId') or {}).get('text') if pssh else None}")
            if segs:
                urls = (segs[0].get("locationUrl") or [{}])[0].get("url", "")
                print(f"    seg0: {urls[:160]}")
                if len(segs) > 1:
                    u1 = (segs[1].get("locationUrl") or [{}])[0].get("url", "")
                    print(f"    seg1: {u1[:160]}")

    # 2 · ¿queda algún rastro de shakti/mstoken en el HTML de miembro?
    r2 = await http.get("/browse")
    builds = set(re.findall(r"shakti/([a-f0-9]{16,})", r2.text))
    print(f"\n→ /browse {r2.status_code}, shakti builds: {builds or 'ninguno'}")
    if builds:
        r3 = await http.get(f"/api/shakti/{sorted(builds)[0]}/mstoken")
        print(f"→ mstoken: {r3.status_code}")
        if r3.status_code == 200:
            tok = r3.json()
            print("  tokens:", sorted((tok.get("tokens") or {}).keys()))
            print("  user_id:", tok.get("user_id"), "build:", tok.get("buildVersion"))
            (ROOT / "probe-out" / "mstoken.json").write_text(json.dumps(tok))


asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "81578475"))
