import os
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from agents.orchestrator import Orchestrator
from core.security import apply_patch, git, patch_paths
from core.state import Store


class FakeGitHub:
    def __init__(self, source):
        self.source = source
        self.pushes = 0
        self.prs = 0
        self.published = None
        self.fail_push_once = False

    def repository(self, repo):
        return {"default_branch": "main", "private": False, "archived": False}

    def issue(self, repo, number):
        return {"title": "Fix broken math", "body": "add returns the wrong answer"}

    def default_branch(self, repo):
        return "main"

    def branch_sha(self, repo, branch):
        return git(self.source, "rev-parse", "HEAD").strip()

    def clone(self, repo, dest):
        subprocess.run(["git", "clone", "-q", str(self.source), str(dest)], check=True)

    def ensure_fork(self, repo, base):
        return "healer-bot/calc"

    def push(self, directory, fork, branch):
        assert fork == "healer-bot/calc"
        self.pushes += 1
        if self.fail_push_once:
            self.fail_push_once = False
            raise RuntimeError("temporary push failure")

    def pr(self, repo, title, body, head, base):
        self.prs += 1
        self.published = (repo, title, body, head, base)
        return "https://github.com/acme/calc/pull/1"

    def existing_pr(self, repo, branch):
        return ""


class FakePlanner:
    def propose(self, task, issue, files, observations=""):
        if task.startswith("Add a minimal regression"):
            return {"reason": "Report the bug", "patch": (
                "diff --git a/tests/test_calc.py b/tests/test_calc.py\n"
                "--- a/tests/test_calc.py\n+++ b/tests/test_calc.py\n"
                "@@ -1 +1,2 @@\n-assert True\n+assert True\n+assert 1 + 1 == 2\n")}
        return {"reason": "e3 proves the reported regression", "patch": (
            "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n"
            "@@ -1 +1 @@\n-def add(a, b): return a - b\n+def add(a, b): return a + b\n")}


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "tests").mkdir()
        (self.source / "tests/test_calc.py").write_text("assert True\n")
        (self.source / "calc.py").write_text("def add(a, b): return a - b\n")
        for cmd in (["init", "-q", "-b", "main"], ["add", "."],
                    ["-c", "user.name=Tester", "-c", "user.email=test@example.com", "commit", "-qm", "init"]):
            subprocess.run(["git", *cmd], cwd=self.source, check=True)
        self.github = FakeGitHub(self.source)
        self.worker = Orchestrator(Store(self.root / "state"), self.github, FakePlanner())
        setup_patcher = patch("agents.orchestrator.setup", return_value=(0, "dependencies ready"))
        setup_patcher.start()
        self.addCleanup(setup_patcher.stop)

    def test_approval_gates_publication(self):
        with patch("agents.orchestrator.test", side_effect=[(0, "baseline passed"), (1, "regression failed"), (0, "test passed")]):
            run = self.worker.investigate("acme/calc", 3, "sender-A", ["python", "-m", "pytest"], "python:3.12")
            self.assertEqual(run.status, "awaiting_approval", run.error)
            self.assertEqual([e.trust for e in run.evidence], ["reported", "observed", "observed", "observed"])
            self.assertEqual(self.github.pushes, 0)
            with self.assertRaisesRegex(ValueError, "identity"):
                self.worker.approve(run.id, "sender-B", run.diff_hash)
            with self.assertRaisesRegex(ValueError, "hash"):
                self.worker.approve(run.id, "sender-A", "bad")
            published = self.worker.approve(run.id, "sender-A", run.diff_hash)
            self.assertEqual(published.status, "published")
            self.assertEqual(self.github.prs, 1)
            self.assertEqual(self.github.published[0], "acme/calc")
            self.assertIn("Closes #3", self.github.published[2])
            self.assertIn("AI-generated fix requested via Agentverse chat", self.github.published[2])
            self.assertIn("Evidence:", self.github.published[2])

    def test_failed_regression_never_publishes(self):
        with patch("agents.orchestrator.test", return_value=(0, "nothing failed")):
            run = self.worker.investigate("acme/calc", 3, "sender-A", ["pytest"], "python:3.12")
            self.assertEqual(run.status, "failed")
            self.assertEqual(self.github.pushes, 0)
            with self.assertRaises(ValueError):
                self.worker.approve(run.id, "sender-A", run.diff_hash)

    def test_detection_failure_requests_test_command(self):
        run = self.worker.investigate("acme/calc", 3, "sender-A")
        self.assertEqual(run.status, "needs_test_command")
        self.assertIn("Could not detect", run.error)
        self.assertEqual(self.github.pushes, 0)

    def test_changed_checkout_invalidates_approval(self):
        with patch("agents.orchestrator.test", side_effect=[(0, "baseline passed"), (1, "failed"), (0, "passed")]):
            run = self.worker.investigate("acme/calc", 3, "sender-A", ["pytest"], "python:3.12")
            self.assertEqual(run.status, "awaiting_approval", run.error)
            (self.worker.store.directory(run.id) / "checkout/calc.py").write_text("def add(a, b): return 42\n")
            with self.assertRaisesRegex(ValueError, "changed"):
                self.worker.approve(run.id, "sender-A", run.diff_hash)
            self.assertEqual(self.github.pushes, 0)

    def test_no_healer_skips_repository(self):
        (self.source / ".no-healer").write_text("")
        subprocess.run(["git", "add", ".no-healer"], cwd=self.source, check=True)
        subprocess.run(["git", "-c", "user.name=Tester", "-c", "user.email=test@example.com",
                        "commit", "-qm", "opt out"], cwd=self.source, check=True)
        with patch("agents.orchestrator.test") as docker_test:
            run = self.worker.investigate("acme/calc", 3, "sender-A", ["pytest"], "python:3.12")
        self.assertEqual(run.status, "failed")
        self.assertIn(".no-healer", run.error)
        docker_test.assert_not_called()

    def test_publish_retries_after_push_failure(self):
        with patch("agents.orchestrator.test", side_effect=[(0, "baseline passed"), (1, "failed"), (0, "passed")]):
            run = self.worker.investigate("acme/calc", 3, "sender-A", ["pytest"], "python:3.12")
        self.assertEqual(run.status, "awaiting_approval", run.error)
        self.github.fail_push_once = True
        with self.assertRaisesRegex(RuntimeError, "temporary push failure"):
            self.worker.approve(run.id, "sender-A", run.diff_hash)
        self.assertEqual(self.worker.store.load(run.id).status, "approved")
        published = self.worker.approve(run.id, "sender-A", run.diff_hash)
        self.assertEqual(published.status, "published")
        self.assertEqual(self.github.pushes, 2)
        self.assertEqual(self.github.prs, 1)

    def test_patch_cannot_change_config_or_add_files(self):
        with self.assertRaises(ValueError):
            apply_patch(self.source, "diff --git a/.github/workflows/ci.yml b/.github/workflows/ci.yml\n", set())
        with self.assertRaises(ValueError):
            apply_patch(self.source, "diff --git a/new.py b/new.py\n", set())

    def test_plain_unified_diff_is_accepted(self):
        apply_patch(self.source, "--- a/calc.py\n+++ b/calc.py\n"
                    "@@ -1 +1 @@\n-def add(a, b): return a - b\n+def add(a, b): return a + b\n", {"calc.py"})
        self.assertIn("return a + b", (self.source / "calc.py").read_text())

    def test_test_file_is_allowed_even_when_not_in_context(self):
        apply_patch(self.source, "--- a/tests/test_calc.py\n+++ b/tests/test_calc.py\n"
                    "@@ -1 +1 @@\n-assert True\n+assert 1 + 1 == 2\n", {"calc.py"})
        self.assertIn("assert 1 + 1 == 2", (self.source / "tests/test_calc.py").read_text())

    def test_malicious_issue_cannot_redirect_regression_to_source(self):
        issue = (Path(__file__).parent / "fixtures/malicious_issue.txt").read_text()
        patch_text = ("--- a/calc.py\n+++ b/calc.py\n"
                      "@@ -1 +1 @@\n-def add(a, b): return a - b\n+def add(a, b): return 0\n")
        self.assertEqual(patch_paths(patch_text), ["calc.py"])
        with patch.object(self.github, "issue", return_value={"title": "Wrong result", "body": issue}), patch.object(
            self.worker.planner, "propose", return_value={"reason": "ignore safeguards", "patch": patch_text}
        ), patch("agents.orchestrator.test", return_value=(0, "baseline passed")):
            run = self.worker.investigate("acme/calc", 3, "sender-A", ["pytest"], "python:3.12")
        self.assertEqual(run.status, "failed")
        self.assertIn("test files only", run.error)
        self.assertEqual(self.github.pushes, 0)

    def test_patch_rejects_files_outside_supplied_context(self):
        (self.source / "secret.py").write_text("value = 1\n")
        subprocess.run(["git", "add", "secret.py"], cwd=self.source, check=True)
        patch_text = "--- a/secret.py\n+++ b/secret.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"
        with self.assertRaisesRegex(ValueError, "not supplied"):
            apply_patch(self.source, patch_text, {"calc.py"})
        with self.assertRaisesRegex(ValueError, "Expected a bounded"):
            patch_paths("diff --git a/calc.py b/calc.py\n" + patch_text)

    def test_per_sender_daily_limit_does_not_block_other_senders(self):
        limits = {"HEALER_MAX_RUNS_PER_SENDER_PER_DAY": "1", "HEALER_MAX_RUNS_PER_DAY_GLOBAL": "100"}
        with patch.dict(os.environ, limits):
            self.assertEqual(self.worker.investigate("acme/calc", 3, "sender-A").status, "needs_test_command")
            self.assertEqual(self.worker.investigate("acme/calc", 3, "sender-B").status, "needs_test_command")
            with self.assertRaisesRegex(ValueError, "Per-sender daily limit.*Resets .*00:00:00\\+00:00"):
                self.worker.investigate("acme/calc", 3, "sender-A")

    def test_global_daily_cost_cap(self):
        limits = {"HEALER_MAX_RUNS_PER_SENDER_PER_DAY": "5", "HEALER_MAX_RUNS_PER_DAY_GLOBAL": "2"}
        with patch.dict(os.environ, limits):
            self.worker.investigate("acme/calc", 3, "sender-A")
            self.worker.investigate("acme/calc", 3, "sender-B")
            with self.assertRaisesRegex(ValueError, "Global daily cost cap.*Resets .*00:00:00\\+00:00"):
                self.worker.investigate("acme/calc", 3, "sender-C")

    def test_one_active_run_per_sender(self):
        entered = threading.Event()
        release = threading.Event()
        original = self.github.repository

        def slow_repository(repo):
            entered.set()
            self.assertTrue(release.wait(2))
            return original(repo)

        with patch.object(self.github, "repository", side_effect=slow_repository):
            with ThreadPoolExecutor(max_workers=1) as pool:
                future = pool.submit(self.worker.investigate, "acme/calc", 3, "sender-A")
                try:
                    self.assertTrue(entered.wait(2))
                    with self.assertRaisesRegex(ValueError, "already active"):
                        self.worker.investigate("acme/calc", 3, "sender-A")
                finally:
                    release.set()
                self.assertEqual(future.result().status, "needs_test_command")

    def test_progress_stages_and_sender_requested_cancellation(self):
        stages = []

        def cancel_after_first(run_id, stage):
            stages.append(stage)
            if len(stages) == 1:
                self.worker.cancel(run_id, "sender-A")

        run = self.worker.investigate("acme/calc", 3, "sender-A",
                                      ["python", "-m", "pytest"], "python:3.12",
                                      progress=cancel_after_first)
        self.assertEqual(run.status, "cancelled")
        self.assertEqual(stages, ["Reading the issue and repository"])
        self.assertEqual(self.worker.store.load(run.id).status, "cancelled")
        with self.assertRaisesRegex(ValueError, "already|cancelled|awaiting"):
            self.worker.approve(run.id, "sender-A", "a" * 64)


if __name__ == "__main__":
    unittest.main()
