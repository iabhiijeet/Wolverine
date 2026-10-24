import os
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core import sandbox
from core.detect import TestPlan


class SandboxTest(unittest.TestCase):
    def test_docker_runs_respect_global_limit(self):
        active = 0
        peak = 0
        entered = threading.Event()
        release = threading.Event()
        mutex = threading.Lock()

        def run(*args, **kwargs):
            nonlocal active, peak
            with mutex:
                active += 1
                peak = max(peak, active)
                if active == 2:
                    entered.set()
            try:
                self.assertTrue(release.wait(2))
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            finally:
                with mutex:
                    active -= 1

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HEALER_STATE_VOLUME": ""}), patch(
            "core.sandbox.subprocess.run", side_effect=run
        ):
            with ThreadPoolExecutor(max_workers=4) as executor:
                futures = [executor.submit(sandbox.test, Path(directory), "python:3.12", ["true"]) for _ in range(4)]
                try:
                    self.assertTrue(entered.wait(2))
                    time.sleep(0.05)
                    self.assertEqual(peak, 2)
                finally:
                    release.set()
                self.assertTrue(all(future.result()[0] == 0 for future in futures))

    def test_named_volume_mounts_only_current_checkout(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / ("a" * 32) / "checkout"
            checkout.mkdir(parents=True)
            (checkout / ".git").mkdir()
            settings = {"HEALER_STATE_DIR": str(root), "HEALER_STATE_VOLUME": "healer-state"}
            with patch.dict(os.environ, settings), patch("core.sandbox.subprocess.run") as process:
                process.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
                sandbox.test(checkout, "python:3.12", ["true"])
            command = process.call_args.args[0]
            subpath = "a" * 32 + "/checkout"
            self.assertIn(f"type=volume,source=healer-state,target=/workspace,volume-subpath={subpath}", command)
            self.assertIn(f"type=volume,source=healer-state,target=/workspace/.git,volume-subpath={subpath}/.git,readonly", command)

    def test_setup_has_network_and_tests_do_not(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / ("a" * 32) / "checkout"
            checkout.mkdir(parents=True)
            (checkout / ".git").mkdir()
            plan = TestPlan("python", "python:3.12-slim", ["python", "-m", "pytest"],
                            "healer-deps-python-" + "b" * 32)
            with patch.dict(os.environ, {"HEALER_STATE_VOLUME": "", "HEALER_BOT_GITHUB_TOKEN": "secret"}), patch(
                "core.sandbox.subprocess.run"
            ) as process:
                process.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
                sandbox.setup(checkout, plan)
                setup_command = process.call_args.args[0]
                self.assertEqual(process.call_args.kwargs["timeout"], 300)
                sandbox.test(checkout, plan.image, plan.argv, plan=plan)
                test_command = process.call_args.args[0]
                self.assertNotIn("shell", process.call_args.kwargs)
            self.assertEqual(setup_command[setup_command.index("--network") + 1], "bridge")
            self.assertIn("/workspace:ro", setup_command[setup_command.index("-v") + 1])
            self.assertNotIn("secret", " ".join(setup_command))
            self.assertNotIn("/var/run/docker.sock", " ".join(setup_command))
            self.assertIn("--cap-drop", setup_command)
            self.assertIn("--security-opt", setup_command)
            self.assertIn("no-new-privileges", setup_command)
            for limit in ("--cpus", "--memory", "--pids-limit", "--read-only"):
                self.assertIn(limit, setup_command)
            self.assertIn("--user", setup_command)
            self.assertNotEqual(setup_command[setup_command.index("--user") + 1].split(":")[0], "0")
            self.assertEqual([setup_command[i + 1] for i, item in enumerate(setup_command) if item == "-e"],
                             ["HOME=/tmp"])
            self.assertEqual([item for item in setup_command if item == "-v"], ["-v", "-v"])
            self.assertIn(f"/dependency-cache/{plan.cache_key}:/deps:rw", " ".join(setup_command).replace("\\", "/"))
            self.assertIn("if [ ! -f /deps/.ready ]", setup_command[-1])
            self.assertEqual(test_command[test_command.index("--network") + 1], "none")
            self.assertIn(f"/dependency-cache/{plan.cache_key}:/deps:ro", " ".join(test_command).replace("\\", "/"))
            self.assertEqual(test_command[-4:], [plan.image, *plan.argv])

    def test_node_setup_uses_npm_ci_for_lockfile(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / ("a" * 32) / "checkout"
            checkout.mkdir(parents=True)
            (checkout / "package.json").write_text('{"scripts":{"test":"node test.js"}}')
            (checkout / "package-lock.json").write_text("{}")
            plan = TestPlan("node", "node:20-slim", ["npm", "test"],
                            "healer-deps-node-" + "b" * 32, has_package_lock=True)
            with patch.dict(os.environ, {"HEALER_STATE_VOLUME": ""}), patch("core.sandbox.subprocess.run") as process:
                process.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
                sandbox.setup(checkout, plan)
                self.assertIn("npm ci --cache", process.call_args.args[0][-1])

    def test_failed_or_timed_out_setup_invalidates_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / ("a" * 32) / "checkout"
            checkout.mkdir(parents=True)
            plan = TestPlan("python", "python:3.12-slim", ["python", "-m", "pytest"],
                            "healer-deps-python-" + "c" * 32)
            cache = Path(directory) / "dependency-cache" / plan.cache_key

            def fail(cmd, **kwargs):
                cache.joinpath("partial").write_text("incomplete")
                return SimpleNamespace(returncode=1, stdout="", stderr="install failed")

            with patch.dict(os.environ, {"HEALER_STATE_VOLUME": ""}), patch(
                "core.sandbox.subprocess.run", side_effect=fail
            ):
                self.assertEqual(sandbox.setup(checkout, plan)[0], 1)
            self.assertFalse(cache.exists())

            def timeout(cmd, **kwargs):
                if cmd[1] == "run":
                    cache.joinpath("partial").write_text("incomplete")
                    raise __import__("subprocess").TimeoutExpired(cmd, 1)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            with patch.dict(os.environ, {"HEALER_STATE_VOLUME": ""}), patch(
                "core.sandbox.subprocess.run", side_effect=timeout
            ):
                self.assertEqual(sandbox.setup(checkout, plan)[0], 124)
            self.assertFalse(cache.exists())

    def test_unconfirmed_timeout_blocks_cache_reuse(self):
        with tempfile.TemporaryDirectory() as directory:
            checkout = Path(directory) / ("a" * 32) / "checkout"
            checkout.mkdir(parents=True)
            plan = TestPlan("python", "python:3.12-slim", ["python", "-m", "pytest"],
                            "healer-deps-python-" + "d" * 32)

            def timeout_without_cleanup(cmd, **kwargs):
                if cmd[1] == "run":
                    raise __import__("subprocess").TimeoutExpired(cmd, 1)
                return SimpleNamespace(returncode=1, stdout="", stderr="")

            with patch.dict(os.environ, {"HEALER_STATE_VOLUME": ""}), patch(
                "core.sandbox.subprocess.run", side_effect=timeout_without_cleanup
            ):
                with self.assertRaisesRegex(RuntimeError, "could not be stopped"):
                    sandbox.setup(checkout, plan)
            invalid = Path(directory) / "dependency-cache" / f".{plan.cache_key}.invalid"
            self.assertTrue(invalid.exists())
            with patch.dict(os.environ, {"HEALER_STATE_VOLUME": ""}), patch(
                "core.sandbox.subprocess.run"
            ) as process:
                with self.assertRaisesRegex(RuntimeError, "cache is invalid"):
                    sandbox.setup(checkout, plan)
                process.assert_not_called()

    def test_named_setup_mounts_only_checkout_and_cache_subpaths(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            checkout = root / ("a" * 32) / "checkout"
            checkout.mkdir(parents=True)
            plan = TestPlan("python", "python:3.12-slim", ["python", "-m", "pytest"],
                            "healer-deps-python-" + "e" * 32)
            settings = {"HEALER_STATE_DIR": str(root), "HEALER_STATE_VOLUME": "healer-state"}
            with patch.dict(os.environ, settings), patch("core.sandbox.subprocess.run") as process:
                process.return_value = SimpleNamespace(returncode=0, stdout="", stderr="")
                sandbox.setup(checkout, plan)
                command = process.call_args.args[0]
                self.assertEqual(command.count("--mount"), 2)
                self.assertIn(f"type=volume,source=healer-state,target=/workspace,volume-subpath={'a' * 32}/checkout,readonly", command)
                self.assertIn(f"type=volume,source=healer-state,target=/deps,volume-subpath=dependency-cache/{plan.cache_key}", command)
                self.assertNotIn("/var/run/docker.sock", " ".join(command))

    def test_test_argv_rejects_shell_operators_and_outside_paths(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"HEALER_STATE_VOLUME": ""}), patch(
            "core.sandbox.subprocess.run"
        ) as process:
            for argument in ("&&", ";", "|", "$(id)", "`id`", "../secret", "/etc/passwd",
                             "C:\\secret", "--config=../../outside"):
                with self.subTest(argument=argument), self.assertRaises(ValueError):
                    sandbox.test(Path(directory), "python:3.12-slim", ["pytest", argument])
            process.assert_not_called()


if __name__ == "__main__":
    unittest.main()
