#!/usr/bin/env bash
# Sign a release AppImage; the clients take no update without this signature.
#
#   scripts/sign_appimage.sh <file> <key file>     -> <file>.sig
#
# Upload <file>.sig next to the AppImage into static/downloads/ on the server. Afterwards the signature is checked with the
# code and the public key inside the client, so a wrong key shows here and not on the devices.
# Exit: 0 signed and checked, 2 wrong call, 3 signed, but not with the key the clients trust, else ssh-keygen failed.
set -euo pipefail

if [ "$#" -ne 2 ] || [ ! -f "$1" ] || [ ! -f "$2" ]; then
    echo "usage: $0 <file> <key file>" >&2
    exit 2
fi
file="$1"
key="$2"
repo="$(cd "$(dirname "$0")/.." && pwd)"

rm -f "$file.sig"
ssh-keygen -q -Y sign -n lgb-appimage -O hashalg=sha512 -f "$key" "$file"

if ! "${PYTHON:-python3}" -I "$repo/src/linux_game_benchmark/signature.py" "$file" "$file.sig"; then
    echo "$file.sig does not match the public key in signature.py: wrong key file?" >&2
    exit 3
fi
echo "signed: $file.sig"
