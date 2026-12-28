"""A minimal MSL client — just enough to speak Netflix's license server.

Netflix does not accept a raw Widevine request: every license message rides an
MSL envelope (Message Security Layer) — a JSON header + payload, AES-CBC
encrypted and HMAC-signed with keys the *client* generates and Netflix wraps
with our RSA public key during a key handshake. This module is that client:

* **handshake** — generate an RSA keypair, send the public key
  (`ASYMMETRIC_WRAPPED`), receive the master token + the AES/HMAC keys
  wrapped for us. Persisted in the vault: a master token lives days, so the
  handshake is rare, not per-playback.
* **manifest** — `licensedmanifest/1`: the title's tracks, CDN URLs and PSSH.
* **license** — `pbo_licenses/^1.0.0/router`: the browser's raw Widevine
  challenge goes in (`challengeBase64`), the Widevine license comes out.
* **release** — Netflix counts concurrent licenses per account; each playback
  should release its license when it stops, or the slots fill up (the same
  lesson Movistar taught us with its single-use c-token).

The wire format is ported from `plugin.video.netflix` (CastagnaIT, MIT), the
battle-tested reference: same envelope shapes, same endpoints, same NETFLIXID
user authentication (our cookies *are* the user auth).

What this is NOT: no CDM here, no key extraction, no decryption. The Widevine
challenge arrives from the browser's own CDM and the license goes back to it,
byte for byte — the plugin is a courier, exactly like the Movistar relay.
"""
from __future__ import annotations

import base64
import hashlib
import hmac as _hmac
import json
import logging
import os
import random
import time
from urllib.parse import urlencode

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding as rsa_padding
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

log = logging.getLogger("va-nfl.msl")

# Endpoints live (27-dic, captured from the real web player): the MSL proxy
# for keys/manifest rides the licensedmanifest path; licenses have their own
# router. Both take the same envelope.
MSL_PROXY = "https://www.netflix.com/msl/playapi/cadmium/licensedmanifest/1"
# The license router is the cadmium one — captured 28-dic from the live web
# player (it answers licenses there; the nrdjs one 403 BLOCKs anything but
# tokens). The nrdjs token router also carries aleProvision, which issues the
# useridtoken the licenses ride.
MSL_LICENSE = "https://www.netflix.com/nq/msl_v1/cadmium/pbo_licenses/%5E1.0.0/router"
MSL_TOKENS = "https://www.netflix.com/nq/msl_v1/nrdjs/pbo_tokens/%5E1.0.0/router"

# Fallback identity coat, used only when the site scrape (session.client_info)
# is unavailable; the scraped values mirror the live player's query params.
CLIENT_INFO = {
    "clienttype": "akira",
    "uiversion": "vdeb953cf",
    "browsername": "firefox",
    "browserversion": "162.0.0",
    "osname": "linux",
    "osversion": "0.0.0",
}
CLIENT_VERSION = "6.0067.142.911"


class MSLError(RuntimeError):
    def __init__(self, msg: str, code: str = "") -> None:
        super().__init__(msg)
        self.code = code


def _b64(b: bytes) -> str:
    return base64.standard_b64encode(b).decode("ascii")


def _unb64(s: str) -> bytes:
    s = s.strip()
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _pkcs7(data: bytes, block: int = 16) -> bytes:
    n = block - len(data) % block
    return data + bytes([n]) * n


class Crypto:
    """Our side of the MSL crypto: an RSA identity + the session keys Netflix
    hands us wrapped for it. (Port of default_crypto.py, MIT.)"""

    def __init__(self) -> None:
        self.rsa = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.aes_key: bytes | None = None
        self.hmac_key: bytes | None = None
        self.mastertoken: dict | None = None
        self.useridtoken: dict | None = None
        self.sequence_number = 0
        self.expiration = 0.0

    # -- persistence (the vault stores this dict verbatim) ------------------

    def to_dict(self) -> dict:
        return {
            "rsa_pem": self.rsa.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()).decode(),
            "aes_key": _b64(self.aes_key) if self.aes_key else "",
            "hmac_key": _b64(self.hmac_key) if self.hmac_key else "",
            "mastertoken": self.mastertoken,
            "useridtoken": self.useridtoken,
            "sequence_number": self.sequence_number,
            "expiration": self.expiration,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Crypto":
        c = cls()
        try:
            c.rsa = serialization.load_pem_private_key(
                data["rsa_pem"].encode(), password=None)
            c.aes_key = _unb64(data["aes_key"]) if data.get("aes_key") else None
            c.hmac_key = _unb64(data["hmac_key"]) if data.get("hmac_key") else None
            c.mastertoken = data.get("mastertoken")
            c.useridtoken = data.get("useridtoken")
            c.sequence_number = data.get("sequence_number", 0)
            c.expiration = data.get("expiration", 0.0)
        except Exception as e:  # a broken seal is a fresh identity
            log.warning("va-nfl: MSL state unreadable (%s), new identity", e)
        return c

    def alive(self) -> bool:
        return bool(self.mastertoken and self.aes_key and self.hmac_key
                    and self.expiration > time.time() + 600)

    # -- key handshake -------------------------------------------------------

    def key_request_data(self) -> list:
        """Our RSA public key (DER, b64) — the server wraps the session keys
        with it. No server key needed: that is what makes the handshake work
        with nothing but cookies."""
        pub = self.rsa.public_key().public_bytes(
            serialization.Encoding.DER,
            serialization.PublicFormat.SubjectPublicKeyInfo)
        return [{"scheme": "ASYMMETRIC_WRAPPED",
                 "keydata": {"publickey": _b64(pub),
                             "mechanism": "JWK_RSA",
                             "keypairid": "rsaKeypairId"}}]

    def parse_key_response(self, header_data: dict) -> None:
        krd = header_data["keyresponsedata"]
        tokendata = json.loads(
            base64.standard_b64decode(krd["mastertoken"]["tokendata"]))
        self.mastertoken = krd["mastertoken"]
        # user id tokens are bound to the mastertoken that issued them
        self.useridtoken = None
        self.sequence_number = tokendata.get("sequencenumber", 0)
        self.expiration = tokendata["expiration"]
        oaep = rsa_padding.OAEP(mgf=rsa_padding.MGF1(algorithm=hashes.SHA1()),
                                algorithm=hashes.SHA1(), label=None)
        for field, attr in (("encryptionkey", "aes_key"), ("hmackey", "hmac_key")):
            wrapped = base64.standard_b64decode(krd["keydata"][field])
            inner = json.loads(self.rsa.decrypt(wrapped, oaep))
            setattr(self, attr, _unb64(inner["k"]))
        log.info("va-nfl: MSL handshake ok, master token lives until %s",
                 time.strftime("%F %T", time.localtime(self.expiration)))

    # -- envelope ------------------------------------------------------------

    def encrypt(self, plaintext: str, esn: str) -> str:
        iv = bytes(random.getrandbits(8) for _ in range(16))
        enc = Cipher(algorithms.AES(self.aes_key), modes.CBC(iv)).encryptor()
        ct = enc.update(_pkcs7(plaintext.encode())) + enc.finalize()
        return json.dumps({"ciphertext": _b64(ct),
                           "keyid": f"{esn}_{self.sequence_number}",
                           "sha256": "AA==", "iv": _b64(iv)})

    def decrypt(self, iv: bytes, ciphertext: bytes) -> bytes:
        dec = Cipher(algorithms.AES(self.aes_key), modes.CBC(iv)).decryptor()
        return _pkcs7_strip(dec.update(ciphertext) + dec.finalize())

    def sign(self, message: str) -> str:
        return _b64(_hmac.new(self.hmac_key, message.encode(),
                              hashlib.sha256).digest())


def _pkcs7_strip(data: bytes) -> bytes:
    return data[:-data[-1]]


class MSLClient:
    """The request machinery: handshake once, then manifest/license/release.
    `http` is the plugin's httpx client — its cookies are the user auth."""

    def __init__(self, http, esn: str, state: dict | None = None,
                 client_info: dict | None = None) -> None:
        self.http = http
        self.esn = esn
        self.state = state if state is not None else {}
        # the identity scraped from the site wins over the built-in coat;
        # esn/esn_prefix are device identity and ui_version/client_version
        # ride inside request bodies — only the rest is query params
        client_info = dict(client_info or {})
        self.esn_prefix = client_info.pop("esn_prefix", "") or ""
        client_info.pop("esn", None)
        self.site = {**CLIENT_INFO, **client_info}
        self.client = {k: v for k, v in self.site.items()
                       if k not in ("ui_version", "client_version")}
        self.crypto = (Crypto.from_dict(self.state["msl"])
                       if self.state.get("msl") else Crypto())
        self._rnd = random.SystemRandom()

    # -- message shapes (port of msl_request_builder.py) ---------------------

    def _chunk(self, mid: int, *, data=None, encrypt: bool = True) -> dict:
        payload = json.dumps({
            "messageid": mid,
            "data": _b64(json.dumps(data).encode()) if data else "",
            "sequencenumber": 1, "endofmsg": True})
        if encrypt:
            payload = self.crypto.encrypt(payload, self.esn)
        return {"payload": _b64(payload.encode()),
                "signature": self.crypto.sign(payload) if encrypt else ""}

    def _message(self, *, handshake: bool = False, data=None,
                 license_msg: bool = False) -> str:
        """One MSL message: header + payload JSONs concatenated, sharing one
        messageid (the reference builds both halves from the same counter)."""
        mid = self._rnd.randint(0, 2**52)
        cookies = self.http.cookies
        if handshake:
            # the Kodi add-on's proven shapes (msl_request_builder.py, alive
            # Dec-2026): the plain keyrequest the server has been answering
            # since before the web-player crackdown. The live browser's
            # handshake extras (handshake flag, LZW) belong to a flow that
            # also attests its CDM, which a python client cannot follow.
            hd = {"messageid": mid, "renewable": True,
                  "capabilities": {"languages": ["es-ES"],
                                   "compressionalgos": []},
                  "keyrequestdata": self.crypto.key_request_data()}
            header = json.dumps({
                "entityauthdata": {"scheme": "NONE",
                                   "authdata": {"identity": self.esn}},
                "headerdata": _b64(json.dumps(hd).encode()),
                "signature": ""}, sort_keys=True)
            return header + json.dumps(self._chunk(mid, encrypt=False))
        if license_msg:
            # the live player's license headerdata (28-dic capture from its
            # crypto.subtle calls): nonreplayable and riding the useridtoken
            # that aleProvision issues (provision()), exactly like the real
            # web client. userauthdata is only the fallback while no token
            # has been provisioned yet.
            hd = {"sender": self.esn, "timestamp": int(time.time()),
                  "messageid": mid, "renewable": False, "handshake": False,
                  # no LZW even though the browser declares it: we cannot
                  # decompress it, and the server then answers compressed
                  "capabilities": {"compressionalgos": [], "languages": [],
                                   "encoderformats": []},
                  "nonreplayable": True, "nonreplayableid": 1}
            if self.crypto.useridtoken:
                hd["useridtoken"] = self.crypto.useridtoken
            else:
                hd["userauthdata"] = {
                    "scheme": "NETFLIXID",
                    "authdata": {"netflixid": cookies["NetflixId"],
                                 "securenetflixid":
                                     cookies["SecureNetflixId"]}}
        else:
            hd = {"messageid": mid, "renewable": True,
                  "capabilities": {"languages": ["es-ES"],
                                   "compressionalgos": []},
                  "sender": self.esn,
                  "userauthdata": {"scheme": "NETFLIXID",
                                   "authdata": {"netflixid":
                                                cookies["NetflixId"],
                                                "securenetflixid":
                                                    cookies["SecureNetflixId"]}}}
        env = self.crypto.encrypt(json.dumps(hd), self.esn)
        if os.environ.get("VA_NFL_DEBUG_MSG"):
            # local-only plaintext dump, to diff against the live player's
            # captured crypto.subtle traffic (never contains the keys)
            dump = data
            if data and isinstance(data.get("params"), list) and data["params"] \
                    and "challengeBase64" in data["params"][0]:
                dump = {**data, "params": [{**data["params"][0],
                                            "challengeBase64":
                                                "<%d bytes>" % len(
                                                    data["params"][0]
                                                    ["challengeBase64"])}]}
            log.warning("va-nfl: MSG hd=%s data=%s",
                        json.dumps(hd), json.dumps(dump)[:2500] if dump else "")
        header = json.dumps({
            "headerdata": _b64(env.encode()),
            "signature": self.crypto.sign(env),
            "mastertoken": self.crypto.mastertoken})
        return header + json.dumps(self._chunk(mid, data=data))

    # -- transport -----------------------------------------------------------

    def _params(self, req_name: str, viewable_id: str | int | None = None) -> str:
        # the Kodi add-on's query shape: reqId/mainContentViewableId are the
        # live browser's additions — the plain shape is what the server has
        # been answering since before the web-player crackdown
        return "?" + urlencode([("reqAttempt", "1"), ("reqName", req_name),
                                *self.client.items()])

    async def _post(self, url: str, body: str) -> str:
        r = await self.http.post(url, content=body,
                                 headers={"Content-Type": "text/plain",
                                          "Accept": "*/*"})
        if r.status_code != 200:
            raise MSLError(f"MSL POST {r.status_code}: {r.text[:200]}")
        return r.text

    @staticmethod
    def _split_chunks(text: str) -> tuple[dict, list[dict]]:
        parts = json.loads("[" + text.replace("}{", "},{") + "]")
        header = parts[0]
        if "errordata" in header:
            err = json.loads(base64.standard_b64decode(header["errordata"]))
            raise MSLError(str(err.get("errormsg", "MSL error"))[:300],
                           str(err.get("internalcode", "")))
        return header, [p for p in parts if "payload" in p]

    def _decrypt_payload(self, chunks: list[dict]) -> dict:
        out = ""
        for ch in chunks:
            env = json.loads(base64.standard_b64decode(ch["payload"]))
            plain = json.loads(self.crypto.decrypt(
                base64.standard_b64decode(env["iv"]),
                base64.standard_b64decode(env["ciphertext"])))
            out += base64.standard_b64decode(plain["data"]).decode()
        return json.loads(out)

    async def handshake(self) -> None:
        # the live web player handshakes on the licensedmanifest endpoint
        # (captured 28-dic); the nrdjs token router only carries refreshes
        text = await self._post(MSL_PROXY + self._params("licensedManifest"),
                                self._message(handshake=True))
        header, _ = self._split_chunks(text)
        hd = json.loads(base64.standard_b64decode(header["headerdata"]))
        self.crypto.parse_key_response(hd)
        self.state["msl"] = self.crypto.to_dict()

    async def ensure_keys(self) -> None:
        if not self.crypto.alive():
            await self.handshake()

    def _harvest_useridtoken(self, header: dict) -> None:
        """The responses carry the profile's useridtoken in their (encrypted)
        headerdata; the license must ride it (28-dic capture)."""
        try:
            env = json.loads(base64.standard_b64decode(header["headerdata"]))
            plain = json.loads(self.crypto.decrypt(
                base64.standard_b64decode(env["iv"]),
                base64.standard_b64decode(env["ciphertext"])))
            if plain.get("useridtoken") and not self.crypto.useridtoken:
                # only as a bootstrap: the provisioned token is authoritative
                self.crypto.useridtoken = plain["useridtoken"]
        except Exception:
            pass

    async def _call(self, request_data: dict, *, license_call: bool = False,
                    req_name: str = "prefetch/licensedManifest",
                    viewable_id: str | int | None = None,
                    license_msg: bool = False) -> dict:
        await self.ensure_keys()
        url = (MSL_LICENSE + self._params("license", viewable_id)) if license_call else \
              (MSL_PROXY + self._params(req_name, viewable_id))
        text = await self._post(url, self._message(data=request_data,
                                                   license_msg=license_msg))
        header, chunks = self._split_chunks(text)
        self._harvest_useridtoken(header)
        return self._decrypt_payload(chunks)

    async def provision(self) -> dict:
        """The player's aleProvision call (playercore AleProvisionCommand):
        it issues the useridtoken that every license must ride — a license
        without it is answered DEVICE_EOL_FINAL. The response also carries
        the socket-router servicetokens, which we have no use for."""
        await self.ensure_keys()
        data = {"version": 2, "url": "/aleProvision",
                "id": int(time.time() * 100000000), "languages": ["es"],
                "params": {"provisionRequest":
                           '{"ver":1,"scheme":"A128CBC-HS256",'
                           '"type":"SOCKETROUTER",'
                           '"keyx":{"scheme":"CLEAR"}}'},
                "echo": ""}
        url = MSL_TOKENS + self._params("aleProvision")
        text = await self._post(url, self._message(data=data))
        header, chunks = self._split_chunks(text)
        self._harvest_useridtoken(header)
        out = self._decrypt_payload(chunks)
        tok = out.get("useridtoken") if isinstance(out, dict) else None
        if tok:
            self.crypto.useridtoken = tok
        if self.crypto.useridtoken:
            self.state["msl"] = self.crypto.to_dict()
        return out

    # -- the three calls that matter ------------------------------------------

    async def manifest(self, viewable_id: str, profiles: list[str], *,
                       challenge: str | None = None,
                       sid: str = "session", xid: str | None = None) -> dict:
        params = {
            "type": "standard", "manifestVersion": "v2",
            "viewableId": viewable_id, "profiles": profiles,
            "flavor": "PRE_FETCH", "drmType": "widevine", "drmVersion": 25,
            "usePsshBox": True, "isBranching": False, "useHttpsStreams": True,
            "supportsUnequalizedDownloadables": True, "imageSubtitleHeight": 1080,
            "uiVersion": self.site.get("ui_version", ""),
            "uiPlatform": "SHAKTI",
            "clientVersion": self.site.get("client_version", CLIENT_VERSION),
            "platform": self.site.get("browserversion", ""),
            "osVersion": self.site.get("osversion", ""),
            "osName": self.site.get("osname", ""),
            "supportsPreReleasePin": True, "supportsWatermark": True,
            "showAllSubDubTracks": False,
            "titleSpecificData": {str(viewable_id): {"unletterboxed": True}},
            "videoOutputInfo": [{"type": "DigitalVideoOutputDescriptor",
                                 "outputType": "unknown",
                                 "supportedHdcpVersions": [],
                                 "isHdcpEngaged": False}],
            "preferAssistiveAudio": False, "isUIAutoPlay": False,
            "isNonMember": False,
            "desiredVmaf": "plus_lts", "desiredSegmentVmaf": "plus_lts",
            "requestSegmentVmaf": False, "supportsPartialHydration": False,
            "contentPlaygraph": ["start"], "supportsAdBreakHydration": True,
            "liveMetadataFormat": "INDEXED_SEGMENT_TEMPLATE",
            "useBetterTextUrls": True,
            "profileGroups": [{"name": "default", "profiles": profiles}],
            "licenseType": "standard",
        }
        data = {"version": 2, "url": "licensedManifest",
                "id": int(time.time() * 100000000),
                "languages": ["es"], "params": params, "echo": ""}
        if challenge:
            # the fork's DRM pre-init (PR #1811): the manifest carries the
            # CDM challenge — the server reads the CDM security level from
            # it and answers EOL to manifests that never declare a CDM;
            # the answer may already hold the license inline
            params["challenge"] = challenge
            params["challenges"] = {"default": [{
                "drmSessionId": sid, "clientTime": int(time.time()),
                "challengeBase64": challenge,
                "xid": xid or str(time.time_ns())[:18]}]}
        return await self._call(data, viewable_id=viewable_id)

    async def license(self, license_url: str, challenge_b64: str,
                      sid: str, xid: str,
                      viewable_id: str | int | None = None,
                      drm_context_id: str | int | None = None) -> dict:
        # the live player's license url (28-dic capture): the manifest href
        # already embeds our esn; the player adds the drm context on top
        url = license_url
        if drm_context_id and "drmContextId=" not in url:
            url = url + "&drmContextId=" + str(drm_context_id)
        # the fork's live shape (28-dic): the license names the browser too
        params = [{"drmSessionId": sid, "clientTime": int(time.time()),
                   "challengeBase64": challenge_b64, "xid": xid,
                   "clientVersion": self.site.get("client_version",
                                                  CLIENT_VERSION),
                   "platform": self.site.get("browserversion", ""),
                   "osVersion": self.site.get("osversion", ""),
                   "osName": self.site.get("osname", "")}]
        data = {"version": 2, "url": url,
                "id": int(time.time() * 100000000),
                "languages": ["es"], "params": params, "echo": "drmSessionId"}
        out = await self._call(data, license_call=True,
                               viewable_id=viewable_id, license_msg=True)
        result = out.get("result") or [{}]
        first = result[0] if isinstance(result, list) else result
        if isinstance(first, dict) and first.get("error"):
            raise MSLError(str(first["error"])[:300])
        return first

    async def release(self, release_url: str, sid: str, xid: str) -> None:
        params = [{"url": release_url,
                   "params": {"drmSessionId": sid, "xid": str(xid)},
                   "echo": "drmSessionId"}]
        data = {"version": 2, "url": "/bundle",
                "id": int(time.time() * 100000000),
                "languages": ["es"], "params": params, "echo": ""}
        try:
            await self._call(data, req_name="release/license")
        except MSLError as e:
            log.info("va-nfl: license release failed (harmless): %s", e)
