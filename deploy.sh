#!/bin/bash
# Upload a candidate outside the live checkout and run unprivileged Pi tests.
# No privilege escalation, release selection, unit installation or restart.

set -euo pipefail

PI="${PI:-s3-coaching@192.168.0.252}"
ROOT="$(cd "$(dirname "$0")" && pwd)"

if [ "$#" -ne 0 ]; then
  echo "usage: ./deploy.sh (upload + test only). For installation/rollback see docs/S1_DEPLOYMENT.md." >&2
  exit 2
fi

if [ "${S2B_GATE_B_APPROVED:-}" != "yes" ]; then
  echo "refusing deploy: S2B_GATE_B_APPROVED is not yes." >&2
  exit 1
fi

python3 "$ROOT/deploy_guard.py"

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
digest=$(python3 -I "$ROOT/release.py" build "$tmp/candidate.tar")
[[ "$digest" =~ ^[0-9a-f]{64}$ ]]
printf 'Workstation SHA-256: %s\n' "$digest"
ssh -T -- "$PI" "expected=$digest;"'
  set -eu
  test "$(id -u)" != 0 || { echo "upload as the non-root deploy account" >&2; exit 1; }
  umask 077
  dir=$(mktemp -d /var/tmp/procon-upload.XXXXXXXX)
  cd "$dir"
  cat > candidate.tar
  echo "$expected  candidate.tar" | sha256sum -c -
  mkdir test-tree
  tar -xf candidate.tar -C test-tree
  cd test-tree
  python3 -EsB procon.py --self-test
  python3 -EsB -m unittest discover -s tests
  f=~/.config/procon/v1-token
  if [ ! -s "$f" ]; then
    mkdir -p ~/.config/procon && chmod 700 ~/.config/procon
    umask 077
    python3 -c "import secrets; print(secrets.token_hex(24))" > "$f"
    chmod 600 "$f"
  elif [ "$(($(stat -c %a "$f") % 100))" != 0 ]; then
    echo "refusing: $f must be mode 0600 (group/other bits clear)" >&2
    exit 1
  fi
  echo "Tested upload: $dir/candidate.tar (not installed or active)"
' < "$tmp/candidate.tar"
