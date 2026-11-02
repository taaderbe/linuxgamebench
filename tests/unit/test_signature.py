"""AppImage signatures: ed25519 verification in plain Python (RFC 8032, section 5.1.7, with the s < L rule) and the OpenSSH
signature file around it (`ssh-keygen -Y sign -n lgb-appimage`). Real signatures come from throw-away keys (conftest.signer);
ssh-keygen is the second opinion. The release key's private half is never part of a test."""

import base64
import hashlib
import importlib
import subprocess
from pathlib import Path

import pytest

L = 2**252 + 27742317777372353535851937790883648493       # order of the ed25519 base point
RELEASE_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIO4+0oQ4ez/kL7VBNRCEE1KGNDewb6fcslCeIomXBlY5"
# RFC 8032, section 7.1: public key, message, signature
VECTORS = {
    "empty": ("d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a", "",
              "e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b"),
    "one-byte": ("3d4017c3e843895a92b70aa74d1b7ebc9c982ccf2ec4968cc0cd55f12af4660c", "72",
                 "92a009a9f0d4cab8720e820b5f642540a2b27b5416503f8fb3762223ebdb69da085ac1e43e15996e458f3613d0f11d8c387b2eaeb4302aeeb00d291612bb0c00"),
    "two-bytes": ("fc51cd8e6218a1a38da47ed00230f0580816ed13ba3303ac5deb911548908025", "af82",
                  "6291d657deec24024827e69c3abe01a30ce548a284743a445e3680d7db5ac3ac18ff9b538d16f290ae67f760984dc6594a7c15e9716ed28dc027beceea1ec40a"),
    "sha512-of-abc": ("ec172b93ad5e563bf4932c70e1245034c35467ef2efd4d64ebf819683467e2bf", hashlib.sha512(b"abc").hexdigest(),
                      "dc2a4459e7369633a52b1bf277839a00201009a3efbf3ecb69bea2186c26b58909351fc9ac90b3ecfdfbc7c66431e0303dca179c138ac17ad9bef1177331a704"),
}


@pytest.fixture
def sg():
    return importlib.import_module("linux_game_benchmark.signature")


def vector(name):
    return tuple(bytes.fromhex(part) for part in VECTORS[name])


def flip(data, index, bit=0):
    data = bytearray(data)
    data[index] ^= 1 << bit
    return bytes(data)


def plus_l(s):
    return (int.from_bytes(s, "little") + L).to_bytes(32, "little")


def test_the_built_in_key_and_namespace(sg):
    assert sg.PUBLIC_KEY.split()[:2] == RELEASE_KEY.split() and sg.NAMESPACE == "lgb-appimage"


@pytest.mark.parametrize("name", VECTORS)
def test_rfc8032_vectors_verify(sg, name):
    public, message, signature = vector(name)
    assert sg.ed25519_verify(public, message, signature) is True


# each case changes one thing about the second vector: nothing but a valid triple may pass
BAD = {
    "signature-R-bit": lambda p, m, s: (p, m, flip(s, 0)),
    "signature-S-bit": lambda p, m, s: (p, m, flip(s, 40)),
    "signature-last-bit": lambda p, m, s: (p, m, flip(s, 63, 7)),
    "message-bit": lambda p, m, s: (p, flip(m, 0), s),
    "message-longer": lambda p, m, s: (p, m + b"\0", s),
    "key-bit": lambda p, m, s: (flip(p, 5), m, s),
    "key-sign-bit": lambda p, m, s: (flip(p, 31, 7), m, s),
    "other-key": lambda p, m, s: (vector("empty")[0], m, s),
    "s-plus-L": lambda p, m, s: (p, m, s[:32] + plus_l(s[32:])),
    "s-equals-L": lambda p, m, s: (p, m, s[:32] + L.to_bytes(32, "little")),
    "key-31-bytes": lambda p, m, s: (p[:31], m, s),
    "key-33-bytes": lambda p, m, s: (p + b"\0", m, s),
    "key-empty": lambda p, m, s: (b"", m, s),
    "signature-63-bytes": lambda p, m, s: (p, m, s[:63]),
    "signature-65-bytes": lambda p, m, s: (p, m, s + b"\0"),
    "signature-empty": lambda p, m, s: (p, m, b""),
}


@pytest.mark.parametrize("case", BAD)
def test_ed25519_verify_refuses_anything_else(sg, case):
    assert sg.ed25519_verify(*BAD[case](*vector("one-byte"))) is False


# --- the signature file: ssh-keygen makes it, verify_file reads it ---

DATA = b"AppImage " * (3 * 2**17) + b"end"           # a little over 3 MiB: more than one read


def armor(blob):
    body = base64.b64encode(blob).decode()
    return "-----BEGIN SSH SIGNATURE-----\n" + "\n".join(body[i:i + 70] for i in range(0, len(body), 70)) + "\n-----END SSH SIGNATURE-----\n"


def unarmor(text):
    return base64.b64decode("".join(text.strip().splitlines()[1:-1]))


@pytest.fixture(scope="module")
def made(signer):
    """(signature text, data) per kind of signature, made once."""
    return {"good": (signer.sign(DATA), DATA), "wrong-namespace": (signer.sign(DATA, "a", "other"), DATA),
            "other-key": (signer.sign(DATA, "b"), DATA), "modified-file": (signer.sign(DATA), DATA[:-1] + b"X"),
            "sha256": (signer.sign(DATA, "a", "lgb-appimage", "-O", "hashalg=sha256"), DATA)}


@pytest.fixture
def signed(sg, signer, made, monkeypatch):
    monkeypatch.setattr(sg, "PUBLIC_KEY", signer.pub("a"))      # the release key is replaced by the throw-away key "a"
    return made


@pytest.mark.parametrize("kind, ours, theirs", [
    ("good", True, True), ("wrong-namespace", False, False), ("other-key", False, False), ("modified-file", False, False),
    ("sha256", False, True),   # ssh-keygen takes sha256 too, the AppImage signature is sha512 only
])
def test_verify_file_agrees_with_ssh_keygen(sg, signer, signed, tmp_path, kind, ours, theirs):
    text, data = signed[kind]
    image, sigfile, allowed = tmp_path / "image", tmp_path / "image.sig", tmp_path / "allowed"
    image.write_bytes(data)
    sigfile.write_text(text)
    allowed.write_text(f'signer namespaces="lgb-appimage" {signer.pub("a")}\n')
    done = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(allowed), "-I", "signer", "-n", "lgb-appimage", "-s", str(sigfile)],
                          input=data, capture_output=True, timeout=30)
    assert (done.returncode == 0) is theirs
    assert sg.verify_file(image, text) is ours


TAMPERED = {   # a valid signature with one detail changed that the signature itself does not cover
    "magic": lambda b: b"SSHSIX" + b[6:],
    "version-2": lambda b: b[:6] + (2).to_bytes(4, "big") + b[10:],
    "signature-bit": lambda b: flip(b, len(b) - 20),
    "s-plus-L": lambda b: b[:-32] + plus_l(b[-32:]),
}
JUNK = {   # not a signature of this program's files, in several ways (given the good signature text)
    "empty": lambda g: "", "blank": lambda g: "  \n", "garbage": lambda g: "not a signature",
    "foreign-armor": lambda g: g.replace("SSH SIGNATURE", "PGP SIGNATURE"), "foreign-begin-line": lambda g: g.replace("BEGIN SSH", "BEGIN PGP"),
    "foreign-end-line": lambda g: g.replace("END SSH", "END PGP"), "no-end-line": lambda g: g.rsplit("-----END", 1)[0],
    "truncated": lambda g: g[:len(g) // 2], "armor-without-body": lambda g: "-----BEGIN SSH SIGNATURE-----\n-----END SSH SIGNATURE-----\n",
    "other-text-inside": lambda g: "-----BEGIN SSH SIGNATURE-----\nU1NIU0lHAAAAAQ\n-----END SSH SIGNATURE-----\n",
}


@pytest.mark.parametrize("case", [*TAMPERED, *JUNK])
def test_verify_file_refuses_a_damaged_signature_and_never_raises(sg, signed, tmp_path, case):
    good = signed["good"][0]
    text = armor(TAMPERED[case](unarmor(good))) if case in TAMPERED else JUNK[case](good)
    image = tmp_path / "image"
    image.write_bytes(DATA)
    assert sg.verify_file(image, text) is False
    assert sg.verify_file(image, good) is True            # the same file and key: it was the signature


def test_verify_file_of_a_missing_file_is_false(sg, signed, tmp_path):
    assert sg.verify_file(tmp_path / "missing", signed["good"][0]) is False


def test_the_signing_script_signs_and_refuses_a_key_that_is_not_the_release_key(sg, signer, tmp_path, monkeypatch):
    script = Path(__file__).resolve().parents[2] / "scripts" / "sign_appimage.sh"
    image = tmp_path / "App.AppImage"
    image.write_bytes(DATA)
    done = subprocess.run(["bash", str(script), str(image), str(signer.folder / "a")], capture_output=True, text=True, timeout=60)
    assert done.returncode == 3, done.stderr              # 3: the signature is made, but not by the key the clients trust
    monkeypatch.setattr(sg, "PUBLIC_KEY", signer.pub("a"))
    assert sg.verify_file(image, (tmp_path / "App.AppImage.sig").read_text()) is True
    assert subprocess.run(["bash", str(script)], capture_output=True, timeout=30).returncode not in (0, 3)    # no arguments
