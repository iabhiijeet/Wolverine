"""Repository boundary and safe, bounded patch application."""
import hashlib
import os
import re
import subprocess
from pathlib import Path


def validate_repo(repo: str):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Invalid GitHub repository name")


def redact(text: str) -> str:
    text = re.sub(r"(?i)(?:gh[pousr]_[A-Za-z0-9_]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,})", "[REDACTED]", text)
    for key in ("HEALER_BOT_GITHUB_TOKEN", "GITHUB_TOKEN", "ASI_ONE_API_KEY", "AGENT_SEED_PHRASE"):
        secret = os.getenv(key, "")
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


def command(args: list[str], cwd: Path | None = None, timeout: int = 120,
            env: dict | None = None) -> str:
    result = subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True,
                            timeout=timeout, check=False)
    if result.returncode:
        raise RuntimeError(f"Command failed ({result.returncode}): {redact((result.stdout + result.stderr)[-3000:])}")
    return redact(result.stdout)


def git(repo: Path, *args: str) -> str:
    # Some mounted workspaces map checkout ownership to root. Trust only this
    # agent-created checkout for the current command, never globally.
    return command(["git", "-c", f"safe.directory={repo.resolve()}", *args], cwd=repo)


def is_test_file(name: str) -> bool:
    path = Path(name)
    return (any(part.lower() in {"test", "tests", "__tests__", "spec", "specs"}
                for part in path.parts[:-1]) or
            path.name.lower().startswith("test_") or
            path.name.lower().endswith("_test.py") or
            bool(re.search(r"\.(?:test|spec)\.[^.]+$", path.name, re.I)))


def patch_paths(patch: str) -> list[str]:
    """Read the file pairs Git will apply, with or without diff --git headers."""
    if not patch or len(patch.encode()) > 100_000 or "\x00" in patch:
        raise ValueError("Patch is empty or too large")
    pairs = re.findall(r"^--- a/([^\r\n]+)\r?\n\+\+\+ b/([^\r\n]+)\r?$", patch, re.M)
    headers = re.findall(r"^diff --git a/([^\r\n]+) b/([^\r\n]+)\r?$", patch, re.M)
    if (not pairs or len(pairs) > 12 or len(headers) != patch.count("diff --git ") or
            (headers and headers != pairs)):
        raise ValueError("Expected a bounded git unified diff")
    if any(before != after for before, after in pairs):
        raise ValueError("Patch cannot rename files")
    return [before for before, _ in pairs]


def apply_patch(repo: Path, patch: str, allowed_files: set[str]):
    paths = patch_paths(patch)
    tracked = set(git(repo, "ls-files", "-z").split("\x00"))
    for before in paths:
        if before not in tracked:
            raise ValueError("Only changes to existing tracked files are supported")
        path = Path(before)
        if path.is_absolute() or ".." in path.parts or any(p in {".git", ".github"} for p in path.parts):
            raise ValueError("Protected patch path")
        if (repo / path).is_symlink():
            raise ValueError("Symlink patch path")
        if before not in allowed_files and not is_test_file(before):
            raise ValueError("Patch path was not supplied to the model and is not a test file")
    if re.search(r"^(?:new file mode|deleted file mode|old mode|new mode|rename (?:from|to)|copy (?:from|to)|GIT binary patch)", patch, re.M):
        raise ValueError("File operations and binary patches are not supported")
    for args in (["git", "-c", f"safe.directory={repo.resolve()}", "apply", "--check", "-"],
                 ["git", "-c", f"safe.directory={repo.resolve()}", "apply", "-"]):
        result = subprocess.run(args, cwd=repo, input=patch, text=True,
                                capture_output=True, timeout=20)
        if result.returncode:
            raise ValueError(f"Patch rejected: {redact(result.stderr)[:500]}")


def diff_hash(repo: Path) -> str:
    return hashlib.sha256(git(repo, "diff", "HEAD", "--binary").encode()).hexdigest()
