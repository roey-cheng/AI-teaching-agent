"""Remote half of the Mac-only development workflow (invoked over SSH)."""

import hashlib
import json
import os
import subprocess
import sys
import tarfile
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

ROOT = Path("/home/ruyi/projects/AI-teaching-agent-runtime")
STATE = Path("/home/ruyi/.local/share/ai-teaching-runtime")
BASELINE = STATE / "sync-baseline.json"
UNITS = ["ai-teaching-backend.service", "ai-teaching-frontend.service"]
os.umask(0o077)
os.environ["PATH"] = "/home/ruyi/.local/bin:" + os.environ.get("PATH", "/usr/bin:/bin")


def allowed(name):
    path = PurePosixPath(name)
    excluded = {
        ".git",
        ".zed",
        ".vscode",
        "data",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".runtime",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        "dist",
        "build",
        "mysql_data",
        ".DS_Store",
        "FROM",
        "LIMIT",
        "ORDER",
    }
    return (
        bool(name)
        and not path.is_absolute()
        and ".." not in path.parts
        and not any(part in excluded or part.startswith(".env") for part in path.parts)
        and not name.endswith(
            (
                ".pyc",
                ".pyo",
                ".tsbuildinfo",
                ".sql",
                ".sql.gz",
                ".sqlite",
                ".sqlite3",
                ".db",
            )
        )
    )


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_baseline():
    return json.loads(BASELINE.read_text()) if BASELINE.exists() else {}


def validate_manifest(manifest):
    if not all(
        allowed(name) and isinstance(value, str) and len(value) == 64
        for name, value in manifest.items()
    ):
        raise RuntimeError("Unsafe sync manifest")
    for name in manifest:
        path = ROOT / name
        if path.is_symlink() or ROOT.resolve() not in path.resolve().parents:
            raise RuntimeError("Symlink or escaping destination: " + name)


def guard_remote_changes(baseline):
    changed = [
        name
        for name, expected in baseline.items()
        if not (ROOT / name).is_file() or digest(ROOT / name) != expected
    ]
    if changed:
        raise RuntimeError(
            "Remote edits preserved; sync refused: " + ", ".join(changed)
        )


def prepare_sync():
    if not BASELINE.exists() and ROOT.exists() and any(ROOT.iterdir()):
        raise RuntimeError("Unmanaged destination is not empty; refusing to overwrite")
    ROOT.mkdir(parents=True, exist_ok=True)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    baseline = load_baseline()
    validate_manifest(baseline)
    guard_remote_changes(baseline)
    if baseline:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        backup = STATE / "code-backups" / stamp
        backup.mkdir(parents=True, mode=0o700)
        with tarfile.open(backup / "source.tar.gz", "w:gz") as archive:
            for name in baseline:
                archive.add(ROOT / name, arcname=name, recursive=False)
        (backup / "sync-baseline.json").write_text(json.dumps(baseline))
    print(json.dumps({"ready": True, "managed_files": len(baseline)}))


def finish_sync(manifest):
    validate_manifest(manifest)
    old = load_baseline()
    # A new local file must not overwrite an independently created remote file.
    # The local side calls check-new before rsync to enforce this.
    mismatches = [
        name
        for name, expected in manifest.items()
        if not (ROOT / name).is_file() or digest(ROOT / name) != expected
    ]
    if mismatches:
        raise RuntimeError(
            "Source changed during transfer; sync not committed: "
            + ", ".join(mismatches)
        )
    removed = sorted(old.keys() - manifest.keys())
    if removed:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        stash = STATE / "removed-source" / stamp
        for name in removed:
            source = ROOT / name
            if not source.is_file() or digest(source) != old[name]:
                raise RuntimeError("Remote deletion conflict: " + name)
            target = stash / name
            target.parent.mkdir(parents=True, exist_ok=True)
            source.rename(target)
    temp = BASELINE.with_suffix(".pending")
    temp.write_text(json.dumps(manifest, sort_keys=True))
    temp.replace(BASELINE)
    print(
        json.dumps(
            {"synced_files": len(manifest), "removed_files_archived": len(removed)}
        )
    )


def check_new(manifest):
    validate_manifest(manifest)
    baseline = load_baseline()
    guard_remote_changes(baseline)
    conflicts = [
        name for name in manifest.keys() - baseline.keys() if (ROOT / name).exists()
    ]
    if conflicts:
        raise RuntimeError("Unmanaged remote files preserved: " + ", ".join(conflicts))
    (STATE / "incoming-manifest.json").write_text(json.dumps(manifest))


def run(args, cwd=None):
    subprocess.run(args, cwd=cwd, check=True)


def main():
    action = sys.argv[1]
    if action == "prepare-sync":
        prepare_sync()
    elif action == "check-new":
        check_new(json.loads(sys.argv[2]))
    elif action == "finish-sync":
        finish_sync(json.loads((STATE / "incoming-manifest.json").read_text()))
    elif action == "install":
        run(["uv", "sync", "--locked"], ROOT / "backend")
        run(["npm", "ci", "--no-audit", "--no-fund"], ROOT / "frontend")
    elif action == "test":
        run(
            [
                "python3",
                "-m",
                "unittest",
                "discover",
                "-s",
                "tools/wsl_dev",
                "-p",
                "test_*.py",
            ],
            ROOT,
        )
        run(
            [
                "uv",
                "run",
                "--no-sync",
                "python",
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
            ],
            ROOT / "backend",
        )
        run(["npm", "run", "build"], ROOT / "frontend")
    elif action == "test-mysql":
        run(
            ["uv", "run", "--no-sync", "python", "../tools/wsl_dev/test_mysql.py"],
            ROOT / "backend",
        )
    elif action in {"start", "stop", "restart"}:
        run(["systemctl", "--user", action, *UNITS])
    elif action == "status":
        run(["systemctl", "--user", "--no-pager", "--full", "status", *UNITS])
    elif action == "logs":
        units = UNITS if len(sys.argv) < 3 else [f"ai-teaching-{sys.argv[2]}.service"]
        if not all(unit in UNITS for unit in units):
            raise RuntimeError("Choose backend or frontend")
        run(
            [
                "journalctl",
                "--user",
                "--no-pager",
                "-n",
                "100",
                "-f",
                *[a for u in units for a in ("-u", u)],
            ]
        )
    else:
        raise RuntimeError("Unknown remote action")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, subprocess.CalledProcessError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
