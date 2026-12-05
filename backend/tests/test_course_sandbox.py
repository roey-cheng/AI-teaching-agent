"""Check the authenticated transport used by coursework and the assistant."""

import json
import os
import unittest
from unittest.mock import Mock, patch

import httpx

from app.api.errors import APIError
from app.services.python_sandbox import execute_java, execute_python


class CourseSandboxTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"LAB_SANDBOX_TOKEN": "test-token"}))
        self.reply = httpx.Response(200, json={
            "stdout": "ok", "stderr": "", "exit_code": 0, "timed_out": False,
        })
        self.requests = []

        def receive(request):
            self.requests.append(request)
            return self.reply

        client = httpx.AsyncClient
        transport = httpx.MockTransport(receive)
        self.enterContext(patch(
            "app.services.python_sandbox.httpx.AsyncClient",
            side_effect=lambda **kwargs: client(transport=transport, **kwargs),
        ))

    async def test_forwards_input_and_checks_limit(self):
        limit = Mock()
        result = await execute_python("print(input())", "课程", check_limit=limit)
        limit.assert_called_once_with()
        self.assertEqual(result.stdout, "ok")
        [request] = self.requests
        self.assertEqual(request.url.path, "/execute")
        self.assertEqual(request.headers["authorization"], "Bearer test-token")
        self.assertNotIn("cookie", request.headers)
        self.assertEqual(json.loads(request.content), {"code": "print(input())", "stdin": "课程"})

    async def test_busy_unavailable_and_invalid_responses(self):
        for runner, reply, code in (
            (execute_python, httpx.Response(429), "SANDBOX_BUSY"),
            (execute_python, httpx.Response(502), "SANDBOX_UNAVAILABLE"),
            (execute_java, httpx.Response(503), "JAVA_SANDBOX_UNAVAILABLE"),
            (execute_python, httpx.Response(200, json={}), "SANDBOX_UNAVAILABLE"),
        ):
            self.reply = reply
            with self.assertRaises(APIError) as caught:
                await runner("example")
            self.assertEqual(caught.exception.code, code)
        del os.environ["LAB_SANDBOX_TOKEN"]
        with self.assertRaises(APIError) as caught:
            await execute_python("example")
        self.assertEqual(caught.exception.code, "SANDBOX_UNAVAILABLE")
        self.assertEqual(len(self.requests), 4)
