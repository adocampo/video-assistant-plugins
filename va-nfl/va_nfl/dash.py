"""Netflix MSL manifest → MPEG-DASH, for the browser's Shaka.

The MSL `licensedmanifest` answer is Netflix's snake_case description of the
title: video/audio/text tracks, each stream one big file addressed by byte
ranges. The layout is [init][sidx][ssix][media...]. The sidx is Netflix's
own variant — timescale at +16, a u32 reference count at +28, and refs of
(segment_bytes, duration): the exact timeline, verified live 27-dic against
the fragments' tfdt. Audio ships an empty sidx, so its sizes come from the
ssix box (per subsegment, (level, size) chunk pairs) and its durations are
constant HE-AAC. We expand all of it into a spec SegmentList: SegmentTimeline
+ one SegmentURL@mediaRange per segment, so the core's seg relay only has to
forward Range.

No key handling here: the PSSH from the manifest goes into ContentProtection
untouched; the browser's own Widevine answers the license challenge.
"""
from __future__ import annotations

import struct
import uuid
import xml.etree.ElementTree as ET


def _dur(ms) -> str:
    return f"PT{int(int(ms or 0) / 1000)}.00S"


def _video_codec(profile: str) -> str:
    """RFC 6381 codec strings — Shaka hands them to the EME config and an
    invalid one reads as 'this browser has no Widevine' (live 6001, 27-dic).
    Netflix's own profile names carry the H264 profile+level: hpl40 is
    High@4.0 → avc1.640028."""
    if "h264" in profile:
        prof = "64" if "hpl" in profile else "4d"   # High / Main
        digits = profile.split("pl")[-1][:2]         # the level: 22/30/31/40
        # avc1.PP00LL: profile, constraint byte, level (640028 = High@4.0)
        return f"avc1.{prof}00{int(digits):02x}" if digits.isdigit() else "avc1.640028"
    if profile.startswith("hevc"):
        return "dvhe" if profile.startswith("hevc-dv") else "hev1.1.6"
    if profile.startswith("vp9"):
        return "vp09.00.10"
    if "av1" in profile:
        return "av01.0.05M.08"
    return "avc1.640028"


def _audio_codec(profile: str) -> str:
    if profile.startswith("heaac"):
        return "mp4a.40.5"          # HE-AAC v1/v2 (our PROFILES)
    if profile.startswith("aac"):
        return "mp4a.40.2"
    if profile.startswith(("ec3", "dd")):
        return "ec-3"
    if profile.startswith("ac3"):
        return "ac-3"
    return "mp4a.40.5"


def _protection(track: dict, adaptation: ET.Element):
    drm = track.get("drmHeader") or {}
    pssh, keyid = drm.get("bytes"), drm.get("keyId")
    if keyid:
        ET.SubElement(adaptation, "ContentProtection", attrib={
            "schemeIdUri": "urn:mpeg:dash:mp4protection:2011",
            "cenc:default_KID": str(uuid.UUID(bytes=__import__("base64")
                                              .standard_b64decode(keyid))),
            "value": "cenc"})
    prot = ET.SubElement(adaptation, "ContentProtection", attrib={
        "schemeIdUri": "urn:uuid:EDEF8BA9-79D6-4ACE-A3C8-27DCD51D21ED",
        "value": "widevine"})
    if pssh:
        ET.SubElement(prot, "cenc:pssh").text = pssh


def announce_tracks(manifest: dict) -> tuple[list[dict], list[dict]]:
    """The manifest's audio and subtitle tracks in the core's announcement
    shape ({name, language, default}): the ficha paints its selectors with
    them and the chosen index rides back on play. rank 0 is the profile's
    preferred track (Netflix's own preselection); the subtitle «off» entries
    (see the MPD builder) are not tracks and never ride."""
    auds = [{"name": at.get("languageDescription") or at.get("language") or "",
             "language": at.get("language") or "",
             "default": at.get("rank") == 0}
            for at in manifest.get("audio_tracks") or []
            if not at.get("isNoneTrack")]
    tts = manifest.get("timedtexttracks") or []
    off_words = {(t.get("languageDescription") or "").strip().lower()
                 for t in tts if t.get("isNoneTrack")}
    subs = [{"name": tt.get("languageDescription") or tt.get("language") or "",
             "language": tt.get("language") or "",
             "default": tt.get("rank") == 0}
            for tt in tts
            if not tt.get("isNoneTrack")
            and (tt.get("languageDescription") or "").strip().lower()
            not in off_words
            and (tt.get("ttDownloadables") or {})]
    return auds, subs


async def _sidx_refs(fetch, url: str, sidx: dict):
    """Netflix's sidx variant: timescale @16, first_offset @24, a u32
    reference count @28, then refs of (segment_bytes u32, duration u32,
    flags u32). Verified live 27-dic against the fragments' tfdt: durations
    and sizes match to the byte. Returns (timescale, first_offset, refs) or
    None when the box carries no refs (audio ships an empty sidx)."""
    box = await fetch(url, sidx["offset"], sidx["offset"] + sidx["size"] - 1)
    if box[4:8] != b"sidx":
        raise ValueError("netflix sidx box missing at the promised offset")
    ts = struct.unpack(">I", box[16:20])[0] or 24000
    first_off = struct.unpack(">I", box[24:28])[0]
    n = struct.unpack(">I", box[28:32])[0]
    if not n or 32 + n * 12 > len(box):
        return None
    refs = [struct.unpack(">II", box[32 + i * 12: 40 + i * 12])
            for i in range(n)]
    return ts, first_off, refs


async def _media_start(fetch, url: str, pos: int) -> int:
    """Advance past whatever Netflix stuffed between the index and the media
    (a big uuid box on audio tracks) to the first fragment box."""
    for _ in range(8):
        head = await fetch(url, pos, pos + 7)
        size = int.from_bytes(head[:4], "big")
        if head[4:8] in (b"moof", b"mdat") or size < 8:
            return pos
        pos += size
    return pos


def _timeline(segl: ET.Element, durs: list, ts: int) -> None:
    """SegmentTimeline with run-length compressed S entries."""
    tl = ET.SubElement(segl, "SegmentTimeline")
    prev, run = durs[0], 0
    for d in durs[1:]:
        if d == prev:
            run += 1
            continue
        ET.SubElement(tl, "S", d=str(prev), **({"r": str(run)} if run else {}))
        prev, run = d, 0
    ET.SubElement(tl, "S", d=str(prev), **({"r": str(run)} if run else {}))


async def _segment_list(rep: ET.Element, fetch, url: str, st: dict,
                        duration_ms: int) -> None:
    """Emit the SegmentList: exact byte ranges + timeline.

    Video: the sidx variant carries per-segment (bytes, duration) — the
    timeline is exact. Audio: empty sidx, so the ssix box gives the sizes
    and the durations are constant (HE-AAC segments are one size and one
    length; the total divided by the count is exact to the millisecond).
    """
    sidx = st.get("sidx") or {}
    if not sidx:
        return
    segl = ET.SubElement(rep, "SegmentList")
    # Shaka reads the init range from an <Initialization> child (the shape
    # Netflix's own Shaka-era manifests used), not a SegmentBase attribute.
    ET.SubElement(segl, "Initialization", range=f"0-{sidx['offset'] - 1}")
    if not fetch:
        ET.SubElement(segl, "SegmentURL")
        return
    parsed = await _sidx_refs(fetch, url, sidx)
    if parsed:
        ts, first_off, refs = parsed
        segl.set("timescale", str(ts))
        media = int(st.get("startByteOffset")
                    or (sidx["offset"] + sidx["size"] + first_off))
        _timeline(segl, [d for _, d in refs], ts)
        start = media
        for sz, _ in refs:
            ET.SubElement(segl, "SegmentURL", mediaRange=f"{start}-{start + sz - 1}")
            start += sz
        return
    # audio road: sizes from the ssix, constant duration
    ssix = st.get("ssix") or {}
    if not ssix:
        ET.SubElement(segl, "SegmentURL")
        return
    box = await fetch(url, ssix["offset"], ssix["offset"] + ssix["size"] - 1)
    if box[4:8] != b"ssix":
        raise ValueError("netflix ssix box missing at the promised offset")
    n = struct.unpack(">I", box[12:16])[0]
    pos, sizes = 16, []
    for _ in range(n):
        rc = struct.unpack(">I", box[pos:pos + 4])[0]
        pos += 4
        total = 0
        for _ in range(rc):
            total += int.from_bytes(box[pos + 1:pos + 4], "big")
            pos += 4
        sizes.append(total)
    ts = 24000
    segl.set("timescale", str(ts))
    media = await _media_start(fetch, url, ssix["offset"] + ssix["size"])
    d = max(1, round(duration_ms * ts / 1000 / n))
    ET.SubElement(ET.SubElement(segl, "SegmentTimeline"), "S",
                  d=str(d), r=str(n - 1))
    start = media
    for sz in sizes:
        ET.SubElement(segl, "SegmentURL", mediaRange=f"{start}-{start + sz - 1}")
        start += sz


async def build_mpd(manifest: dict, fetch=None) -> str:
    """manifest: the decrypted `result` of a licensedManifest MSL reply.
    fetch(url, start, end) -> bytes fetches one byte range (the ssix boxes)."""
    mpd = ET.Element("MPD")
    mpd.set("xmlns", "urn:mpeg:dash:schema:mpd:2011")
    mpd.set("xmlns:cenc", "urn:mpeg:cenc:2013")
    mpd.set("type", "static")
    mpd.set("profiles", "urn:mpeg:dash:profile:isoff-live:2011")
    mpd.set("mediaPresentationDuration", _dur(manifest.get("duration")))
    dur_ms = int(manifest.get("duration") or 0)
    period = ET.SubElement(mpd, "Period")

    vts = manifest.get("video_tracks") or []
    if not vts:
        raise ValueError("manifest has no video tracks")
    vt = vts[0]
    has_drm = bool(vt.get("hasDrmStreams"))
    vas = ET.SubElement(period, "AdaptationSet", id="0",
                        mimeType="video/mp4", contentType="video",
                        subsegmentAlignment="true", startWithSAP="1")
    if has_drm:
        _protection(vt, vas)
    for i, st in enumerate(vt.get("streams") or []):
        if st.get("isDrm") != has_drm:
            continue
        urls = st.get("urls") or []
        if not urls:
            continue
        rep = ET.SubElement(vas, "Representation",
                            id=str(st.get("downloadable_id", i)),
                            width=str(st.get("res_w")), height=str(st.get("res_h")),
                            bandwidth=str(int(st.get("bitrate") or 0) * 1024),
                            codecs=_video_codec(st.get("content_profile") or ""),
                            frameRate=f"{st.get('framerate_value')}/"
                                      f"{st.get('framerate_scale')}",
                            mimeType="video/mp4")
        ET.SubElement(rep, "BaseURL").text = urls[0]["url"]
        await _segment_list(rep, fetch, urls[0]["url"], st, dur_ms)

    for j, at in enumerate(manifest.get("audio_tracks") or []):
        aas = ET.SubElement(period, "AdaptationSet", id=str(j + 1),
                             lang=(at.get("language") or "").split("-")[0],
                             contentType="audio", mimeType="audio/mp4",
                             label=at.get("languageDescription") or "")
        for i, st in enumerate(at.get("streams") or []):
            urls = st.get("urls") or []
            if not urls:
                continue
            channels = {"1.0": "1", "2.0": "2", "5.1": "6", "7.1": "8"}.get(
                st.get("channels"), "2")
            rep = ET.SubElement(aas, "Representation",
                                id=str(st.get("downloadable_id", i)),
                                codecs=_audio_codec(st.get("content_profile") or ""),
                                bandwidth=str(int(st.get("bitrate") or 0) * 1024),
                                mimeType="audio/mp4")
            ET.SubElement(rep, "AudioChannelConfiguration",
                          schemeIdUri="urn:mpeg:dash:23003:3:audio_channel_configuration:2011",
                          value=channels)
            ET.SubElement(rep, "BaseURL").text = urls[0]["url"]
            await _segment_list(rep, fetch, urls[0]["url"], st, dur_ms)

    k = len(manifest.get("audio_tracks") or []) + 1
    tttracks = manifest.get("timedtexttracks") or []
    # Netflix models each subtitle group's «off» as a real timedtext entry
    # carrying the group's language (forced-narrative ones aren't flagged
    # isNoneTrack at all). The one entry that IS flagged isNoneTrack carries
    # the localized off-word («Desactivado», «Off», …) in languageDescription,
    # so harvest the word from there and drop every lookalike.
    off_words = {(t.get("languageDescription") or "").strip().lower()
                 for t in tttracks if t.get("isNoneTrack")}
    for tt in tttracks:
        if tt.get("isNoneTrack"):
            continue
        if (tt.get("languageDescription") or "").strip().lower() in off_words:
            continue
        dl = tt.get("ttDownloadables") or {}
        entry = dl.get("webvtt-lssdh-ios8") or next(iter(dl.values()), None)
        if not entry:
            continue
        url = ((entry.get("urls") or [{}])[0].get("url")
               or ((entry.get("downloadUrls") or {}).values() and
                   list(entry["downloadUrls"].values())[0]) or "")
        if not url:
            continue
        aas = ET.SubElement(period, "AdaptationSet", id=str(k),
                             lang=(tt.get("language") or "").split("-")[0],
                             contentType="text", mimeType="text/vtt",
                             label=tt.get("languageDescription") or "")
        if tt.get("isForcedNarrative"):
            ET.SubElement(aas, "Role",
                           schemeIdUri="urn:mpeg:dash:role:2011",
                           value="forced-subtitle")
        rep = ET.SubElement(aas, "Representation",
                            id=str(tt.get("new_track_id") or k),
                            mimeType="text/vtt")
        ET.SubElement(rep, "BaseURL").text = url
        # one whole-file segment: plain WebVTT, no ranges, no DRM
        segl = ET.SubElement(rep, "SegmentList")
        ET.SubElement(segl, "SegmentURL")
        k += 1

    return ET.tostring(mpd, encoding="unicode")
