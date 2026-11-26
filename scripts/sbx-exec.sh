#!/usr/bin/env bash
# sbx-exec — run a command INSIDE the sealed sandbox VM via the QEMU guest agent (virtio-serial).
#
# The sealed VM has no network path to the host (the host nftables seal drops everything from
# virbr-sbx, by design), so this is the control channel: host-initiated request/response over the
# virtio-serial port org.qemu.guest_agent.0 — no IP networking involved. Runs as root in the guest.
#
# usage:  sudo sbx-exec /usr/bin/python3 -V
#         sudo sbx-exec /bin/sh -c 'ip -br addr'
# env:    SBX_DOM (default sandbox-vm), SBX_TIMEOUT seconds (default 600)
# Prints the guest command's stdout/stderr and exits with its exit code (124 on timeout).
set -euo pipefail
DOM="${SBX_DOM:-sandbox-vm}"
TIMEOUT="${SBX_TIMEOUT:-600}"
[ $# -ge 1 ] || { echo "usage: sbx-exec <absolute-path> [args...]" >&2; exit 2; }

req=$(python3 -c 'import json,sys; print(json.dumps({"execute":"guest-exec","arguments":{"path":sys.argv[1],"arg":sys.argv[2:],"capture-output":True}}))' "$@")
pid=$(virsh qemu-agent-command "$DOM" "$req" | python3 -c 'import json,sys; print(json.load(sys.stdin)["return"]["pid"])')

waited=0
while :; do
  st=$(virsh qemu-agent-command "$DOM" "{\"execute\":\"guest-exec-status\",\"arguments\":{\"pid\":$pid}}")
  if [ "$(printf '%s' "$st" | python3 -c 'import json,sys; print(json.load(sys.stdin)["return"]["exited"])')" = "True" ]; then
    break
  fi
  if [ "$waited" -ge "$TIMEOUT" ]; then echo "sbx-exec: timed out after ${TIMEOUT}s (guest pid $pid)" >&2; exit 124; fi
  sleep 1; waited=$((waited + 1))
done

printf '%s' "$st" | python3 -c '
import base64, json, sys
r = json.load(sys.stdin)["return"]
sys.stdout.write(base64.b64decode(r.get("out-data", "")).decode(errors="replace"))
sys.stderr.write(base64.b64decode(r.get("err-data", "")).decode(errors="replace"))
if r.get("out-truncated") or r.get("err-truncated"):
    sys.stderr.write("\n[sbx-exec: output truncated by guest agent]\n")
sys.exit(r.get("exitcode", 1))'
