#!/usr/bin/env python3
"""spike_msl.py — prueba 1 del spike C: ¿habla MSL con la sesión exportada?

Sin CDM: el handshake MSL con AsymmetricWrapped (RSA generado aquí) +
autenticación NETFLIXID debe bastar para que Netflix devuelva el MANIFIESTO
cifrado con nuestra clave pública. Si esto funciona, la mitad del riesgo
técnico de la ruta C muere aquí.

    python tools/spike_msl.py [viewableId]   # 81578475 = tráiler ST
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# La sesión cruda (cookies) y el ESN real de la sesión web (visto en whoami).
# El ESN viaja fuera del repo: se lee del entorno (ruta C aparcada, 26-dic).
CREDS = ROOT / ".netflix-creds"
ESN = os.environ.get("NFL_ESN", "NFCDFF-LX-<esn-de-tu-sesion>")


def netflixid_cookies() -> tuple[str, str]:
    line = [l for l in CREDS.read_text().splitlines() if l.strip()][0]
    jar = {}
    for pair in line.split(";"):
        name, _, val = pair.strip().partition("=")
        jar[name] = val
    return jar["NetflixId"], jar["SecureNetflixId"]


def main(viewable_id: str) -> None:
    import pymsl

    nid, snid = netflixid_cookies()
    client = pymsl.MslClient(
        {"scheme": "NETFLIXID",
         "authdata": {"netflixid": nid, "securenetflixid": snid}},
        esn=ESN,
        languages=["es-ES"],
        profiles=["heaac-2-dash", "heaac-2hq-dash", "dd+heaac10-dash",
                  "ddp71-dash-joc", "h264hpl30-dash", "h264hpl31-dash",
                  "h264hpl40-dash", "hrf", "hif", "llt", "dts-hd",
                  "dd+att-i", "simplesdh", "nflx-cmisc", "BIF240", "BIF320"],
    )
    print(f"→ manifest de viewableId {viewable_id} ...")
    manifest = client.load_manifest(int(viewable_id))
    (ROOT / "probe-out" / "manifest-msl.json").write_text(
        json.dumps(manifest, indent=1, ensure_ascii=False, default=str))
    result = manifest.get("result", manifest)
    print("MANIFIESTO RECIBIDO ✅")
    print("  claves:", list(result.keys())[:12])
    links = result.get("links", {})
    print("  links:", list(links.keys()))
    if "license" in links:
        print("  license href:", links["license"].get("href", "")[:120])
    vt = result.get("videoTracks") or []
    at = result.get("audioTracks") or []
    print(f"  pistas: {len(vt)} vídeo, {len(at)} audio")
    if vt:
        v = vt[0]
        print("  ejemplo vídeo:", {k: v.get(k) for k in
              ("language", "avgBitrate", "maxWidth", "maxHeight") if k in v})
        ps = v.get("protectionHeader", {})
        print("  protectionHeader scheme:", ps.get("scheme"),
              "| pssh len:", len(ps.get("data", "") or ""))


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "81578475")
