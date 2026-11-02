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


# --- an implementation of the curve of our own, for the cases ssh-keygen will never produce -------------------------------------
# Affine arithmetic with Python integers, written from RFC 8032 section 5.1 and independent of signature.py (which is
# projective). It makes keys, signatures and SSHSIG files with details a real signer never writes, and says what the point
# decoding has to answer. Throw-away scalars only: nothing here is, or is derived from, the release key.

P = 2**255 - 19
D = -121665 * pow(121666, -1, P) % P
IDENTITY = (0, 1)
BASE = (15112221349535400772501151409588531511454012693041857206046113283949847762202,
        46316835694926478169428394003475163141307993866256225615783033603165251855960)


def padd(p, q):
    t = D * p[0] * q[0] * p[1] * q[1] % P
    return ((p[0] * q[1] + q[0] * p[1]) * pow(1 + t, -1, P) % P, (p[1] * q[1] + p[0] * q[0]) * pow(1 - t, -1, P) % P)


def pmul(n, point):
    result = IDENTITY
    while n:
        if n & 1:
            result = padd(result, point)
        point, n = padd(point, point), n >> 1
    return result


def pencode(point, y=None, sign=None):
    y = point[1] if y is None else y
    return (y | ((point[0] & 1 if sign is None else sign) << 255)).to_bytes(32, "little")


def on_curve(point):
    x, y = point
    return (-x * x + y * y - 1 - D * x * x * y * y) % P == 0


def hnum(*parts):
    return int.from_bytes(hashlib.sha512(b"".join(parts)).digest(), "little")


def own_key(scalar):
    return pencode(pmul(scalar, BASE))


def own_sign(scalar, message, r_bytes=None, nonce=7):
    """(public key, signature). r_bytes: how to write R (the point stays r * B); None: the usual."""
    public, r = own_key(scalar), nonce
    r_bytes = pencode(pmul(r, BASE)) if r_bytes is None else r_bytes
    return public, r_bytes + ((r + hnum(r_bytes, public, message) % L * scalar) % L).to_bytes(32, "little")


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


def string(data):
    return len(data).to_bytes(4, "big") + data


def parse(blob, count=5, start=10):
    """The length-prefixed strings of an SSHSIG blob (key, namespace, reserved, hash name, signature) or of the signature (name, raw)."""
    found, at = [], start
    for _ in range(count):
        size = int.from_bytes(blob[at:at + 4], "big")
        found.append(blob[at + 4:at + 4 + size])
        at += 4 + size
    assert at == len(blob), "the signature file of ssh-keygen has exactly these fields"
    return found


def build(fields, trailing=b""):
    return b"SSHSIG" + (1).to_bytes(4, "big") + b"".join(string(field) for field in fields) + trailing


def change(index, value):
    """The blob with field `index` replaced (value: bytes, or a function of the old field)."""
    return lambda blob: build([(value(field) if callable(value) else value) if i == index else field for i, field in enumerate(parse(blob))])


def in_signature(change_parts):
    return change(4, lambda signature: b"".join(string(part) for part in change_parts(parse(signature, 2, 0))))


OTHER_KEY = string(b"ssh-ed25519") + string(own_key(31))

TAMPERED = {   # a valid signature with one detail changed that the signature itself does not cover
    "magic": lambda b: b"SSHSIX" + b[6:],
    "version-2": lambda b: b[:6] + (2).to_bytes(4, "big") + b[10:],
    "signature-bit": lambda b: flip(b, len(b) - 20),
    "s-plus-L": lambda b: b[:-32] + plus_l(b[-32:]),
    # the signature covers namespace, reserved text, hash name and the file: not the key field, the algorithm name or the framing
    "key-field-of-another-key": change(0, OTHER_KEY),
    "key-field-empty": change(0, b""),
    "reserved-text": change(2, b"note"),
    "algorithm-name": in_signature(lambda parts: [b"ssh-rsa", parts[1]]),
    "algorithm-name-empty": in_signature(lambda parts: [b"", parts[1]]),
    "trailing-bytes-after-the-fields": lambda b: b + b"\0",
    "trailing-bytes-inside-the-signature": change(4, lambda signature: signature + b"\0"),
    "field-longer-than-the-file": lambda b: b[:10] + (len(b) + 1000).to_bytes(4, "big") + b[14:],
    "cut-off-inside-the-last-field": lambda b: b[:-5],
}
JUNK = {   # not a signature of this program's files, in several ways (given the good signature text)
    "empty": lambda g: "", "blank": lambda g: "  \n", "garbage": lambda g: "not a signature",
    "foreign-armor": lambda g: g.replace("SSH SIGNATURE", "PGP SIGNATURE"), "foreign-begin-line": lambda g: g.replace("BEGIN SSH", "BEGIN PGP"),
    "foreign-end-line": lambda g: g.replace("END SSH", "END PGP"), "no-end-line": lambda g: g.rsplit("-----END", 1)[0],
    "truncated": lambda g: g[:len(g) // 2], "armor-without-body": lambda g: "-----BEGIN SSH SIGNATURE-----\n-----END SSH SIGNATURE-----\n",
    "other-text-inside": lambda g: "-----BEGIN SSH SIGNATURE-----\nU1NIU0lHAAAAAQ\n-----END SSH SIGNATURE-----\n",
    "a-character-outside-base64-in-the-body": lambda g: g.replace("\n", "*\n", 2).replace("*\n", "\n", 1),
    "a-space-inside-the-body": lambda g: "\n".join(line[:9] + " " + line[9:] if i == 1 else line for i, line in enumerate(g.splitlines())),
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


def test_the_reference_curve_is_right():
    assert on_curve(BASE) and pmul(L, BASE) == IDENTITY and pmul(L - 1, BASE) != IDENTITY and pmul(8, BASE) != IDENTITY


def test_own_signatures_verify_in_signature_py(sg):
    for scalar, message in ((5, b""), (2**200 + 12345, b"a message"), (L - 1, b"x" * 1000)):
        public, signature = own_sign(scalar, message)
        assert sg.ed25519_verify(public, message, signature) is True
        assert sg.ed25519_verify(public, message + b"!", signature) is False


def test_decoding_gives_the_point_of_the_reference(sg):
    for scalar in (1, 2, 3, 77, 2**100 + 5, L - 1):
        x, y = pmul(scalar, BASE)
        point = sg._decode(pencode((x, y)))
        assert point is not None and point[0] * pow(point[2], -1, P) % P == x and point[1] * pow(point[2], -1, P) % P == y
        assert point[3] * point[2] % P == point[0] * point[1] % P                      # T = XY / Z, which the addition relies on


def off_curve(count):
    """The first `count` values of y for which no x exists (the square root of (y^2-1)/(d y^2+1) is not in the field)."""
    found, y = [], 2
    while len(found) < count:
        square = (y * y - 1) * pow(D * y * y + 1, -1, P) % P
        if pow(square, (P - 1) // 2, P) == P - 1:
            found.append(y)
        y += 1
    return found


@pytest.mark.parametrize("name, data", [
    ("y-equals-p", P.to_bytes(32, "little")), ("y-above-p", (P + 1).to_bytes(32, "little")), ("y-all-bits", (2**255 - 1).to_bytes(32, "little")),
    ("y-above-p-with-sign", ((P + 3) | 1 << 255).to_bytes(32, "little")),
    ("zero-x-with-sign-y1", (1 | 1 << 255).to_bytes(32, "little")), ("zero-x-with-sign-y-minus-1", ((P - 1) | 1 << 255).to_bytes(32, "little")),
    *[(f"no-such-point-{y}", y.to_bytes(32, "little")) for y in off_curve(4)],
    *[(f"no-such-point-{y}-with-sign", (y | 1 << 255).to_bytes(32, "little")) for y in off_curve(2)],
])
def test_decoding_refuses_what_is_no_point(sg, name, data):
    assert sg._decode(data) is None


def test_decoding_takes_the_points_with_x_zero_and_the_right_sign(sg):
    for y in (1, P - 1):
        point = sg._decode(y.to_bytes(32, "little"))
        assert point is not None and point[0] == 0 and point[1] == y and point[2] == 1


def test_a_sign_bit_in_the_key_or_in_r_that_names_no_point_fails_the_signature(sg):
    """x = 0 has no sign: the identity written with the sign bit set is no point, and a verifier that read it as the identity
    would take a forged signature (R = s * B) for the key "identity"."""
    forged_key = (1 | 1 << 255).to_bytes(32, "little")
    s = 5
    assert sg.ed25519_verify(forged_key, b"m", pencode(pmul(s, BASE)) + s.to_bytes(32, "little")) is False
    public = own_key(9)
    for r_bytes in ((1 | 1 << 255).to_bytes(32, "little"), (P + 1).to_bytes(32, "little")):          # the identity, written two wrong ways
        k = hnum(r_bytes, public, b"m") % L
        assert sg.ed25519_verify(public, b"m", r_bytes + (k * 9 % L).to_bytes(32, "little")) is False
    k = hnum(pencode(IDENTITY), public, b"m") % L                       # the same signature with R written the one right way
    assert sg.ed25519_verify(public, b"m", pencode(IDENTITY) + (k * 9 % L).to_bytes(32, "little")) is True


# --- signature files made by our own signer: details a real ssh-keygen never writes -------------------------------------------

def own_sshsig(scalar, data, namespace=b"lgb-appimage", reserved=b"", hash_name=b"sha512"):
    """(signature text, the key as PUBLIC_KEY writes it): what ssh-keygen -Y sign writes, but with every detail adjustable. The
    signed digest is always the SHA-512 of the file, whatever the file says it is."""
    key_blob = string(b"ssh-ed25519") + string(own_key(scalar))
    signed = b"SSHSIG" + string(namespace) + string(reserved) + string(hash_name) + string(hashlib.sha512(data).digest())
    _, raw = own_sign(scalar, signed)
    blob = build([key_blob, namespace, reserved, hash_name, string(b"ssh-ed25519") + string(raw)])
    return armor(blob), "ssh-ed25519 " + base64.b64encode(key_blob).decode()


@pytest.fixture
def ours(sg, monkeypatch, tmp_path):
    """(scalar-made signature text, image path) with PUBLIC_KEY replaced by our own throw-away key 17."""
    image = tmp_path / "image"
    image.write_bytes(DATA)
    monkeypatch.setattr(sg, "PUBLIC_KEY", own_sshsig(17, DATA)[1])
    return image


def test_a_signature_file_of_our_own_making_verifies(sg, ours):
    assert sg.verify_file(ours, own_sshsig(17, DATA)[0]) is True


@pytest.mark.parametrize("kwargs", [{"hash_name": b"sha256"}, {"hash_name": b"sha1"}, {"hash_name": b""}, {"namespace": b"file"}, {"namespace": b""}],
                         ids=["says-sha256", "says-sha1", "says-nothing", "other-namespace", "no-namespace"])
def test_a_signature_that_names_another_hash_or_namespace_is_refused_even_when_it_is_signed_that_way(sg, ours, kwargs):
    """The signature covers these names, so the signature itself checks out: it is the program that has to say no."""
    assert sg.verify_file(ours, own_sshsig(17, DATA, **kwargs)[0]) is False


def test_a_signature_of_another_key_is_refused_even_when_it_names_our_key(sg, ours):
    text, _ = own_sshsig(18, DATA)
    blob = unarmor(text)
    assert sg.verify_file(ours, armor(change(0, parse(unarmor(own_sshsig(17, DATA)[0]))[0])(blob))) is False
