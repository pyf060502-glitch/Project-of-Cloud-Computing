"""只模拟 HTTP 传输，不读取开发机上的模型配置或访问网络。"""

import io
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler

from rental.adapters.model_client import ChatClient
from rental.agents.model import ModelRequest, ModelUnavailable
from rental.schemas import Role


URL = "https://example.test/v1/chat/completions"
CONFIG = {"RENTAL_MODEL_URL": URL, "RENTAL_MODEL_NAME": "demo", "RENTAL_MODEL_KEY": "test-key"}


def response(**changes):
    value = dict(model="demo-2", choices=[{"message": {"content": "raw text"}}],
                 usage={"prompt_tokens": 12, "completion_tokens": 7})
    return io.BytesIO(json.dumps({**value, **changes}).encode())


class ChatClientTests(unittest.TestCase):
    def setUp(self):
        with patch.dict(os.environ, CONFIG):
            self.client = ChatClient.from_env()
        self.open = self.enterContext(patch.object(self.client._opener, "open"))

    def test_missing_or_invalid_config(self):
        for field in CONFIG:
            with self.subTest(field=field), patch.dict(os.environ, {**CONFIG, field: ""}):
                with self.assertRaisesRegex(ValueError, field):
                    ChatClient.from_env()
        for url in ("http://example.test/chat/completions", "https://example.test/v1",
                    "https://user:test-key@example.test/chat/completions",
                    "https://example.test:bad/chat/completions", URL + "?key=test-key"):
            with self.subTest(url=url), self.assertRaises(ValueError) as caught:
                ChatClient(url, "demo", "test-key")
            self.assertNotIn("test-key", str(caught.exception))
        for host in ("127.0.0.1", "[::1]", "localhost"):
            ChatClient(f"http://{host}:8000/v1/chat/completions", "demo", "test-key")
        self.open.assert_not_called()

    def test_generate_separates_untrusted_data_and_preserves_raw_content(self):
        request = ModelRequest(role=Role.SCOUT, system_prompt="角色要求", prompt_version="1.0",
                               task={"goal": "找房"}, context={"listing": "广告内容"},
                               tools={"get_listing": {}}, result_schema={}, observations=[],
                               rounds_left=2, calls_left=3, timeout_seconds=8)
        self.open.return_value = response()
        result = self.client.generate(request)
        self.open.assert_called_once()
        req = self.open.call_args.args[0]
        limit = self.open.call_args.kwargs["timeout"]
        self.assertTrue(0 < limit <= 8)
        self.assertEqual((req.full_url, req.get_method()), (URL, "POST"))
        self.assertEqual(req.get_header("Authorization"), "Bearer test-key")
        body = json.loads(req.data)
        self.assertEqual(set(body), {"model", "messages", "stream"})
        self.assertEqual(body["model"], "demo")
        self.assertFalse(body["stream"])
        self.assertEqual(body["messages"][0], {"role": "system", "content": "角色要求"})
        self.assertEqual(body["messages"][1]["role"], "user")
        self.assertEqual(json.loads(body["messages"][1]["content"]),
                         request.model_dump(mode="json", exclude={"system_prompt", "timeout_seconds"}))
        self.assertEqual((result.content, result.model, result.input_tokens, result.output_tokens),
                         ("raw text", "demo-2", 12, 7))

    def test_no_redirect_or_retry_and_no_provider_diagnostics(self):
        redirect = next(h for h in self.client._opener.handlers if isinstance(h, HTTPRedirectHandler))
        self.assertIsNone(redirect.redirect_request(None, None, 302, "", {}, URL))
        for problem, expected in (
            (HTTPError(URL, 307, "private", {}, None), ModelUnavailable),
            (HTTPError(URL, 429, "private", {}, None), ModelUnavailable),
            (HTTPError(URL, 504, "private", {}, None), TimeoutError),
            (URLError("private"), ModelUnavailable),
            (URLError(TimeoutError("private")), TimeoutError),
            (TimeoutError("private"), TimeoutError),
        ):
            with self.subTest(problem=type(problem)):
                self.open.reset_mock()
                self.open.side_effect = problem
                with self.assertRaises(expected) as caught:
                    self.client.complete("管家", {"goal": "找房"}, 3)
                self.assertEqual(str(caught.exception), "")
                self.open.assert_called_once()

    def test_malformed_envelope_rejected(self):
        for bad in (response(usage=None), response(choices=[]), response(model=""),
                    io.BytesIO(b"private")):
            self.open.return_value = bad
            with self.assertRaises(ModelUnavailable):
                self.client.complete("管家", {}, 3)

    def test_no_call_after_deadline_and_late_response_ignored(self):
        with self.assertRaises(TimeoutError):
            self.client.complete("管家", {}, 0)
        self.open.assert_not_called()
        self.open.return_value = response()
        with patch("rental.adapters.model_client.monotonic", side_effect=(0, 1, 4)):
            with self.assertRaises(TimeoutError):
                self.client.complete("管家", {}, 3)
        self.open.assert_called_once()
