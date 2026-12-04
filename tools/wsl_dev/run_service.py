"""Run WSL services with private WSL-only configuration, never a synced .env."""

import json
import os
import sys
from pathlib import Path

ROOT = Path("/home/ruyi/projects/AI-teaching-agent-runtime")
STATE = Path("/home/ruyi/.local/share/ai-teaching-runtime")


def main():
    action = sys.argv[1]
    os.environ["PATH"] = "/home/ruyi/.local/bin:/usr/local/bin:/usr/bin:/bin"
    os.environ["PYTHONUNBUFFERED"] = "1"
    if action == "frontend":
        os.chdir(ROOT / "frontend")
        os.execv(
            "/home/ruyi/.local/bin/node",
            [
                "node",
                "node_modules/vite/bin/vite.js",
                "--host",
                "127.0.0.1",
                "--port",
                "5173",
                "--strictPort",
            ],
        )
    if action not in {"backend", "migrate"}:
        raise RuntimeError("Choose backend, frontend, or migrate")
    configuration = STATE / "backend-environment.json"
    if configuration.stat().st_mode & 0o077:
        raise RuntimeError("Private configuration must have mode 0600")
    environment = json.loads(configuration.read_text())
    if (
        environment.get("DB_HOST") != "127.0.0.1"
        or environment.get("DB_PORT") not in {"14306", "15306"}
        or environment.get("DB_NAME") != "ai_teaching_assistant"
    ):
        raise RuntimeError("Unexpected runtime database; refusing original databases")
    os.environ.update(environment)
    # The online reader reuses the importer's lightweight, hash-verified resolver.
    os.environ["PYTHONPATH"] = str(ROOT / "tools/course_import/src")
    default_index = ROOT / "data/course_imports/rag-index-openai-large-20261124"
    rag_index = Path(os.environ.get("RAG_INDEX_PATH") or default_index)
    if action == "backend" and rag_index.is_dir():
        key_file = STATE / "openrouter.env"
        if key_file.stat().st_mode & 0o077:
            raise RuntimeError("Private embedding configuration must have mode 0600")
        for line in key_file.read_text().splitlines():
            name, separator, value = line.strip().partition("=")
            if separator and name == "OPENROUTER_API_KEY":
                os.environ[name] = value.strip().strip('"').strip("'")
        os.environ["RAG_INDEX_PATH"] = str(rag_index)
    os.chdir(ROOT / "backend")
    executable = str(ROOT / "backend/.venv/bin/python")
    arguments = (
        [executable, "-m", "app.db.migrate"]
        if action == "migrate"
        else [
            executable,
            "-m",
            "uvicorn",
            "app.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            "8000",
            "--timeout-graceful-shutdown",
            "300",
        ]
    )
    os.execv(executable, arguments)


if __name__ == "__main__":
    try:
        main()
    except Exception as error:  # noqa: BLE001 -- never print private configuration values.
        print(
            "WSL service configuration failed: " + type(error).__name__, file=sys.stderr
        )
        sys.exit(1)
