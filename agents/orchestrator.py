"""Issue -> failing regression -> fix -> passing tests -> approval -> PR."""
import hashlib
import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

from filelock import FileLock, Timeout as FileLockTimeout

from core.github import GitHub
from core.detect import DetectionError, detect
from core.llm import PatchPlanner
from core.models import Run
from core.sandbox import setup, test
from core.security import apply_patch, diff_hash, git, is_test_file, patch_paths, redact, validate_repo
from core.state import Store


class RunCancelled(Exception):
    pass


@contextmanager
def locked(directory: Path):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with FileLock(str(directory / ".lock")):
        yield


def context_files(repo: Path, issue: str) -> dict[str, str]:
    """Bound context to tracked source/tests. Never read .env or arbitrary paths into the LLM."""
    paths = git(repo, "ls-files", "-z").split("\x00")
    words = set(re.findall(r"[a-zA-Z][a-zA-Z0-9_]{3,}", issue.lower()))
    extensions = {".py", ".js", ".ts", ".tsx", ".go", ".rs", ".java"}
    choices = []
    for name in paths:
        p = Path(name)
        if (p.suffix not in extensions or p.name.startswith(".") or
                any(part.startswith(".") for part in p.parts) or (repo / p).is_symlink()):
            continue
        score = sum(w in name.lower() for w in words)
        choices.append((score, name))
    choices.sort(key=lambda x: (-x[0], x[1]))
    selected = {}
    for _, name in choices[:40]:
        path = repo / name
        if path.stat().st_size <= 12000:
            selected[name] = path.read_text(errors="replace")
        if len(selected) >= 12 or sum(map(len, selected.values())) > 45000:
            break
    if not selected:
        raise ValueError("No small, supported source files found; ask a human to narrow the issue")
    return selected


class Orchestrator:
    def __init__(self, store: Store, github: GitHub | None = None, planner: PatchPlanner | None = None):
        self.store = store
        self.github = github or GitHub.from_env()
        self.planner = planner or PatchPlanner()

    def investigate(self, repo: str, issue: int, requester: str,
                    test_command: list[str] | None = None, image: str | None = None,
                    progress: Callable[[str, str], None] | None = None) -> Run:
        if not requester:
            raise ValueError("Requester is required")
        sender_hash = hashlib.sha256(requester.encode()).hexdigest()
        sender_lock = FileLock(str(self.store.root / f".sender-{sender_hash}.lock"))
        try:
            acquired = sender_lock.acquire(timeout=0)
        except FileLockTimeout as exc:
            raise ValueError("One investigation is already active for this sender") from exc
        with acquired:
            return self._investigate(repo, issue, requester, test_command, image, progress)

    def _investigate(self, repo: str, issue: int, requester: str,
                     test_command: list[str] | None, image: str | None,
                     progress: Callable[[str, str], None] | None = None) -> Run:
        validate_repo(repo)
        if issue <= 0 or not requester:
            raise ValueError("Issue and requester are required")
        if test_command is None:
            configured = os.getenv("HEALER_TEST_ARGV", "")
            test_command = json.loads(configured) if configured else None
        if image is None:
            image = os.getenv("HEALER_DOCKER_IMAGE", "")
        run = Run.new(repo, issue, requester, test_command or [], image or "")
        try:
            sender_limit = int(os.getenv("HEALER_MAX_RUNS_PER_SENDER_PER_DAY", "5"))
            global_limit = int(os.getenv("HEALER_MAX_RUNS_PER_DAY_GLOBAL", "100"))
        except ValueError as exc:
            raise ValueError("Daily run limits must be positive integers") from exc
        self.store.admit(run, sender_limit, global_limit)
        directory = self.store.directory(run.id)
        def stage(message: str):
            if (directory / ".cancel").exists():
                raise RunCancelled("Run cancelled by requester")
            if progress:
                progress(run.id, message)

        with locked(directory):
            try:
                stage("Reading the issue and repository")
                repository = self.github.repository(repo)
                details = self.github.issue(repo, issue)
                description = (details["title"] + "\n" + (details.get("body") or ""))[:12000]
                run.add("github:issue", "reported", redact(description))
                branch = repository["default_branch"]
                checkout = directory / "checkout"
                self.github.clone(repo, checkout)
                base_sha = self.github.branch_sha(repo, branch)
                git(checkout, "checkout", "--detach", base_sha)
                if (checkout / ".no-healer").exists():
                    raise ValueError("Repository opted out with .no-healer")
                plan = detect(checkout, repo, test_command, image)
                run.test_command = plan.argv
                run.docker_image = plan.image
                run.base_sha = base_sha
                (directory / "base_branch").write_text(branch)
                files = context_files(checkout, description)
                stage("Installing dependencies")
                setup_code, setup_output = setup(checkout, plan)
                if setup_code:
                    raise ValueError(f"Dependency setup failed (exit {setup_code}): {setup_output}")
                clean_hash = diff_hash(checkout)
                stage("Running baseline tests")
                clean_code, clean_output = test(checkout, plan.image, plan.argv, plan=plan)
                if diff_hash(checkout) != clean_hash:
                    raise ValueError("Baseline tests modified tracked files")
                if git(checkout, "rev-parse", "HEAD").strip() != base_sha:
                    raise ValueError("Baseline tests changed checkout history")
                run.add("tool:baseline", "observed", f"exit={clean_code}\n{clean_output}")
                if clean_code:
                    raise ValueError("Baseline tests do not pass; cannot attribute a regression to this issue")
                # A generated regression is required: failure must be observed, not inferred from an issue.
                regression = self.planner.propose(
                    "Add a minimal regression test that fails for the issue. Change test files only.",
                    description, files)
                if not all(is_test_file(path) for path in patch_paths(regression["patch"])):
                    raise ValueError("Regression patch must modify test files only")
                apply_patch(checkout, regression["patch"], set(files))
                before_tests = diff_hash(checkout)
                stage("Checking the regression test")
                code, output = test(checkout, plan.image, plan.argv, plan=plan)
                if diff_hash(checkout) != before_tests:
                    raise ValueError("Tests modified tracked files")
                if git(checkout, "rev-parse", "HEAD").strip() != base_sha:
                    raise ValueError("Tests changed checkout history")
                run.add("tool:regression", "observed", f"exit={code}\n{output}")
                self.store.save(run)
                if code == 0 or code == 124 or code == 125:
                    raise ValueError("Regression did not produce a usable failing test")
                fix_files = context_files(checkout, description)
                stage("Preparing a fix")
                fix = self.planner.propose(
                    "Fix the defect without changing the regression test. Cite observed evidence e3 in reason.",
                    description, fix_files, f"e3: {output}")
                apply_patch(checkout, fix["patch"], set(fix_files))
                if not re.search(r"\be3\b", fix["reason"]):
                    raise ValueError("Root-cause explanation must cite observed evidence e3")
                before_tests = diff_hash(checkout)
                stage("Verifying the fix")
                code, output = test(checkout, plan.image, plan.argv, plan=plan)
                if diff_hash(checkout) != before_tests:
                    raise ValueError("Tests modified tracked files")
                if git(checkout, "rev-parse", "HEAD").strip() != base_sha:
                    raise ValueError("Tests changed checkout history")
                run.add("tool:verification", "observed", f"exit={code}\n{output}")
                if code:
                    raise ValueError("Verification failed; no PR will be created")
                git(checkout, "diff", "--check")
                run.summary = redact(fix["reason"][:3000])
                run.diff_hash = diff_hash(checkout)
                stage("Finishing the proposal")
                run.status = "awaiting_approval"
            except RunCancelled as exc:
                run.status = "cancelled"
                run.error = str(exc)
            except DetectionError as exc:
                run.status = "needs_test_command"
                run.error = redact(str(exc))[:1000]
            except Exception as exc:
                run.status = "failed"
                run.error = redact(str(exc))[:1000]
            if (directory / ".cancel").exists():
                run.status = "cancelled"
                run.error = "Run cancelled by requester"
            self.store.save(run)
        return run

    def cancel(self, run_id: str, actor: str) -> Run:
        run = self.store.load_for_sender(run_id, actor)
        if run.status in {"published", "approved"}:
            raise ValueError("This run has already been approved or published")
        directory = self.store.directory(run_id)
        (directory / ".cancel").touch()
        if run.status == "investigating":
            return run
        with locked(directory):
            run = self.store.load_for_sender(run_id, actor)
            if run.status in {"published", "approved"}:
                raise ValueError("This run has already been approved or published")
            run.status = "cancelled"
            run.error = "Run cancelled by requester"
            self.store.save(run)
        return run

    def approve(self, run_id: str, actor: str, expected_hash: str) -> Run:
        directory = self.store.directory(run_id)
        with locked(directory):
            run = self.store.load(run_id)
            if (directory / ".cancel").exists():
                raise ValueError("Run was cancelled")
            if run.status not in {"awaiting_approval", "approved"}:
                raise ValueError("Run is not awaiting approval")
            if actor != run.requester or expected_hash != run.diff_hash:
                raise ValueError("Approval identity or diff hash does not match")
            validate_repo(run.repo)
            self.github.repository(run.repo)
            checkout = directory / "checkout"
            if run.head_sha:
                if git(checkout, "rev-parse", "HEAD").strip() != run.head_sha or git(checkout, "diff", "HEAD", "--"):
                    raise ValueError("Committed checkout changed since approval")
            elif diff_hash(checkout) != run.diff_hash or git(checkout, "rev-parse", "HEAD").strip() != run.base_sha:
                raise ValueError("Checkout changed since verification")
            if run.status == "awaiting_approval":
                run.approved_by = actor
                run.status = "approved"
                self.store.save(run)
            # Delivery is retryable after failure; do not repeat a completed PR.
            branch = f"healer/issue-{run.issue}-{run.id[:12]}"
            base = (directory / "base_branch").read_text().strip()
            if self.github.branch_sha(run.repo, base) != run.base_sha:
                raise ValueError("Default branch moved; rerun investigation")
            fork = self.github.ensure_fork(run.repo, base)
            if not run.head_sha:
                git(checkout, "config", "user.name", "Self-Healing Agent")
                git(checkout, "config", "user.email", "self-healing-agent@users.noreply.github.com")
                git(checkout, "add", "-u")
                git(checkout, "commit", "-m", f"fix: resolve issue #{run.issue}")
                run.head_sha = git(checkout, "rev-parse", "HEAD").strip()
                self.store.save(run)
            self.github.push(checkout, fork, branch)
            existing = self.github.existing_pr(run.repo, branch)
            if existing:
                run.pr_url = existing
                run.status = "published"
                self.store.save(run)
                return run
            report = (f"Closes #{run.issue}\n\n"
                      "AI-generated fix requested via Agentverse chat.\n\n"
                      f"{run.summary}\n\n"
                      f"Verification: regression failed before the fix and configured tests passed after.\n"
                      f"Approved by {actor}; diff SHA-256: `{run.diff_hash}`.\n\nEvidence:\n" +
                      "\n".join(f"- {e.id} ({e.trust}, {e.source}): {e.content[:300].replace(chr(10), ' ')}"
                                for e in run.evidence))
            run.pr_url = self.github.pr(run.repo, f"Fix #{run.issue}", report, branch, base)
            run.status = "published"
            self.store.save(run)
            return run
