"""Use from the one editable Mac checkout. No .env or dependency synchronization."""

import argparse
import fcntl
import hashlib
import json
import shlex
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

from remote import allowed

ROOT = Path("/Users/roey/projects/AI-teaching-agent")
REMOTE = "ruyi@192.168.0.2"
DESTINATION = "/home/ruyi/projects/AI-teaching-agent-runtime"
SSH = [
    "ssh",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=8",
    "-o",
    "StrictHostKeyChecking=yes",
]
CONTROL = Path("/Users/roey/.ssh/ai-teaching-wsl-tunnel.sock")
PORTS = [(15173, 5173), (18000, 8000)]


def remote(action, *args):
    command = shlex.join(["python3", "-", action, *args])
    subprocess.run(
        [*SSH, REMOTE, command],
        input=(ROOT / "tools/wsl_dev/remote.py").read_bytes(),
        check=True,
    )


def synchronize_locked():
    if Path(__file__).resolve().parents[2] != ROOT:
        raise RuntimeError("Run only from the authoritative Mac checkout")
    branch = (
        subprocess.check_output(["git", "-C", str(ROOT), "branch", "--show-current"])
        .decode()
        .strip()
    )
    if branch != "dev":
        raise RuntimeError("Expected the dev branch; nothing synchronized")
    paths = (
        subprocess.check_output(
            [
                "git",
                "-C",
                str(ROOT),
                "ls-files",
                "-z",
                "--cached",
                "--others",
                "--exclude-standard",
            ]
        )
        .decode()
        .split("\0")
    )
    manifest = {}
    for name in sorted(set(paths)):
        if not allowed(name):
            continue
        path = ROOT / name
        if path.is_symlink() or ROOT not in path.resolve().parents:
            raise RuntimeError("Symlinks are not synchronized: " + name)
        if path.is_file():
            manifest[name] = hashlib.sha256(path.read_bytes()).hexdigest()
    remote("prepare-sync")
    remote("check-new", json.dumps(manifest, separators=(",", ":")))
    with tempfile.TemporaryDirectory(prefix="ai-teaching-sync-") as temporary:
        listing = Path(temporary) / "files"
        listing.write_bytes(b"\0".join(name.encode() for name in manifest) + b"\0")
        subprocess.run(
            [
                "rsync",
                "-ltpz",
                "--from0",
                "--files-from=" + str(listing),
                "-e",
                shlex.join(SSH),
                str(ROOT) + "/",
                REMOTE + ":" + DESTINATION + "/",
            ],
            check=True,
        )
    remote("finish-sync")


def sync():
    state = Path("/Users/roey/.local/state/ai-teaching-agent-wsl")
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (state / "sync.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError(
                "Another Mac sync is running; try again when it finishes"
            ) from None
        synchronize_locked()


def tunnel(close=False):
    control = [*SSH, "-S", str(CONTROL)]
    running = (
        subprocess.run(
            [*control, "-O", "check", REMOTE], capture_output=True, check=False
        ).returncode
        == 0
    )
    if close:
        if running:
            subprocess.run([*control, "-O", "exit", REMOTE], check=True)
        return
    if running:
        print("SSH tunnel is already running: http://127.0.0.1:15173")
        return
    sockets = []
    try:
        for local, _ in PORTS:
            connection = socket.socket()
            connection.bind(("127.0.0.1", local))
            sockets.append(connection)
    except OSError:
        raise RuntimeError(
            "A Mac acceptance port is occupied; no existing service was stopped"
        ) from None
    finally:
        for connection in sockets:
            connection.close()
    CONTROL.parent.mkdir(parents=True, exist_ok=True)
    forwards = [
        arg
        for local, target in PORTS
        for arg in ("-L", f"127.0.0.1:{local}:127.0.0.1:{target}")
    ]
    subprocess.run(
        [
            *control,
            "-M",
            "-f",
            "-N",
            "-o",
            "ExitOnForwardFailure=yes",
            "-o",
            "ServerAliveInterval=15",
            "-o",
            "ServerAliveCountMax=3",
            *forwards,
            REMOTE,
        ],
        check=True,
    )
    print("Mac webpage: http://127.0.0.1:15173 (SSH only; MySQL is not forwarded)")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=[
            "sync",
            "install",
            "test",
            "test-mysql",
            "start",
            "stop",
            "restart",
            "status",
            "logs",
            "tunnel",
            "untunnel",
        ],
    )
    parser.add_argument("service", nargs="?", choices=["backend", "frontend"])
    args = parser.parse_args()
    if args.service and args.action != "logs":
        parser.error("Service selection is supported only for logs")
    if args.action == "sync":
        sync()
    elif args.action in ("tunnel", "untunnel"):
        tunnel(close=args.action == "untunnel")
    else:
        remote(args.action, *([args.service] if args.service else []))


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.CalledProcessError) as error:
        # Never echo command arguments (which can include manifests).
        print(
            str(error)
            if isinstance(error, RuntimeError)
            else "Command failed; no commit or push performed.",
            file=sys.stderr,
        )
        sys.exit(1)
