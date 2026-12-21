"""The OPPlus request signer — the one piece of va-movistar that is a private,
unpublished contract with Telefónica's gateway, so it lives on its own.

The portal (`ver.movistarplus.es`) signs its login POST with an OAuth1-style
HMAC-SHA1 over a static key embedded in its public JS bundle (extracted
dynamically by hooking ``crypto.subtle`` and verified by HMAC match against
real captures — see ``../RESEARCH-movistarplus.md`` §1). Only the login
endpoint demands the signature; every other call accepts the Bearer plain,
but signing everything costs nothing and matches what the portal does.

If Telefónica ever rotates ``web_2606``/the key, the login starts answering
401 HTML and this module is the only file that changes. Nothing else in the
plugin knows how the blob is built.

The base string is::

    METHOD&urlencode(host+path)&urlencode(sorted "k=v" joined with &)

signed params: ``{Basic|Bearer}=<token>`` + the URL's query params + (the
login's body params, Basic scheme only) + ``consumer_key``, ``nonce``,
``signature_method``, ``timestamp``, ``version``. The header::

    Authorization: OPPlus <Scheme>=<token>,Signature=<base64 of the params>
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import random
import string
import time
import urllib.parse

HMAC_KEY = b"mldVDYwX6pO40DRNiPBjpWQCzSYofaM4"   # static in the portal's public JS
CONSUMER_KEY = "web_2606"


def _q(s: str) -> str:
    return urllib.parse.quote(s, safe="")


def qp(url: str) -> list[str]:
    """The URL's query params as the raw ``k=v`` strings the signature wants."""
    qs = urllib.parse.urlparse(url).query
    return [kv for kv in qs.split("&") if kv]


def opplus_header(method: str, url: str, token: str, scheme: str = "Bearer",
                  extra_params: list[str] | None = None) -> str:
    """The full ``Authorization: OPPlus …`` header value for one request.

    ``extra_params`` replaces the URL's query params in the signed set (the
    login signs its body params too — pass ``qp(url) + body.split('&')``).
    """
    u = urllib.parse.urlparse(url)
    nonce = base64.b64encode(
        ("".join(random.choices(string.ascii_lowercase + string.digits, k=9))
         + str(int(time.time() * 1000))).encode()).decode()
    ts = str(int(time.time()))
    params: dict[str, str] = {scheme: token}
    for kv in (extra_params if extra_params is not None else qp(url)):
        k, _, v = kv.partition("=")
        params[k] = v
    params.update({"consumer_key": CONSUMER_KEY, "nonce": nonce,
                   "signature_method": "HMAC-SHA1", "timestamp": ts,
                   "version": "1.0"})
    joined = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    base = f"{method.upper()}&{_q(u.netloc + u.path)}&{_q(joined)}"
    sig = base64.b64encode(
        hmac.new(HMAC_KEY, base.encode(), hashlib.sha1).digest()).decode()
    blob = base64.b64encode(
        f'consumer_key="{CONSUMER_KEY}",nonce="{nonce}",'
        f'signature_method="HMAC-SHA1",signature="{sig}",'
        f'timestamp="{ts}",version="1.0"'.encode()).decode()
    return f"OPPlus {scheme}={token},Signature={blob}"
