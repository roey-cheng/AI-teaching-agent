#!/usr/bin/env bash
# On the ECS only: sudo bash ./install-workbench.sh /absolute/path/to/run-python.sh
set -euo pipefail
umask 077
die() { echo "Error: $*" >&2; exit 1; }

if (( $# == 0 )); then
    echo "No changes made. Check your runner, then pass its full path."
    echo "It must run an isolated job, accept one .py file path, and read input from stdin."
    find /root /home /opt /usr/local /srv -name run-python.sh -type f -print 2>/dev/null || :
    exit 0
fi
(( EUID == 0 && $# == 1 )) || die "Use sudo bash $0 /absolute/path/to/run-python.sh"
[[ $1 == /* ]] || die "An absolute runner path is required"
runner=$(realpath -e -- "$1")
[[ $runner =~ ^/[a-zA-Z0-9_./-]+/run-python\.sh$ && -f $runner && -x $runner ]] ||
    die "Expected an existing executable run-python.sh at a plain absolute path"
[[ $(stat -c %u -- "$runner") == 0 ]] || die "This system runner must be owned by root"
# A service must not execute a runner another local account can replace.
component=$runner
while :; do
    owner=$(stat -c %u -- "$component")
    perm=$(stat -c %a -- "$component")
    (( owner == 0 && (8#$perm & 022) == 0 )) ||
        die "Unsafe owner or write permissions on $component"
    [[ $component == / ]] && break
    component=$(dirname -- "$component")
done

bundle=$(cd -- "$(dirname -- "$0")" && pwd -P)
for file in server.py asus.pub lab.env; do
    [[ -f "$bundle/$file" && ! -L "$bundle/$file" ]] || die "Missing bundle file: $file"
done
# Do not source an uploaded shell file.
mapfile -t env_lines < "$bundle/lab.env"
(( ${#env_lines[@]} == 1 )) || die "Expected one line in lab.env"
env_line=${env_lines[0]}
[[ $env_line =~ ^LAB_SANDBOX_TOKEN=[A-Za-z0-9_-]{32,}$ ||
   $env_line =~ ^LAB_SANDBOX_TOKEN_SHA256=[0-9a-f]{64}$ ]] || die "Invalid lab.env"
pub=$(<"$bundle/asus.pub")
[[ $pub != *$'\n'* && $pub != *$'\r'* ]] || die "Expected one public key"
read -r keytype keydata _ <<< "$pub"
[[ $keytype == ssh-ed25519 && $keydata =~ ^[A-Za-z0-9+/=]+$ ]] || die "Expected Ed25519 public key"
ssh-keygen -lf "$bundle/asus.pub" >/dev/null || die "Invalid public key"
for binary in /usr/sbin/sshd /usr/bin/python3 /usr/sbin/nologin /usr/bin/systemd-run /usr/bin/systemctl; do
    [[ -x $binary ]] || die "$binary is required"
done

tunnel_user=teaching-lab-tunnel
tunnel_home=/var/lib/teaching-lab-tunnel
app=/opt/teaching-lab
unit=/etc/systemd/system/teaching-lab-runner.service
dropin=/etc/ssh/sshd_config.d/60-teaching-lab-tunnel.conf
stage=$(mktemp -d -- "$(dirname -- "$runner")/.teaching-lab-install.XXXXXX")
trap 'rm -f -- "$stage"/{ssh.conf,unit,key,env,original,runner}; rmdir -- "$stage"' EXIT
backup=$runner.before-teaching-lab
reference=$runner
if [[ -e $backup || -L $backup ]]; then
    [[ -f $backup && ! -L $backup && $(stat -c %u -- "$backup") == 0 ]] ||
        die "Unsafe backup at $backup"
    perm=$(stat -c %a -- "$backup")
    (( (8#$perm & 022) == 0 )) || die "Backup is writable by another user"
    reference=$backup
fi
cp --preserve=all -- "$reference" "$stage/original"
cp --preserve=all -- "$reference" "$stage/runner"
/usr/bin/python3 - "$stage/original" "$stage/runner" <<'PY'
import re
import subprocess
import sys
from pathlib import Path

source, output = map(Path, sys.argv[1:])
data = source.read_bytes()
if b'\r' in data or b'\x00' in data:
    sys.exit("Unsupported runner encoding")
lines = data.decode().splitlines(keepends=True)
shell = re.fullmatch(r'#!\s*(?:/(?:usr/)?bin/|/usr/bin/env\s+)(bash|sh|dash)\s*', lines[0]) if lines else None
if not shell:
    sys.exit("Expected an sh, dash, or bash runner")
trimmed = [line.rstrip('\n').lstrip() for line in lines]
if not any(re.search(r'\$(?:1(?!\d)|\{1(?:\}|[:+?=-]))', line) for line in trimmed if not line.startswith('#')):
    sys.exit('Expected the runner to reference its first argument')
for required in ('cp "$SCRIPT_FILE" "$SANDBOX_TMP/script.py"', 'trap cleanup EXIT'):
    if trimmed.count(required) != 1:
        sys.exit("Runner does not match the expected file copy and cleanup")

# Recognize the complete, reviewed command before changing two of its lines.
arguments = (
    'systemd-run', '--pipe', '--wait', '--collect',
    '--uid="$SANDBOX_USER"', '--gid="$SANDBOX_USER"',
    '--property=MemoryMax=128M', '--property=RuntimeMaxSec=3',
    '--property=PrivateTmp=yes', '--property=InaccessiblePaths=/home',
    '--property=PrivateNetwork=yes', '--property=ProtectSystem=strict',
    '--property=BindPaths="$SANDBOX_TMP:/sandbox-tmp"',
    '--setenv=TMPDIR=/sandbox-tmp', '--setenv=HOME=/sandbox-tmp',
    '/usr/bin/python3 /sandbox-tmp/script.py',
)
command = [arg + ' \\' for arg in arguments[:-1]] + [arguments[-1]]
calls = [line for line in trimmed if re.match(r'(?:exec\s+)?(?:/usr/bin/)?systemd-run(?:\s|$)', line)]
if calls != [command[0]] or any('teaching_lab_systemd_run' in line for line in lines):
    sys.exit("Expected a single unmodified systemd-run invocation")
start = trimmed.index(command[0])
if trimmed[start:start + len(command)] != command:
    sys.exit("Unrecognized systemd-run arguments; inspect the runner before installing")
helper = '''teaching_lab_systemd_run() (
    if [ "${LAB_SYSTEMD_UNIT+x}" != x ]; then
        exec systemd-run --collect "$@"
    fi
    job_id=${LAB_SYSTEMD_UNIT#teaching-lab-job-}
    job_id=${job_id%.service}
    case "$job_id" in *[!0123456789abcdef]*) exit 64 ;; esac
    [ "${#job_id}" -eq 32 ] && [ "$LAB_SYSTEMD_UNIT" = "teaching-lab-job-$job_id.service" ] || exit 64
    exec systemd-run --quiet --unit="$LAB_SYSTEMD_UNIT" --property=CollectMode=inactive --property=TimeoutStopSec=1s "$@"
)
'''
lines[start] = helper + lines[start].replace('systemd-run', 'teaching_lab_systemd_run')
del lines[start + arguments.index('--collect')]
output.write_bytes(''.join(lines).encode())
subprocess.run(['/bin/bash', '-n', str(output)], check=True)
if shell[1] != 'bash':
    subprocess.run(['/bin/' + shell[1], '-n', str(output)], check=True)
PY
if ! cmp -s "$runner" "$stage/original" && ! cmp -s "$runner" "$stage/runner"; then
    die "Runner has changed since the backup; inspect $runner and $backup"
fi
cat > "$stage/ssh.conf" <<'EOF'
Match User teaching-lab-tunnel
    AllowTcpForwarding local
    AllowStreamLocalForwarding no
    PermitOpen 127.0.0.1:18765
    MaxSessions 0
    PasswordAuthentication no
    KbdInteractiveAuthentication no
Match all
EOF
printf 'restrict,port-forwarding,permitopen="127.0.0.1:18765" %s %s\n' "$keytype" "$keydata" > "$stage/key"
printf '%s\nLAB_PYTHON_RUNNER=%s\n' "$env_line" "$runner" > "$stage/env"
cat > "$stage/unit" <<EOF
# Managed by teaching-lab install-workbench.sh
[Unit]
Description=Teaching lab loopback execution service
After=network.target
[Service]
User=root
WorkingDirectory=$(dirname -- "$runner")
EnvironmentFile=$app/lab.env
ExecStart=/usr/bin/python3 $app/server.py
UMask=0077
Restart=on-failure
RestartSec=2
[Install]
WantedBy=multi-user.target
EOF

if id "$tunnel_user" >/dev/null 2>&1; then
    account=$(getent passwd "$tunnel_user" | cut -d: -f6-7)
    [[ $account == "$tunnel_home:/usr/sbin/nologin" ]] || die "Tunnel account name already in use"
else
    [[ ! -e $tunnel_home ]] || die "Tunnel home already exists"
    useradd --system --user-group --home-dir "$tunnel_home" --no-create-home --shell /usr/sbin/nologin "$tunnel_user"
fi
[[ ! -e $tunnel_home/.ssh/authorized_keys ]] || cmp -s "$stage/key" "$tunnel_home/.ssh/authorized_keys" ||
    die "Existing tunnel key differs; ask the administrator to rotate it"
[[ ! -e $unit ]] || grep -qxF '# Managed by teaching-lab install-workbench.sh' "$unit" ||
    die "Service name belongs to an existing configuration"
[[ ! -e $app || -e $unit ]] || die "Application directory already in use"
[[ -d /etc/ssh/sshd_config.d ]] || die "Expected the Ubuntu OpenSSH drop-in directory"
new_conf=false
if [[ -e $dropin ]]; then
    cmp -s "$stage/ssh.conf" "$dropin" || die "SSH drop-in name already in use"
else
    install -m 0644 "$stage/ssh.conf" "$dropin"
    new_conf=true
fi
# Verify that this server actually includes the drop-in, before installing a key.
if ! /usr/sbin/sshd -t ||
   ! effective=$(/usr/sbin/sshd -T -C "user=$tunnel_user,host=localhost,addr=127.0.0.1") ||
   ! grep -qx 'allowtcpforwarding local' <<< "$effective" ||
   ! grep -qx 'allowstreamlocalforwarding no' <<< "$effective" ||
   ! grep -qx 'permitopen 127.0.0.1:18765' <<< "$effective" ||
   ! grep -qx 'maxsessions 0' <<< "$effective"; then
    if "$new_conf"; then rm -f -- "$dropin"; fi
    die "SSH restrictions did not validate; no key installed"
fi
systemctl reload ssh
if ! cmp -s "$runner" "$stage/runner"; then
    cmp -s "$runner" "$stage/original" || die "Runner changed during installation"
    [[ -e $backup ]] || ln -- "$stage/original" "$backup"
    mv -T -- "$stage/runner" "$runner"
    echo "Updated $runner; original saved at $backup"
fi
install -d -m 0755 -o root -g root "$tunnel_home" "$tunnel_home/.ssh" "$app"
install -m 0644 -o root -g root "$stage/key" "$tunnel_home/.ssh/authorized_keys"
install -m 0644 -o root -g root "$bundle/server.py" "$app/server.py"
install -m 0600 -o root -g root "$stage/env" "$app/lab.env"
install -m 0644 -o root -g root "$stage/unit" "$unit"
systemctl daemon-reload
systemctl enable teaching-lab-runner.service >/dev/null
systemctl restart teaching-lab-runner.service
echo "Installed. Tunnel account: $tunnel_user; destination: 127.0.0.1:18765"
echo "Compare the following host fingerprint in the trusted Workbench session:"
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
echo "Cloud service status: systemctl status teaching-lab-runner.service"
