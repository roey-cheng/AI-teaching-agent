"""Run the current test suite against disposable MySQL, never the application DB."""

import os
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
MARKER = "ai-teaching-current-suite"


def docker(*args, env=None):
    result = subprocess.run(
        ["docker", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode:
        raise RuntimeError("Disposable Docker test command failed: " + args[0])
    return result.stdout.strip()


def main():
    container = None
    name = "ai-teaching-current-test-" + uuid4().hex
    environment = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(
            (
                "DB_",
                "MODEL_",
                "LANGSMITH_",
                "LANGCHAIN_",
                "HTTP_",
                "TURNSTILE_",
                "MEMORY_",
                "CHECKPOINT_TEST_",
            )
        )
    }
    try:
        docker("image", "inspect", "mysql:8.4.11")
        container = docker(
            "create",
            "--pull=never",
            "--name",
            name,
            "--label",
            "purpose=" + MARKER,
            "--tmpfs",
            "/var/lib/mysql:rw",
            "--publish",
            "127.0.0.1::3306",
            "--env",
            "MYSQL_ROOT_PASSWORD",
            "--env",
            "MYSQL_ROOT_HOST=%",
            "--env",
            "MYSQL_DATABASE=checkpoint_test",
            "mysql:8.4.11",
            "--character-set-server=utf8mb4",
            "--collation-server=utf8mb4_0900_ai_ci",
            env=environment | {"MYSQL_ROOT_PASSWORD": "checkpoint-test-only"},
        )
        docker("start", container)
        binding = docker("port", container, "3306/tcp")
        if not binding.startswith("127.0.0.1:") or "\n" in binding:
            raise RuntimeError("Test DB must be loopback-only")
        port = int(binding.rsplit(":", 1)[1])
        if port in {3306, 13306, 14306, 15306}:
            raise RuntimeError("Test port overlaps a protected database port")

        def query(statement):
            return docker(
                "exec",
                container,
                "sh",
                "-c",
                'export MYSQL_PWD="$MYSQL_ROOT_PASSWORD"; exec mysql --protocol=socket --user=root --batch --skip-column-names --execute "$1"',
                "sh",
                statement,
            )

        for _ in range(90):
            try:
                if query("SELECT 1;") == "1":
                    break
            except RuntimeError:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("Test DB readiness timed out")
        # Fixed fixture credentials are intentionally scoped to this disposable server.
        query(
            "CREATE DATABASE memory_test; CREATE USER 'memory_fixture'@'%' IDENTIFIED BY 'test-only-memory'; GRANT ALL PRIVILEGES ON *.* TO 'memory_fixture'@'%';"
        )
        environment.update(
            {
                "CHECKPOINT_TEST_MYSQL_PORT": str(port),
                "MEMORY_TEST_MYSQL_URL": f"mysql+pymysql://memory_fixture:test-only-memory@127.0.0.1:{port}/memory_test",
                "LANGSMITH_TRACING": "false",
            }
        )
        print(
            "Running current unit + checkpoint + memory integration tests on isolated MySQL.",
            flush=True,
        )
        result = subprocess.run(
            [
                str(ROOT / "backend/.venv/bin/python"),
                "-m",
                "unittest",
                "discover",
                "-s",
                "tests",
            ],
            cwd=ROOT / "backend",
            env=environment,
            check=False,
        )
        return result.returncode
    finally:
        if container:
            actual_name = docker("inspect", "--format", "{{.Name}}", container)
            purpose = docker(
                "inspect", "--format", '{{index .Config.Labels "purpose"}}', container
            )
            if actual_name != "/" + name or purpose != MARKER:
                raise RuntimeError("Test container identity changed; refusing cleanup")
            docker("rm", "--force", container)
            print(
                "Removed only this run’s disposable test container; application volumes untouched."
            )


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
