"""Encrypted at-rest secrets for va-hbo.

The core keeps plugin config in the SQLite KV **in the clear** — `vass/db.py`
says so out loud ("encryption is left for when there's external exposure"),
and a Netflix password buys a whole member session, so it does not belong in
a database that gets backed up to who-knows-where.

The plugin therefore keeps its own vault:

    <VASS_DATA_DIR>/va-hbo.key      32 random bytes, 0600
    <VASS_DATA_DIR>/va-hbo.vault    AES-GCM sealed items, 0600

The key never enters the database and the database never holds the password,
which is the honest scope of this: it survives a stolen `vass.db` and a
casual `sqlite3 .dump`, it does **not** survive someone with a shell on the
box (the key sits next to the vault, as it must). The real fix is core-wide —
the note is in the server lane's INBOX; until then this is what a plugin can
do on its own.

If `cryptography` is missing the vault reports itself unavailable and the
plugin refuses to store anything rather than fall back to plaintext.
"""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path

MAGIC = "vahbo1"


class VaultUnavailable(RuntimeError):
    """No crypto backend, or the files on disk can't be used."""


def _backend():
    """AES-GCM seal/open from `cryptography` (the only backend we accept)."""
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError as e:  # pragma: no cover - depends on the install
        raise VaultUnavailable(
            "the 'cryptography' package is not installed: va-hbo refuses to "
            "store credentials without it") from e
    return AESGCM


class Vault:
    """Sealed key/value items in one file, keyed by name."""

    def __init__(self, directory: str | os.PathLike | None = None) -> None:
        base = Path(directory) if directory else _default_dir()
        self.key_file = base / "va-hbo.key"
        self.vault_file = base / "va-hbo.vault"
        self._aesgcm = None            # lazy: importing is not the same as using
        self._error = ""

    # -- availability ------------------------------------------------------

    def available(self) -> bool:
        try:
            self._cipher()
            return True
        except VaultUnavailable as e:
            self._error = str(e)
            return False

    @property
    def error(self) -> str:
        return self._error

    # -- internals ---------------------------------------------------------

    def _cipher(self):
        if self._aesgcm is None:
            backend = _backend()
            self._aesgcm = backend(self._key_bytes())
        return self._aesgcm

    def _key_bytes(self) -> bytes:
        self.key_file.parent.mkdir(parents=True, exist_ok=True)
        if self.key_file.exists():
            raw = self.key_file.read_bytes()
            if len(raw) != 32:
                raise VaultUnavailable(f"{self.key_file} is not a 32-byte key")
            return raw
        key = os.urandom(32)
        # O_EXCL + 0600 from the start: a world-readable key is no key at all.
        fd = os.open(self.key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            os.write(fd, key)
        finally:
            os.close(fd)
        return key

    def _read_items(self) -> dict:
        if not self.vault_file.exists():
            return {}
        try:
            doc = json.loads(self.vault_file.read_text())
        except ValueError as e:
            raise VaultUnavailable(f"{self.vault_file} is not readable: {e}") from e
        if doc.get("magic") != MAGIC:
            raise VaultUnavailable(f"{self.vault_file} is not a va-hbo vault")
        return doc.get("items") or {}

    def _write_items(self, items: dict) -> None:
        tmp = self.vault_file.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, json.dumps({"magic": MAGIC, "items": items}).encode())
        finally:
            os.close(fd)
        os.replace(tmp, self.vault_file)

    # -- public API --------------------------------------------------------

    def get(self, name: str) -> str | None:
        """The sealed value for `name`, or None (wrong key reads as None)."""
        blob = self._read_items().get(name)
        if not blob:
            return None
        raw = base64.b64decode(blob)
        nonce, ct = raw[:12], raw[12:]
        try:
            return self._cipher().decrypt(nonce, ct, None).decode()
        except Exception:
            raise VaultUnavailable("the vault does not open with this key "
                                   f"({self.key_file})") from None

    def set(self, name: str, value: str) -> None:
        items = self._read_items()
        nonce = os.urandom(12)
        ct = self._cipher().encrypt(nonce, value.encode(), None)
        items[name] = base64.b64encode(nonce + ct).decode()
        self._write_items(items)

    def delete(self, name: str) -> None:
        items = self._read_items()
        if items.pop(name, None) is not None:
            self._write_items(items)


def _default_dir() -> Path:
    """VA's data dir (the same env the core reads), cwd as the last resort."""
    return Path(os.environ.get("VASS_DATA_DIR") or os.getcwd())
