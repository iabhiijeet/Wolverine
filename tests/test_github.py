import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import call, patch

from agents.gateway import create_agent
from core.github import GitHub


class GitHubTest(unittest.TestCase):
    def setUp(self):
        self.github = GitHub("bot-secret", "healer-bot")

    def test_startup_requires_both_bot_variables(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "HEALER_BOT_GITHUB_TOKEN, HEALER_BOT_USER"):
                create_agent()
        with patch.dict(os.environ, {"HEALER_BOT_GITHUB_TOKEN": "token"}, clear=True):
            with self.assertRaisesRegex(ValueError, "HEALER_BOT_USER"):
                create_agent()

    def test_repository_must_be_public_and_not_archived(self):
        with patch.object(self.github, "request", return_value={"private": True, "archived": False}):
            with self.assertRaisesRegex(ValueError, "public"):
                self.github.repository("acme/calc")
        with patch.object(self.github, "request", return_value={"private": False, "archived": True}):
            with self.assertRaisesRegex(ValueError, "archived"):
                self.github.repository("acme/calc")

    def test_pull_request_number_is_rejected(self):
        with patch.object(self.github, "request", return_value={"pull_request": {}}):
            with self.assertRaisesRegex(ValueError, "PR, not an issue"):
                self.github.issue("acme/calc", 3)

    def test_reuses_existing_bot_fork(self):
        fork = {"full_name": "healer-bot/calc", "fork": True,
                "parent": {"full_name": "acme/calc"}}
        with patch.object(self.github, "request", side_effect=[fork, fork]) as request:
            self.assertEqual(self.github.ensure_fork("acme/calc", "main"), "healer-bot/calc")
        self.assertEqual(request.call_count, 2)
        self.assertTrue(all(item.args[0] == "GET" for item in request.call_args_list))

    def test_creates_and_waits_for_new_fork(self):
        fork = {"full_name": "healer-bot/calc", "fork": True,
                "parent": {"full_name": "acme/calc"}}
        responses = [None, {"full_name": "healer-bot/calc"}, None, fork, {"object": {"sha": "abc"}}]
        with patch.object(self.github, "request", side_effect=responses) as request, patch("core.github.time.sleep"):
            self.assertEqual(self.github.ensure_fork("acme/calc", "main"), "healer-bot/calc")
        self.assertIn(call("POST", "/repos/acme/calc/forks", {}), request.call_args_list)

    def test_refuses_unrelated_bot_repository(self):
        unrelated = {"full_name": "healer-bot/calc", "fork": False}
        with patch.object(self.github, "request", side_effect=[unrelated, unrelated]):
            with self.assertRaisesRegex(ValueError, "not a fork"):
                self.github.ensure_fork("acme/calc", "main")

    def test_push_uses_bot_fork_and_bot_token_only(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"GITHUB_TOKEN": "personal"}), patch(
            "core.github.command"
        ) as command:
            self.github.push(Path(directory), "healer-bot/calc", "healer/issue-3-abcdef123456")
        args = command.call_args.args[0]
        env = command.call_args.kwargs["env"]
        self.assertIn("https://github.com/healer-bot/calc.git", args)
        self.assertNotIn("origin", args)
        self.assertEqual(env["HEALER_BOT_GITHUB_TOKEN"], "bot-secret")
        self.assertNotIn("GITHUB_TOKEN", env)

    def test_cross_fork_pull_request_head(self):
        with patch.object(self.github, "request", return_value={"html_url": "https://example/pr/1"}) as request:
            self.github.pr("acme/calc", "Fix #3", "body", "healer/issue-3-abcdef123456", "main")
        self.assertEqual(request.call_args.args[1], "/repos/acme/calc/pulls")
        self.assertEqual(request.call_args.args[2]["head"], "healer-bot:healer/issue-3-abcdef123456")
        self.assertEqual(request.call_args.args[2]["base"], "main")

    def test_existing_pr_lookup_uses_bot_head(self):
        with patch.object(self.github, "request", return_value=[{"html_url": "https://example/pr/1"}]) as request:
            self.assertEqual(self.github.existing_pr("acme/calc", "healer/issue-3-abcdef123456"),
                             "https://example/pr/1")
        self.assertIn("head=healer-bot%3Ahealer%2Fissue-3-abcdef123456", request.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
