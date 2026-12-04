import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import remote


class SyncSafetyTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="ai-teaching-sync-test-")
        self.addCleanup(self.temporary.cleanup)
        folder = Path(self.temporary.name)
        self.root = folder / "code"
        self.state = folder / "state"
        for name, value in [
            ("ROOT", self.root),
            ("STATE", self.state),
            ("BASELINE", self.state / "baseline.json"),
        ]:
            patcher = patch.object(remote, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def initialize(self):
        remote.prepare_sync()
        path = self.root / "app.py"
        path.write_text("before")
        manifest = {"app.py": hashlib.sha256(b"before").hexdigest()}
        remote.finish_sync(manifest)
        return path, manifest

    def test_sensitive_files_and_escaping_paths_are_excluded(self):
        for name in [
            ".env",
            "backend/.env",
            "frontend/.env.local",
            "backend/.venv/a.py",
            "node_modules/index.js",
            "data/mysql/a",
            "mysql_data/a",
            "snapshot.sql.gz",
            ".git/config",
            ".zed/settings.json",
            "../other.py",
            "/tmp/a.py",
            "FROM",
        ]:
            self.assertFalse(remote.allowed(name), name)
        self.assertTrue(remote.allowed("backend/app/main.py"))

    def test_unmanaged_destination_is_never_overwritten(self):
        self.root.mkdir()
        (self.root / "local.txt").write_text("keep")
        with self.assertRaisesRegex(RuntimeError, "Unmanaged destination"):
            remote.prepare_sync()

    def test_remote_edit_refuses_sync_without_losing_file(self):
        path, _ = self.initialize()
        path.write_text("remote edit")
        with self.assertRaisesRegex(RuntimeError, "Remote edits preserved"):
            remote.prepare_sync()
        self.assertEqual(path.read_text(), "remote edit")

    def test_untracked_remote_file_cannot_be_overwritten(self):
        self.initialize()
        (self.root / "new.py").write_text("remote new")
        with self.assertRaisesRegex(RuntimeError, "Unmanaged remote files"):
            remote.check_new({"new.py": hashlib.sha256(b"local").hexdigest()})

    def test_deletions_are_archived_and_private_configuration_stays(self):
        path, _ = self.initialize()
        (self.root / ".env").write_text("private placeholder")
        remote.prepare_sync()
        remote.finish_sync({})
        self.assertFalse(path.exists())
        saved = list((self.state / "removed-source").glob("*/app.py"))
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].read_text(), "before")
        self.assertTrue((self.root / ".env").exists())

    def test_transfer_mismatch_does_not_commit_manifest(self):
        _, manifest = self.initialize()
        with self.assertRaisesRegex(RuntimeError, "Source changed during transfer"):
            remote.finish_sync({"app.py": "0" * 64})
        self.assertEqual(json.loads(remote.BASELINE.read_text()), manifest)

    def test_symlink_destination_is_rejected(self):
        self.initialize()
        (self.root / "escape").symlink_to(self.state, target_is_directory=True)
        with self.assertRaisesRegex(RuntimeError, "Symlink or escaping"):
            remote.check_new({"escape/file.py": "0" * 64})
