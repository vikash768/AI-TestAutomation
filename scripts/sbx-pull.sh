#!/usr/bin/env bash
# sbx-pull — copy a file OUT of the sealed sandbox VM via the QEMU guest agent (no network).
# The sealed guest has no network path to the host, so results come back over virtio-serial using
# guest-file-open / guest-file-read (chunked, any size) / guest-file-close.
#
# usage:  sudo sbx-pull /opt/qa/out/<run-id>/bundle.tar.gz ./bundle.tar.gz
# env:    SBX_DOM (default sandbox-vm)
# Verifies the copy against <guest-path>.sha256 if that file exists in the guest.
set -euo pipefail
DOM="${SBX_DOM:-sandbox-vm}"
SRC="${1:?usage: sbx-pull <guest-path> <local-path>}"
DST="${2:?usage: sbx-pull <guest-path> <local-path>}"

agent() { virsh qemu-agent-command "$DOM" "$1"; }

h=$(agent "{\"execute\":\"guest-file-open\",\"arguments\":{\"path\":\"$SRC\",\"mode\":\"rb\"}}" \
      | python3 -c 'import json,sys;print(json.load(sys.stdin)["return"])')
: > "$DST"
while :; do
  resp=$(agent "{\"execute\":\"guest-file-read\",\"arguments\":{\"handle\":$h,\"count\":1048576}}")
  eof=$(printf '%s' "$resp" | python3 -c '
import base64,json,sys
r=json.load(sys.stdin)["return"]
sys.stdout.write("EOF" if r.get("eof") else "")
open(sys.argv[1],"ab").write(base64.b64decode(r.get("buf-b64","")))' "$DST")
  [ "$eof" = "EOF" ] && break
done
agent "{\"execute\":\"guest-file-close\",\"arguments\":{\"handle\":$h}}" >/dev/null
echo "pulled $(wc -c < "$DST") bytes -> $DST"

# optional integrity check against the guest-side sha256
want=$(agent "{\"execute\":\"guest-exec\",\"arguments\":{\"path\":\"/bin/cat\",\"arg\":[\"$SRC.sha256\"],\"capture-output\":true}}" 2>/dev/null \
  | python3 -c 'import json,sys;print(json.load(sys.stdin)["return"].get("pid",""))' || true)
if [ -n "${want:-}" ]; then
  sleep 1
  g=$(agent "{\"execute\":\"guest-exec-status\",\"arguments\":{\"pid\":$want}}" \
      | python3 -c 'import base64,json,sys;r=json.load(sys.stdin)["return"];print(base64.b64decode(r.get("out-data","")).decode(errors="replace").split()[0] if r.get("out-data") else "")')
  l=$(shasum -a 256 "$DST" 2>/dev/null | cut -d" " -f1 || sha256sum "$DST" | cut -d" " -f1)
  if [ -n "$g" ]; then [ "$g" = "$l" ] && echo "sha256 OK: $l" || { echo "SHA256 MISMATCH guest=$g local=$l" >&2; exit 1; }; fi
fi
