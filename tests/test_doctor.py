import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from core import doctor


class DoctorTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = {
            "AGENT_SEED_PHRASE": "private-seed-value",
            "ASI_ONE_API_KEY": "private-asi-value",
            "HEALER_BOT_GITHUB_TOKEN": "private-bot-value",
            "HEALER_BOT_USER": "healer-bot",
            "HEALER_STATE_DIR": self.temp.name,
        }

    @staticmethod
    def github_response(login="healer-bot", scopes="public_repo"):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = 200
        response.headers = {"X-OAuth-Scopes": scopes}
        response.read.return_value = json.dumps({"login": login}).encode()
        return response

    def test_all_five_checks_pass_without_printing_values(self):
        output = io.StringIO()
        with patch("core.doctor.subprocess.run", return_value=SimpleNamespace(
            returncode=0, stdout="26.1.4\n")), patch(
            "core.doctor.urllib.request.urlopen", return_value=self.github_response()
        ) as github, patch("openai.OpenAI") as client, patch(
            "core.doctor.shutil.disk_usage", return_value=SimpleNamespace(free=doctor.MIN_FREE_BYTES)
        ):
            self.assertTrue(doctor.run_doctor(self.env, output))
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertTrue(all(line.startswith("PASS ") for line in lines))
        self.assertEqual(github.call_args.args[0].full_url, "https://api.github.com/user")
        self.assertEqual(client.return_value.chat.completions.create.call_args.kwargs["max_tokens"], 4)
        for value in self.env.values():
            self.assertNotIn(value, output.getvalue())

    def test_docker_unreachable_and_old_engine(self):
        with patch("core.doctor.subprocess.run", return_value=SimpleNamespace(returncode=1, stdout="")):
            self.assertIn("daemon is not reachable", doctor.check_docker().detail)
        with patch("core.doctor.subprocess.run", return_value=SimpleNamespace(
            returncode=0, stdout="25.0.5")):
            self.assertIn("older than 26", doctor.check_docker().detail)

    def test_missing_env_lists_names_without_values(self):
        result = doctor.check_env({"ASI_ONE_API_KEY": "private-asi-value"})
        self.assertFalse(result.ok)
        self.assertIn("HEALER_BOT_GITHUB_TOKEN", result.detail)
        self.assertNotIn("private-asi-value", result.detail)

    def test_bot_login_scope_and_api_failure_are_sanitized(self):
        with patch("core.doctor.urllib.request.urlopen", return_value=self.github_response(login="other")):
            self.assertIn("does not match", doctor.check_bot(self.env).detail)
        with patch("core.doctor.urllib.request.urlopen", return_value=self.github_response(scopes="read:user")):
            self.assertIn("public_repo", doctor.check_bot(self.env).detail)
        with patch("core.doctor.urllib.request.urlopen", side_effect=RuntimeError("private-bot-value")):
            result = doctor.check_bot(self.env)
            self.assertFalse(result.ok)
            self.assertNotIn("private-bot-value", result.detail + result.hint)

    def test_asi_failure_does_not_expose_exception(self):
        with patch("openai.OpenAI", side_effect=RuntimeError("private-asi-value")):
            result = doctor.check_asi(self.env)
        self.assertFalse(result.ok)
        self.assertNotIn("private-asi-value", result.detail + result.hint)

    def test_state_missing_unwritable_and_low_space(self):
        missing = dict(self.env, HEALER_STATE_DIR=str(Path(self.temp.name) / "absent"))
        self.assertIn("does not exist", doctor.check_state(missing).detail)
        with patch("core.doctor.tempfile.NamedTemporaryFile", side_effect=PermissionError("private-seed-value")):
            self.assertIn("not writable", doctor.check_state(self.env).detail)
        with patch("core.doctor.shutil.disk_usage", return_value=SimpleNamespace(
            free=doctor.MIN_FREE_BYTES - 1)):
            self.assertIn("less than 5 GB", doctor.check_state(self.env).detail)

    def test_failures_print_one_hint_per_failed_check(self):
        output = io.StringIO()
        with patch("core.doctor.check_docker", side_effect=RuntimeError("private-seed-value")), patch(
            "core.doctor.check_bot", return_value=doctor.Check(False, "Invalid bot token.", "Replace the bot token.")
        ), patch("core.doctor.check_asi", return_value=doctor.Check(True, "OK")), patch(
            "core.doctor.check_state", return_value=doctor.Check(True, "OK")):
            self.assertFalse(doctor.run_doctor(self.env, output))
        lines = output.getvalue().splitlines()
        self.assertEqual(len(lines), 5)
        self.assertEqual(sum(line.startswith("FAIL ") for line in lines), 2)
        self.assertEqual(sum("Fix:" in line for line in lines), 2)
        self.assertNotIn("private-seed-value", output.getvalue())
        self.assertNotIn("Traceback", output.getvalue())

    def test_cli_doctor_returns_failure_exit_status(self):
        from agents.cli import main
        with patch("sys.argv", ["healer", "doctor"]), patch(
            "core.doctor.run_doctor", return_value=False
        ) as check:
            self.assertEqual(main(), 1)
            check.assert_called_once_with()

    def test_agent_startup_checks_before_creating_agent(self):
        from agents.gateway import main
        with patch("agents.gateway.run_doctor", return_value=False), patch(
            "agents.gateway.create_agent"
        ) as create:
            self.assertEqual(main(), 1)
            create.assert_not_called()
        output = io.StringIO()
        with patch("agents.gateway.run_doctor", return_value=True), patch(
            "agents.gateway.create_agent", side_effect=RuntimeError("private-seed-value")
        ), redirect_stdout(output):
            self.assertEqual(main(), 1)
        self.assertIn("FAIL Agent startup", output.getvalue())
        self.assertNotIn("private-seed-value", output.getvalue())


if __name__ == "__main__":
    unittest.main()
