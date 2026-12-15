#!/usr/bin/env python3
"""Icon policy check for every plugin in this repo (and the catalog).

The same rules the Video Assistant installer applies (`icon_problem` in the
core's vass/plugins.py): the manifest's `icon` must be a square PNG at an
accepted resolution (240×240 or 512×512). The core scales that one master to
every size it uses; a plugin that breaks the policy installs with the neutral
glyph, so catch it here, before the PR. Run: python3 check_icons.py
"""
import json
import struct
import sys
from pathlib import Path

ICON_SIZES = (240, 512)
ROOT = Path(__file__).resolve().parent


def icon_problem(path: Path) -> str:
    """'' when the file is a square PNG at an allowed size; a reason otherwise."""
    if not path.is_file():
        return "the icon file isn't inside the package"
    head = path.read_bytes()[:24]
    if len(head) < 24 or head[:8] != b"\x89PNG\r\n\x1a\n" or head[12:16] != b"IHDR":
        return "the icon is not a PNG"
    w, h = struct.unpack(">II", head[16:24])
    if w != h:
        return f"the icon must be square (got {w}\u00d7{h})"
    if w not in ICON_SIZES:
        want = " or ".join(f"{s}\u00d7{s}" for s in ICON_SIZES)
        return f"the icon must be {want} (got {w}\u00d7{w})"
    return ""


def manifests():
    # a package plugin: <plugin>/<package>/manifest.json; a drop-in:
    # <plugin>/<stem>.manifest.json
    for m in sorted(ROOT.glob("*/*/manifest.json")) + sorted(ROOT.glob("*/*.manifest.json")):
        if ".egg-info" in str(m) or "build" in m.parts:
            continue
        yield m


def main() -> int:
    problems = []
    checked = 0
    for m in manifests():
        try:
            data = json.loads(m.read_text())
        except ValueError as e:
            problems.append(f"{m.relative_to(ROOT)}: invalid manifest ({e})")
            continue
        name = (data.get("icon") or "").strip()
        if not name:
            continue          # no icon declared: the neutral glyph is honest
        checked += 1
        problem = icon_problem(m.parent / name)
        if problem:
            problems.append(f"{m.relative_to(ROOT)}: {problem}")

    # the catalog: every entry should carry its face (absolute icon URL) so
    # marketplace rows wear the brand before install
    cat = ROOT / "catalog.json"
    if cat.is_file():
        for e in json.loads(cat.read_text()).get("plugins", []):
            if not (e.get("icon") or "").startswith("https://"):
                problems.append(f"catalog.json: '{e.get('domain')}' declares no icon URL")
    print(f"{checked} plugin icons checked against the policy "
          f"(square PNG, {' or '.join(f'{s}\u00d7{s}' for s in ICON_SIZES)})")
    for p in problems:
        print(f"FAIL  {p}")
    if problems:
        return 1
    print("OK — every icon rides the policy")
    return 0


if __name__ == "__main__":
    sys.exit(main())
