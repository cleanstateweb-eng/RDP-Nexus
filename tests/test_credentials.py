"""The auto-unlock password store: real Windows DPAPI encryption, in a temporary folder."""

import pytest

from credentials import CredentialStore, protect, unprotect


def test_dpapi_round_trip():
    blob = protect(b"secret")
    assert blob != b"secret" and unprotect(blob) == b"secret"


def test_save_load_clear(tmp_path):
    store = CredentialStore(str(tmp_path / "unlock.dat"))
    assert not store.has_password() and store.load() is None
    store.save("Pa55word!€")
    assert store.has_password() and store.load() == "Pa55word!€"
    raw = (tmp_path / "unlock.dat").read_bytes()
    assert b"Pa55word" not in raw and "Pa55word".encode("utf-16-le") not in raw  # never stored as plain text
    store.save("another")
    assert store.load() == "another"
    store.clear()
    assert not store.has_password() and store.load() is None
    store.clear()  # forgetting twice is fine


@pytest.mark.parametrize("bad", ["", "x" * 257, "line\nbreak", None])
def test_rejects_unusable_passwords(tmp_path, bad):
    store = CredentialStore(str(tmp_path / "unlock.dat"))
    with pytest.raises(ValueError):
        store.save(bad)
    assert not store.has_password()


def test_damaged_or_foreign_file_is_ignored(tmp_path):
    path = tmp_path / "unlock.dat"
    path.write_bytes(b"not ours")
    assert CredentialStore(str(path)).load() is None
    path.write_bytes(b"RNXU1" + b"\x00" * 40)  # right header, blob that DPAPI can't open
    assert CredentialStore(str(path)).load() is None
