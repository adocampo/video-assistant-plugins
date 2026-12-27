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
MSL_LICENSE = "https://www.netflix.com/nq/msl_v1/cadmium/pbo_licenses/%5E1.0.0/router"

# The web player's identity strings — captured 27-dic from the live site.
# They ride the query string of every MSL call; an empty one is a fingerprint
# of its own, so we wear the browser's coat (same UA as the session).
CLIENT_INFO = {
    "clienttype": "akira",
    "uiversion": "v3:64421a0:79029d9",
    "browsername": "chrome",
    "browserversion": "143.0.0.0",
    "osname": "linux",
    "osversion": "6.17.0",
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
                             "keypairid": "va-nfl"}}]

    def parse_key_response(self, header_data: dict) -> None:
        krd = header_data["keyresponsedata"]
        tokendata = json.loads(
            base64.standard_b64decode(krd["mastertoken"]["tokendata"]))
        self.mastertoken = krd["mastertoken"]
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

    def __init__(self, http, esn: str, state: dict | None = None) -> None:
        self.http = http
        self.esn = esn
        self.state = state if state is not None else {}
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

    def _message(self, *, handshake: bool = False, data=None) -> str:
        """One MSL message: header + payload JSONs concatenated, sharing one
        messageid (the reference builds both halves from the same counter)."""
        mid = self._rnd.randint(0, 2**52)
        hd: dict = {"messageid": mid, "renewable": True,
                    "capabilities": {"languages": ["es-ES"], "compressionalgos": []}}
        if handshake:
            # the live web player's handshake shape (captured 27-dic): it adds
            # timestamp/nonreplayable/handshake to the reference's shape
            hd = {"timestamp": int(time.time()), "messageid": mid,
                  "nonreplayable": False, "renewable": True, "handshake": True,
                  "capabilities": {"compressionalgos": ["LZW"], "languages": [],
                                   "encoderformats": []},
                  "keyrequestdata": self.crypto.key_request_data()}
            header = json.dumps({
                "entityauthdata": {"scheme": "NONE",
                                   "authdata": {"identity": self.esn}},
                "headerdata": _b64(json.dumps(hd).encode()),
                "signature": ""}, sort_keys=True)
            return header + json.dumps(self._chunk(mid, encrypt=False))
        hd["sender"] = self.esn
        cookies = self.http.cookies
        hd["userauthdata"] = {
            "scheme": "NETFLIXID",
            "authdata": {"netflixid": cookies["NetflixId"],
                         "securenetflixid": cookies["SecureNetflixId"]}}
        env = self.crypto.encrypt(json.dumps(hd), self.esn)
        header = json.dumps({
            "headerdata": _b64(env.encode()),
            "signature": self.crypto.sign(env),
            "mastertoken": self.crypto.mastertoken})
        return header + json.dumps(self._chunk(mid, data=data))

    # -- transport -----------------------------------------------------------

    @staticmethod
    def _params(req_name: str) -> str:
        return "?" + urlencode([("reqAttempt", "1"), ("reqName", req_name),
                                *CLIENT_INFO.items()])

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
        text = await self._post(MSL_PROXY + self._params("prefetch/licensedManifest"),
                                self._message(handshake=True))
        header, _ = self._split_chunks(text)
        hd = json.loads(base64.standard_b64decode(header["headerdata"]))
        self.crypto.parse_key_response(hd)
        self.state["msl"] = self.crypto.to_dict()

    async def ensure_keys(self) -> None:
        if not self.crypto.alive():
            await self.handshake()

    async def _call(self, request_data: dict, *, license_call: bool = False,
                    req_name: str = "prefetch/licensedManifest") -> dict:
        await self.ensure_keys()
        url = (MSL_LICENSE + self._params("license")) if license_call else \
              (MSL_PROXY + self._params(req_name))
        text = await self._post(url, self._message(data=request_data))
        _, chunks = self._split_chunks(text)
        return self._decrypt_payload(chunks)

    # -- the three calls that matter ------------------------------------------

    async def manifest(self, viewable_id: str, profiles: list[str]) -> dict:
        params = {
            "type": "standard", "manifestVersion": "v2",
            "viewableId": viewable_id, "profiles": profiles,
            "flavor": "PRE_FETCH", "drmType": "widevine", "drmVersion": 25,
            "usePsshBox": True, "isBranching": False, "useHttpsStreams": True,
            "supportsUnequalizedDownloadables": True, "imageSubtitleHeight": 1080,
            "uiVersion": "", "uiPlatform": "SHAKTI", "clientVersion": CLIENT_VERSION,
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
        return await self._call(data)

    async def license(self, license_url: str, challenge_b64: str,
                      sid: str, xid: str) -> dict:
        params = [{"drmSessionId": sid, "clientTime": int(time.time()),
                   "challengeBase64": challenge_b64, "xid": xid,
                   "clientVersion": CLIENT_VERSION}]
        data = {"version": 2, "url": license_url,
                "id": int(time.time() * 100000000),
                "languages": ["es"], "params": params, "echo": "drmSessionId"}
        out = await self._call(data, license_call=True)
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
