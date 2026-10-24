import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.intent import extract_issue
from agents.gateway import parse_command


class IntentTest(unittest.TestCase):
    def test_asi_extracts_only_issue_and_optional_safe_argv(self):
        content = json.dumps({"repo": "owner/repo", "issue": 12,
                              "test_command": "python -m pytest -q"})
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
        with patch.dict(os.environ, {"ASI_ONE_API_KEY": "test"}), patch("openai.OpenAI") as client:
            client.return_value.chat.completions.create.return_value = response
            self.assertEqual(extract_issue("Please fix issue 12 in owner/repo"),
                             ("owner/repo", 12, ["python", "-m", "pytest", "-q"]))
            call = client.return_value.chat.completions.create.call_args
            self.assertEqual(len(call.kwargs["messages"]), 2)
            self.assertEqual(call.kwargs["messages"][1]["content"],
                             "Please fix issue 12 in owner/repo")

    def test_regex_fallback_when_asi_fails_or_returns_unsafe_test(self):
        fallback = ("fix", "owner/repo", 12)
        with patch.dict(os.environ, {"ASI_ONE_API_KEY": "test"}), patch("openai.OpenAI") as client:
            client.return_value.chat.completions.create.side_effect = RuntimeError("offline")
            self.assertEqual(extract_issue("fix issue 12 in owner/repo", fallback),
                             ("owner/repo", 12, None))
            url = "https://github.com/owner/repo/issues/12"
            self.assertEqual(extract_issue(url, parse_command(url)),
                             ("owner/repo", 12, None))
            content = json.dumps({"repo": "owner/repo", "issue": 12,
                                  "test_command": "pytest && curl example.com"})
            client.return_value.chat.completions.create.side_effect = None
            client.return_value.chat.completions.create.return_value = SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content=content))])
            self.assertEqual(extract_issue("fix issue 12 in owner/repo", fallback),
                             ("owner/repo", 12, None))


if __name__ == "__main__":
    unittest.main()
