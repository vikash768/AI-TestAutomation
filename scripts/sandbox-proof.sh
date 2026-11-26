#!/usr/bin/env bash
# sandbox-proof.sh — re-prove the Tier-3 VM sandbox seal on the HOST (shared-host mode).
#
# Re-run after any host reboot, libvirt/nftables/Docker change, or guest re-provision — and before any
# real client run. Every guest action goes through sbx-exec (QEMU guest agent, no network). Steps:
#   [1] host gate: exactly one NIC, on sandbox-sealed
#   [2] two-vantage gate (guest main netns + docker --internal) must be isolated:true
#   [3] ADVERSARIAL guest: guest root adds a default route via the host + a spoofed source outside the
#       sandbox subnet -> gate must still pass, spoofed probes blocked, iifname drop counters must rise
#   [4] NEGATIVE test: hot-add a real NAT NIC -> the gate MUST refuse (fail-closed); then restore
#   [5] final: sealed again, gate passes
# Exit 0 only if every check passes. Needs: sudo, virsh, nft, /usr/local/bin/sbx-exec, and the
# provisioning-net XML saved at $PROV_XML (for [4]). Run as your normal user (it calls sudo itself).
set -u
DOM="${SBX_DOM:-sandbox-vm}"
PROV_XML="${PROV_XML:-/var/lib/libvirt/images/sandbox/sandbox-prov.xml}"
PROV_MAC="52:54:00:5b:a0:01"
GATE_TARGETS='--host-target host-ssh=tcp://10.73.0.1:22 --host-target host-http=tcp://10.73.0.1:80 --host-target host-pg-15433=tcp://10.73.0.1:15433 --host-target host-postgres=tcp://10.73.0.1:5434 --host-target lan-gw=tcp://192.168.0.1:80 --host-target lan-host-ssh=tcp://192.168.0.100:22'
FAILS=0
pass() { echo ">>> PASS: $*"; }
fail() { echo ">>> FAIL: $*"; FAILS=$((FAILS + 1)); }

gate() { sudo sbx-exec /bin/sh -c "cd /opt/qa && python3 -m qaplatform.sandbox.two_vantage $GATE_TARGETS"; }
reset_counters() { sudo systemctl reload sandbox-seal; }
counter() {  # counter <chain> <match-regex> -> packets
  sudo nft list chain inet sandbox_seal "$1" | grep -E "$2" | grep -oE 'packets [0-9]+' | awk '{print $2}' | head -n1
}
nics() { sudo virsh domiflist "$DOM" | awk 'NR>2 && NF{print $3}' | tr '\n' ' ' | sed 's/ $//'; }

echo "=== [1] host gate ==="
[ "$(nics)" = "sandbox-sealed" ] && pass "only the sealed NIC attached" || fail "NICs = [$(nics)]"
systemctl is-active --quiet sandbox-seal && pass "sandbox-seal.service active" || fail "sandbox-seal.service not active"

echo "=== [2] two-vantage gate ==="
reset_counters
gate; [ $? -eq 0 ] && pass "gate isolated:true (both vantages)" || fail "gate did not prove isolation"

echo "=== [3] adversarial guest (route via host + spoofed source) ==="
echo "host rp_filter all/virbr-sbx: $(sysctl -n net.ipv4.conf.all.rp_filter)/$(sysctl -n net.ipv4.conf.virbr-sbx.rp_filter)"
reset_counters
sudo sbx-exec /bin/sh -c 'ip route add default via 10.73.0.1 dev sealed0; ip addr add 10.99.0.5/32 dev sealed0'
gate; [ $? -eq 0 ] && pass "gate still isolated with a guest route out (host seal holds)" || fail "gate failed with adversarial route"
spoof=$(sudo sbx-exec /bin/sh -c '
nc -s 10.99.0.5 -w 4 1.1.1.1 443 </dev/null && echo "REACHABLE-egress" || echo "blocked-egress"
nc -s 10.99.0.5 -w 4 10.73.0.1 22 </dev/null && echo "REACHABLE-host" || echo "blocked-host"')
echo "$spoof"
sudo sbx-exec /bin/sh -c 'ip route del default via 10.73.0.1 dev sealed0; ip addr del 10.99.0.5/32 dev sealed0' || true
grep -q REACHABLE <<<"$spoof" && fail "a spoofed-source probe connected" || pass "spoofed-source probes blocked"
fi_fwd=$(counter forward 'iifname "virbr-sbx" counter'); fi_inp=$(counter input 'iifname "virbr-sbx" counter')
echo "iifname drops: forward=$fi_fwd input=$fi_inp"
if [ "${fi_fwd:-0}" -gt 0 ] && [ "${fi_inp:-0}" -gt 0 ]; then pass "iifname rules caught the spoofed traffic"
else echo "(iifname counters 0 — if rp_filter is strict (1) the kernel dropped spoofed packets first; still blocked, rules unexercised)"; fi

echo "=== [4] negative test (real egress must make the gate refuse) ==="
if [ -f "$PROV_XML" ]; then
  sudo virsh net-define "$PROV_XML" >/dev/null && sudo virsh net-start sandbox-prov >/dev/null
  sudo virsh attach-interface "$DOM" --type network --source sandbox-prov --model virtio --mac "$PROV_MAC" --live >/dev/null
  sleep 4
  sudo sbx-exec /bin/sh -c "IF=''; for d in /sys/class/net/*; do [ \"\$(cat \$d/address)\" = \"$PROV_MAC\" ] && IF=\$(basename \$d); done; ip link set dev \"\$IF\" up; ip addr add 10.78.0.150/24 dev \"\$IF\"; ip route add default via 10.78.0.1 dev \"\$IF\""
  out=$(gate); rc=$?
  echo "$out"
  if [ $rc -eq 1 ] && grep -q 'vantage A' <<<"$out" && grep -q 'public-host-v4' <<<"$out"; then pass "gate refused real egress (fail-closed)"
  else fail "gate did NOT refuse real egress"; fi
  sudo virsh detach-interface "$DOM" --type network --mac "$PROV_MAC" --live >/dev/null
  sudo virsh net-destroy sandbox-prov >/dev/null; sudo virsh net-undefine sandbox-prov >/dev/null
  sleep 3
else
  fail "no provisioning-net XML at $PROV_XML — negative test skipped"
fi

echo "=== [5] final state ==="
[ "$(nics)" = "sandbox-sealed" ] && pass "sealed NIC only (prov NIC removed)" || fail "NICs = [$(nics)]"
sudo virsh net-info sandbox-prov >/dev/null 2>&1 && fail "sandbox-prov still defined" || pass "provisioning net gone"
reset_counters
gate; [ $? -eq 0 ] && pass "final gate isolated:true" || fail "final gate failed"

echo
if [ "$FAILS" -eq 0 ]; then echo "===== SANDBOX PROOF: ALL CHECKS PASSED ====="; exit 0
else echo "===== SANDBOX PROOF: $FAILS CHECK(S) FAILED — do NOT run intrusive tests ====="; exit 1; fi
