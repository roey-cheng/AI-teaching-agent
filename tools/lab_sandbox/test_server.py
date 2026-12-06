import hashlib
import http.client
import json
import os
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import server as adapter
from server import OUTPUT_LIMIT, execute, make_server


@unittest.skipUnless(os.name == "posix", "Linux sandbox adapter")
class AdapterTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.runner = Path(folder.name) / "fixture.sh"
        manager = patch("server.systemctl", return_value="exit-code")
        self.manager = manager.start()
        self.addCleanup(manager.stop)

    def script(self, text):
        self.runner.write_text("#!/bin/sh\n" + text, encoding="utf-8")
        self.runner.chmod(0o700)

    def test_sends_source_and_input_separately_and_does_not_forward_token(self):
        self.script(
            'test -z "${LAB_SANDBOX_TOKEN+x}${LAB_SANDBOX_TOKEN_SHA256+x}" || exit 99\n'
            'cat "$1"\ncat\nprintf "%s" "$1" >&2\nexit 7'
        )
        with patch.dict(os.environ, LAB_SANDBOX_TOKEN="fixture", LAB_SANDBOX_TOKEN_SHA256="value"):
            result = execute(self.runner, "a='文字'\n", "42\n")
        self.assertEqual(result["stdout"], "a='文字'\n42\n")
        self.assertEqual(result["exit_code"], 7)
        self.assertFalse(result["timed_out"])
        self.assertFalse(Path(result["stderr"]).exists())

    def test_failed_unit_result_distinguishes_timeouts_from_exit_124(self):
        self.script('printf "%s" "$LAB_SYSTEMD_UNIT"\nexit 124')
        units = []
        for reason in ("exit-code", "timeout"):
            with self.subTest(reason=reason):
                self.manager.reset_mock()
                self.manager.return_value = reason
                result = execute(self.runner, "ignored", "")
                unit = result["stdout"]
                units.append(unit)
                self.assertRegex(unit, r"^teaching-lab-job-[0-9a-f]{32}\.service$")
                self.assertEqual(result["exit_code"], 124 if reason == "exit-code" else None)
                self.assertEqual(result["timed_out"], reason == "timeout")
                self.assertEqual(
                    [call.args for call in self.manager.call_args_list],
                    [("show", "-p", "Result", "--value", unit), ("reset-failed", unit)],
                )
        self.assertNotEqual(*units)

    def test_missing_failure_metadata_is_an_infrastructure_error(self):
        self.script('printf "manager diagnostic" >&2\nexit 1')
        self.manager.return_value = None
        with self.assertRaises(OSError):
            execute(self.runner, "ignored", "")

    def test_outer_limit_stops_unit_and_allows_wrapper_cleanup(self):
        stopped = self.runner.with_name("stop")
        cleaned = self.runner.with_name("cleaned")

        def control(command, *args):
            if command == "stop":
                stopped.touch()
            return ""

        self.manager.side_effect = control
        self.script(
            'dir="$(dirname "$0")"\ntrap \'touch "$dir/cleaned"\' EXIT\n'
            'while [ ! -f "$dir/stop" ]; do sleep 0.02; done'
        )
        result = execute(self.runner, "ignored", "", timeout=0.15)
        self.assertTrue(result["timed_out"])
        self.assertTrue(cleaned.exists())
        self.assertEqual(self.manager.call_args_list[0].args[:2], ("stop", "--no-block"))

    def test_timeout_with_descendant_holding_pipes(self):
        self.script("sleep 10 &\nexit 0")
        result = execute(self.runner, "ignored", "", timeout=0.2)
        self.assertTrue(result["timed_out"])
        self.assertIsNone(result["exit_code"])

    def test_wrapper_receives_read_only_stdin(self):
        self.script(
            "exec /usr/bin/python3 -c 'import fcntl, os, sys; "
            "assert fcntl.fcntl(0, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY; "
            "print(sys.stdin.read())'"
        )
        result = execute(self.runner, "ignored", "read me")
        self.assertEqual(result["exit_code"], 0, result["stderr"])
        self.assertEqual(result["stdout"], "read me\n")

    def test_output_overflow_ends_job(self):
        self.script("yes text")
        result = execute(self.runner, "ignored", "")
        self.assertFalse(result["timed_out"])
        self.assertNotEqual(result["exit_code"], 0)
        self.assertIn("output limit exceeded", result["stderr"])
        self.assertLessEqual(len(result["stdout"]) + len(result["stderr"]), OUTPUT_LIMIT)

    @contextmanager
    def serving(self, *args, **kwargs):
        self.script("cat")
        with make_server(("127.0.0.1", 0), self.runner, *args, **kwargs) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:

                def post(payload, token="fixture", path="/execute"):
                    conn = http.client.HTTPConnection(*server.server_address, timeout=2)
                    try:
                        conn.request(
                            "POST",
                            path,
                            json.dumps(payload),
                            {
                                "Authorization": "Bearer " + token,
                                "Content-Type": "application/json",
                            },
                        )
                        response = conn.getresponse()
                        return response.status, json.loads(response.read())
                    finally:
                        conn.close()

                yield server, post
            finally:
                server.shutdown()
                worker.join()

    def test_http_auth_validation_busy_and_result(self):
        with self.serving("fixture") as (server, post):
            self.assertEqual(post({"code": "ok"}, token="unrelated")[0], 401)
            self.assertEqual(post({"code": 42})[0], 400)
            self.assertEqual(post({"code": "ok", "stdin": "\ud800"})[0], 400)
            self.assertEqual(post({"code": "ok", "args": ["ignored"]})[0], 400)
            with server.slot:
                self.assertEqual(post({"code": "ok"})[0], 200)
                self.assertTrue(server.slot.acquire(blocking=False))
                try:
                    self.assertEqual(post({"code": "ok"})[0], 200)
                    self.assertTrue(server.slot.acquire(blocking=False))
                    try:
                        self.assertEqual(post({"code": "ok"})[0], 429)
                    finally:
                        server.slot.release()
                finally:
                    server.slot.release()
            status, body = post({"code": "ignored", "stdin": "42\n"})
            self.assertEqual(status, 200)
            self.assertEqual(
                body, {"stdout": "42\n", "stderr": "", "timed_out": False, "exit_code": 0}
            )

    def test_java_has_a_separate_authenticated_runner(self):
        with self.serving("fixture") as (server, post):
            def request(token="fixture"):
                return post({"code": "class Main {}"}, token, "/execute/java")
            self.assertEqual(request("bad")[0], 401)
            self.assertEqual(request()[0], 503)
            server.java_runner = str(self.runner)
            result = {"stdout": "", "stderr": "Main.java:2: error", "exit_code": 65, "timed_out": False}
            with patch("server.execute", return_value=result) as run:
                status, body = request()
            self.assertEqual(status, 200)
            self.assertTrue(body["compile_error"])
            run.assert_called_once_with(str(self.runner), "class Main {}", "", timeout=18, java=True)

    def test_only_original_bearer_matches_configured_digest(self):
        verifier = hashlib.sha256(b"fixture").hexdigest()
        with self.serving(token_sha256=verifier.upper()) as (_, post):
            for invalid in ("unrelated", verifier, verifier.upper(), ""):
                self.assertEqual(post({"code": "ok"}, invalid)[0], 401)
            self.assertEqual(post({"code": "ok"}, "fixture")[0], 200)

    def test_startup_requires_one_explicit_valid_credential(self):
        self.script("cat")
        digest = hashlib.sha256(b"example").hexdigest()
        for settings in (
            {},
            {"token": ""},
            {"token_sha256": ""},
            {"token": "example", "token_sha256": digest},
            {"token_sha256": digest[:-1]},
            {"token_sha256": "Z" * 64},
            {"token_sha256": digest + "\n"},
        ):
            with self.subTest(settings=settings), self.assertRaises(ValueError):
                make_server(("127.0.0.1", 0), self.runner, **settings)


@unittest.skipUnless(os.environ.get("LAB_TEST_SYSTEMD_USER") == "1", "opt-in user systemd test")
class SystemdUserTest(unittest.TestCase):
    def test_actual_user_units_report_exit_timeout_and_release_failed_state(self):
        systemctl = adapter.systemctl
        observed = []

        def user_control(*args):
            result = systemctl("--user", *args)
            observed.append((args, result))
            return result

        with (
            tempfile.TemporaryDirectory() as temp,
            patch("server.systemctl", side_effect=user_control),
        ):
            runner = Path(temp) / "wrapper"
            runner.write_text(
                '#!/bin/sh\nexec /usr/bin/systemd-run --user --unit="$LAB_SYSTEMD_UNIT"'
                " --quiet --pipe --wait -p NoNewPrivileges=yes -p RuntimeMaxSec=1"
                ' -p TimeoutStopSec=1 /usr/bin/python3 "$1"\n'
            )
            runner.chmod(0o700)
            for script, reason, code in (
                ("import sys; sys.exit(124)", "exit-code", 124),
                ("import time; time.sleep(5)", "timeout", None),
            ):
                with self.subTest(reason=reason):
                    observed.clear()
                    result = execute(runner, script, "")
                    self.assertEqual(
                        result,
                        {"stdout": "", "stderr": "", "timed_out": code is None, "exit_code": code},
                    )
                    (show, actual), (reset, cleared) = observed
                    self.assertEqual(actual, reason)
                    self.assertEqual(reset, ("reset-failed", show[-1]))
                    self.assertEqual(cleared, "")
                    self.assertEqual(
                        systemctl(
                            "--user", "list-units", "--all", "--plain", "--no-legend", show[-1]
                        ),
                        "",
                    )


if __name__ == "__main__":
    unittest.main()
