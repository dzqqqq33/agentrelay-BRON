from agent_relay import verification, mcp_server
import os
import unittest
from unittest.mock import patch


class RedactionTests(unittest.TestCase):
    def test_usage(self):
        plain = "token cost, token budget, token=4096 max_tokens: 128k token: 1.5M token=demo secret sauce password: reset"
        self.assertEqual(verification.redact(plain), plain)
        self.assertEqual(mcp_server._clean(plain), plain)

    def test_credentials(self):
        for value in ["abC12345", "secret-value", "longopaquecredential", "sk-" + "a"*14,
                      "ghp_" + "b"*18, "eyJabc.abc.xyz", "AKIA" + "1"*16]:
            self.assertNotIn(value, verification.redact('{"token": "' + value + '"}'))
        for line in ["Authorization: Basic short", "Cookie: id=short", "SET-Cookie: short", "Bearer short"]:
            self.assertNotIn("short", verification.redact(line))
        with patch.dict(os.environ, CUSTOM_API_KEY="actual"):
            self.assertNotIn("actual", verification.redact("actual"))
