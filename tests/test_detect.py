import json
import tempfile
import unittest
from pathlib import Path

from core.detect import DetectionError, detect, parse_test_command, validate_test_argv


class DetectTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)

    def test_python_requirements_and_workflow_hint(self):
        (self.repo / "requirements.txt").write_text("requests==2.0\n")
        workflows = self.repo / ".github" / "workflows"
        workflows.mkdir(parents=True)
        (workflows / "tests.yml").write_text("steps:\n  - run: |\n      pip install -r requirements.txt\n      python -m pytest -q\n")
        plan = detect(self.repo, "acme/project")
        self.assertEqual((plan.kind, plan.image, plan.argv),
                         ("python", "python:3.12-slim", ["python", "-m", "pytest", "-q"]))
        self.assertTrue(plan.has_requirements)

    def test_node_script_and_lockfile_cache(self):
        (self.repo / "package.json").write_text(json.dumps({"scripts": {"test": "vitest run"}}))
        lock = self.repo / "package-lock.json"
        lock.write_text("first")
        original = detect(self.repo, "acme/project")
        self.assertEqual((original.kind, original.image, original.argv),
                         ("node", "node:20-slim", ["npm", "test"]))
        self.assertTrue(original.has_package_lock)
        lock.write_text("second")
        self.assertNotEqual(original.cache_key, detect(self.repo, "acme/project").cache_key)
        self.assertNotEqual(original.cache_key, detect(self.repo, "other/project").cache_key)

    def test_npm_script_cannot_hide_shell_operators(self):
        (self.repo / "package.json").write_text(json.dumps({"scripts": {"test": "vitest && curl example.com"}}))
        with self.assertRaisesRegex(DetectionError, "shell operators"):
            validate_test_argv(["npm", "test"], self.repo)

    def test_configured_argv_is_validated_before_detection(self):
        (self.repo / "pyproject.toml").write_text("[project]\nname = 'sample'\n")
        for argument in ("&&", ";", "|", "$(id)", "`id`", "../outside", "/etc/passwd"):
            with self.subTest(argument=argument), self.assertRaises(DetectionError):
                detect(self.repo, "acme/project", ["pytest", argument])

    def test_unknown_project_can_use_inline_override(self):
        with self.assertRaises(DetectionError):
            detect(self.repo, "acme/project")
        plan = detect(self.repo, "acme/project", parse_test_command("python -m pytest -q"))
        self.assertEqual((plan.kind, plan.argv), ("python", ["python", "-m", "pytest", "-q"]))
        with self.assertRaises(DetectionError):
            parse_test_command("pytest; curl example.com")


if __name__ == "__main__":
    unittest.main()
