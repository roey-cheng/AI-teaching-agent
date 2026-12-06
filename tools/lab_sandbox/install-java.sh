#!/bin/bash
# Upgrade the existing ECS adapter without replacing its Python runner, tunnel or credentials.
set -euo pipefail
(( EUID == 0 )) || { echo 'Run this on the ECS as root.' >&2; exit 1; }
cd -- "$(dirname -- "$0")"
app=/opt/teaching-lab
unit=teaching-lab-runner.service
test -f "$app/server.py" && test -f "$app/lab.env" && systemctl is-active --quiet "$unit"
apt-get update
DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends openjdk-17-jdk-headless
stage=$(mktemp -d "$app/.java-install-XXXXXX")
trap 'rm -f -- "$stage"/{server.py,run-java.sh,previous-server,previous-override,java.conf}; rmdir -- "$stage"' EXIT
install -m 755 run-java.sh "$stage/run-java.sh"
install -m 644 server.py "$stage/server.py"
# Test the exact isolated unit before changing the live service.
PYTHONDONTWRITEBYTECODE=1 /usr/bin/python3 - "$stage" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
from server import execute
r = execute(sys.argv[1] + "/run-java.sh", 'public class Main {public static void main(String[] a){System.out.println(new java.util.Scanner(System.in).nextInt()*2);}}', "21", timeout=18, java=True)
if r["stdout"].strip() != "42" or r["exit_code"] != 0:
    raise SystemExit("Java smoke test failed: " + str(r))
PY
mkdir -p "/etc/systemd/system/$unit.d"
override="/etc/systemd/system/$unit.d/60-teaching-java.conf"
cp -p "$app/server.py" "$stage/previous-server"
if test -e "$override"; then cp -p "$override" "$stage/previous-override"; fi
printf '[Service]\nEnvironment=LAB_JAVA_RUNNER=/opt/teaching-lab/run-java.sh\n' > "$stage/java.conf"
install -m 755 "$stage/run-java.sh" "$app/run-java.sh"
install -m 644 "$stage/java.conf" "$override"
install -m 644 "$stage/server.py" "$app/server.py"
if systemctl daemon-reload && systemctl restart "$unit" && /usr/bin/python3 - <<'PY'
import http.client,time
for _ in range(25):
    try:
        c=http.client.HTTPConnection("127.0.0.1",18765,timeout=1)
        c.request("POST","/execute/java","{}")
        if c.getresponse().status==401: break
    except OSError: pass
    time.sleep(.2)
else: raise SystemExit(1)
PY
then
    echo 'Java sandbox ready (42). Python and tunnel configuration preserved.'
else
    install -m 644 "$stage/previous-server" "$app/server.py"
    if test -e "$stage/previous-override"; then install -m 644 "$stage/previous-override" "$override"; else rm -f -- "$override"; fi
    systemctl daemon-reload
    systemctl restart "$unit"
    exit 1
fi
