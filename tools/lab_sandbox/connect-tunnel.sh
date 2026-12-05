#!/usr/bin/env bash
# ASUS WSL: pass a host and the ED25519 fingerprint from the trusted ECS console.
set -euo pipefail
base="${HOME}/.local/share/ai-teaching-runtime/course-sandbox"
unit=ai-teaching-lab-tunnel.service
if [[ ${1:-} == --run && $# == 1 ]]; then
    read -r address < "$base/host"
    exec /usr/bin/ssh -F /dev/null -NT \
        -o BatchMode=yes -o IdentitiesOnly=yes -o IdentityAgent=none \
        -o StrictHostKeyChecking=yes -o HostKeyAlias=teaching-lab-aliyun \
        -o HostKeyAlgorithms=ssh-ed25519 -o GlobalKnownHostsFile=/dev/null \
        -o UserKnownHostsFile="$base/known_hosts" -o UpdateHostKeys=no \
        -o ConnectTimeout=8 -o ExitOnForwardFailure=yes \
        -o ServerAliveInterval=30 -o ServerAliveCountMax=2 -i "$base/asus" \
        -L 127.0.0.1:18766:127.0.0.1:18765 "teaching-lab-tunnel@$address"
fi
if [[ $# != 2 || ! $1 =~ ^[a-zA-Z0-9][a-zA-Z0-9.-]*$ || ! $2 =~ ^SHA256:[a-zA-Z0-9+/]{43}$ ]]; then
    echo "Usage: $0 <ECS-IP-or-host> <SHA256:ED25519-fingerprint-from-Workbench>" >&2
    exit 2
fi
umask 077
keyfile=$(mktemp "$base/candidate.XXXXXX")
trap 'rm -f -- "$keyfile" "$keyfile.alias" "$keyfile.host"' EXIT
ssh-keyscan -T 6 -t ed25519 "$1" > "$keyfile" 2>/dev/null
found=$(ssh-keygen -lf "$keyfile" | awk 'NR==1{print $2}')
if [[ $found != "$2" || $(wc -l < "$keyfile") != 1 ]]; then
    echo "Host key mismatch; verify the instance and fingerprint in Workbench." >&2
    exit 1
fi
awk '{print "teaching-lab-aliyun", $2, $3}' "$keyfile" > "$keyfile.alias"
printf '%s\n' "$1" > "$keyfile.host"
mv -- "$keyfile.alias" "$base/known_hosts"
mv -- "$keyfile.host" "$base/host"
systemctl --user enable "$unit" >/dev/null
systemctl --user restart "$unit"
echo "Tunnel requested; check: systemctl --user status $unit"
