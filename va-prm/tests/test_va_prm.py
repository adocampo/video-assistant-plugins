"""va-prm vault: the seal must hold before any credential touches it."""
import pytest

from va_prm.vault import Vault, VaultUnavailable


def test_seal_roundtrip(tmp_path):
    v = Vault(tmp_path)
    assert v.available()
    v.set("password", "secreta-ñ 123")
    assert v.get("password") == "secreta-ñ 123"
    v.delete("password")
    assert v.get("password") is None


def test_key_is_born_private(tmp_path):
    v = Vault(tmp_path)
    v.set("x", "y")
    assert v.key_file.stat().st_mode & 0o077 == 0
    assert v.vault_file.stat().st_mode & 0o077 == 0


def test_wrong_key_refuses(tmp_path):
    v = Vault(tmp_path)
    v.set("password", "x")
    (tmp_path / "va-prm.key").write_bytes(b"\x00" * 32)
    with pytest.raises(VaultUnavailable):
        Vault(tmp_path).get("password")
