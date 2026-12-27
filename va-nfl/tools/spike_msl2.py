#!/usr/bin/env python3
"""spike_msl2.py — ¿habla nuestro MSL con Netflix HOY?

Prueba viva, sin CDM: handshake (RSA nuestro) → master token → manifiesto
`licensedManifest` **sin challenge** (la necesita el Shaka del navegador
después, no nosotros). Si el manifiesto sale, el relay de licencia está a un
paso.

    python tools/spike_msl2.py [viewableId]
"""
from __future__ import annotations

import asyncio
import json
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from va_nfl.msl import MSLClient, MSLError  # noqa: E402
from va_nfl.session import Session, Vault  # noqa: E402

ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"


def our_esn() -> str:
    """Un ESN propio, estable entre arranques (como hace el plugin de Kodi):
    el NETFLIXID auth ata el usuario a la entidad que nosotros seamos."""
    f = ROOT / "probe-out" / "esn.txt"
    if f.exists():
        return f.read_text().strip()
    esn = "NFCDCH-LX-" + "".join(secrets.choice(ALPHABET) for _ in range(30))
    f.write_text(esn)
    return esn


# Los perfiles que entiende el manifiesto MSL (forma de Kodi, MIT): H264 +
# HE-AAC + webvtt — todo lo que un Widevine L3 de navegador reproduce
PROFILES = ["heaac-2-dash", "heaac-2hq-dash", "BIF240", "BIF320",
            "playready-h264mpl30-dash", "playready-h264mpl31-dash",
            "playready-h264mpl40-dash", "playready-h264hpl22-dash",
            "playready-h264hpl30-dash", "playready-h264hpl31-dash",
            "playready-h264hpl40-dash", "webvtt-lssdh-ios8"]


async def main(viewable_id: str) -> None:
    vault = Vault()
    s = Session(vault)
    if not await s.restore():
        print("sin sesión:", dict(s.state))
        return
    http = s._http()
    r = await http.get("/whoami")
    print("whoami:", r.status_code, r.text[:200])

    state: dict = {}
    msl = MSLClient(http, our_esn(), state)
    try:
        await msl.handshake()
    except MSLError as e:
        print("HANDSHAKE FALLO:", e)
        return
    print(f"handshake OK — master token hasta {msl.crypto.expiration}")

    try:
        man = await msl.manifest(viewable_id, PROFILES)
    except MSLError as e:
        print("MANIFIESTO FALLO:", e.code, str(e)[:400])
        return
    (ROOT / "probe-out" / "manifest-msl2.json").write_text(
        json.dumps(man, indent=1, ensure_ascii=False, default=str))
    res = man.get("result", man)
    print("MANIFIESTO OK — claves:", sorted(res.keys())[:20])
    vt = res.get("video_tracks") or res.get("videoTracks") or []
    at = res.get("audio_tracks") or res.get("audioTracks") or []
    print(f"  video_tracks={len(vt)} audio_tracks={len(at)}")
    if vt:
        t = vt[0]
        print("  vt0 keys:", sorted(t.keys())[:20])
        streams = t.get("streams") or []
        if streams:
            st = streams[0]
            print("  stream0 keys:", sorted(st.keys())[:24])
            print("  drmHeader:", json.dumps(st.get("drm_header") or st.get("drmHeader") or {})[:200])
            urls = st.get("urls") or []
            if urls:
                print("  url0:", str(urls[0])[:150])
    links = res.get("links") or {}
    print("  links:", {k: (v or {}).get("href", "")[:90] for k, v in links.items()})


asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "81578475"))
