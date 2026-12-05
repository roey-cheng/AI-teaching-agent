#!/bin/bash
# Invoked only by the authenticated loopback service. Source is a service-created file.
set -eu
[[ ${LAB_SYSTEMD_UNIT:-} =~ ^teaching-lab-job-[a-f0-9]{32}\.service$ && $# == 1 && -f $1 ]] || exit 64
jdk=/usr/lib/jvm/java-17-openjdk-$(dpkg --print-architecture)/bin
[[ -x "$jdk/javac" && -x "$jdk/java" ]] || exit 69
exec /usr/bin/systemd-run --quiet --unit="$LAB_SYSTEMD_UNIT" --pipe --wait \
    -p CollectMode=inactive -p TimeoutStopSec=1s -p RuntimeMaxSec=12s \
    -p DynamicUser=yes -p PrivateDevices=yes -p PrivateNetwork=yes -p NoNewPrivileges=yes \
    -p ProtectHome=yes -p ProtectSystem=strict -p ProtectProc=invisible -p RestrictSUIDSGID=yes \
    -p CapabilityBoundingSet= -p ProtectControlGroups=yes -p ProtectKernelTunables=yes \
    -p TasksMax=40 -p MemoryMax=384M -p MemorySwapMax=0 -p LimitFSIZE=16777216 \
    -p 'InaccessiblePaths=-/opt/teaching-lab' \
    -p 'TemporaryFileSystem=/tmp:rw,size=32M,mode=1777 /var/tmp:rw,size=8M,mode=1777' \
    -p "BindReadOnlyPaths=$1:/tmp/Main.java" -p WorkingDirectory=/tmp \
    /usr/bin/env -i HOME=/tmp LANG=C.UTF-8 PATH=/usr/bin:/bin /bin/sh -c '
        "$1/javac" -J-Xmx128m -J-XX:ActiveProcessorCount=1 -J-XX:+UseSerialGC -proc:none -encoding UTF-8 Main.java || exit 65
        "$1/java" -Xmx96m -XX:ActiveProcessorCount=1 -XX:+UseSerialGC -cp /tmp Main || exit 1
    ' teaching-java "$jdk"
