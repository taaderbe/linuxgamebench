"""Check the signature of a downloaded AppImage: ed25519 (RFC 8032, section 6, verification only) inside OpenSSH's
signature file (SSHSIG, written by `ssh-keygen -Y sign -n lgb-appimage`, see scripts/sign_appimage.sh).

Plain Python on purpose: the standard library has no ed25519, `cryptography` would be a large package in the bundle, and
`ssh-keygen` is not on every system and would run with the AppImage's LD_LIBRARY_PATH. Only public data goes through
this code, so it does not need to run in constant time. There is one key and no way to pass another one.

    python3 -I signature.py <file> <file.sig>    exit 0 when the signature is good (scripts/sign_appimage.sh)
"""

import base64
import hashlib
import sys
from pathlib import Path

PUBLIC_KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIO4+0oQ4ez/kL7VBNRCEE1KGNDewb6fcslCeIomXBlY5"
NAMESPACE = "lgb-appimage"

_BEGIN, _END = "-----BEGIN SSH SIGNATURE-----", "-----END SSH SIGNATURE-----"
_MAGIC = b"SSHSIG"

_P = 2**255 - 19
_L = 2**252 + 27742317777372353535851937790883648493
_D = -121665 * pow(121666, -1, _P) % _P
_SQRT_M1 = pow(2, (_P - 1) // 4, _P)


def _add(a: tuple, b: tuple) -> tuple:
    """Point addition in extended coordinates (X, Y, Z, T)."""
    e, f = (a[1] - a[0]) * (b[1] - b[0]) % _P, (a[1] + a[0]) * (b[1] + b[0]) % _P
    g, h = 2 * a[3] * b[3] * _D % _P, 2 * a[2] * b[2] % _P
    i, j, k, m = f - e, h - g, h + g, f + e
    return i * j % _P, k * m % _P, j * k % _P, i * m % _P


def _multiply(scalar: int, point: tuple) -> tuple:
    result = (0, 1, 1, 0)
    while scalar:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _decode(data: bytes):
    """The point in 32 bytes (section 5.1.3), None when there is no such point."""
    number = int.from_bytes(data, "little")
    y, sign = number & (2**255 - 1), number >> 255
    if y >= _P:
        return None
    square = (y * y - 1) * pow(_D * y * y + 1, -1, _P) % _P
    if square == 0:
        return None if sign else (0, y, 1, 0)
    x = pow(square, (_P + 3) // 8, _P)
    if (x * x - square) % _P:
        x = x * _SQRT_M1 % _P
    if (x * x - square) % _P:
        return None
    if x & 1 != sign:
        x = _P - x
    return x, y, 1, x * y % _P


_BASE = _decode((4 * pow(5, -1, _P) % _P).to_bytes(32, "little"))


def ed25519_verify(public: bytes, message: bytes, signature: bytes) -> bool:
    """RFC 8032, 5.1.7, with s < L and the strict form of the equation: [s]B = R + [k]A."""
    if len(public) != 32 or len(signature) != 64:
        return False
    key, point_r = _decode(public), _decode(signature[:32])
    s = int.from_bytes(signature[32:], "little")
    if key is None or point_r is None or s >= _L:
        return False
    k = int.from_bytes(hashlib.sha512(signature[:32] + public + message).digest(), "little") % _L
    left, right = _multiply(s, _BASE), _add(point_r, _multiply(k, key))
    return not ((left[0] * right[2] - right[0] * left[2]) % _P or (left[1] * right[2] - right[1] * left[2]) % _P)


def _fields(blob: bytes, count: int) -> list:
    """`count` length-prefixed strings that fill `blob` exactly."""
    found, at = [], 0
    for _ in range(count):
        end = at + 4 + int.from_bytes(blob[at:at + 4], "big")
        if at + 4 > len(blob) or end > len(blob):
            raise ValueError("cut off")
        found.append(blob[at + 4:end])
        at = end
    if at != len(blob):
        raise ValueError("trailing data")
    return found


def _string(data: bytes) -> bytes:
    return len(data).to_bytes(4, "big") + data


def _check(path: Path, text: str) -> bool:
    lines = text.strip().splitlines()
    if len(lines) < 3 or lines[0] != _BEGIN or lines[-1] != _END:
        return False
    blob = base64.b64decode("".join(lines[1:-1]), validate=True)
    if blob[:6] != _MAGIC or blob[6:10] != (1).to_bytes(4, "big"):
        return False
    key, namespace, reserved, hash_name, signature = _fields(blob[10:], 5)
    algorithm, raw = _fields(signature, 2)
    trusted = base64.b64decode(PUBLIC_KEY.split()[1])
    if key != trusted or namespace != NAMESPACE.encode() or hash_name != b"sha512" or algorithm != b"ssh-ed25519":
        return False
    digest = hashlib.sha512()
    with open(path, "rb") as stream:
        for chunk in iter(lambda: stream.read(2**20), b""):
            digest.update(chunk)
    signed = _MAGIC + _string(namespace) + _string(reserved) + _string(hash_name) + _string(digest.digest())
    return ed25519_verify(_fields(trusted, 2)[1], signed, raw)


def verify_file(path, signature_text: str) -> bool:
    """True only for a file signed with PUBLIC_KEY in namespace NAMESPACE with sha512. Never raises."""
    try:
        return _check(Path(path), signature_text)
    except Exception:
        return False


if __name__ == "__main__":
    sys.exit(0 if verify_file(sys.argv[1], Path(sys.argv[2]).read_text()) else 1)
