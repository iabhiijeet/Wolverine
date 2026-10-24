"""Choose a bounded test plan from repository manifests and CI hints."""
import hashlib
import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath


class DetectionError(ValueError):
    pass


@dataclass(frozen=True)
class TestPlan:
    kind: str
    image: str
    argv: list[str]
    cache_key: str
    has_requirements: bool = False
    has_pyproject: bool = False
    has_package_lock: bool = False


def parse_test_command(command: str) -> list[str]:
    try:
        argv = shlex.split(command)
    except ValueError as exc:
        raise DetectionError("Invalid test command quoting") from exc
    return validate_test_argv(argv)


def validate_test_argv(argv: list[str], repo: Path | None = None) -> list[str]:
    if (not isinstance(argv, list) or not argv or len(argv) > 20 or
            any(not isinstance(part, str) or not part or len(part) > 300 for part in argv)):
        raise DetectionError("Test command must contain 1-20 short arguments")
    if any(re.search(r"[;&|`$<>\n\r]", part) for part in argv):
        raise DetectionError("Test command must not contain shell operators")
    executable = PurePosixPath(argv[0].replace("\\", "/")).name.lower()
    if executable in {"sh", "bash", "dash", "zsh", "cmd", "cmd.exe", "powershell", "pwsh"}:
        raise DetectionError("Test command must not invoke a shell")
    if any(part in {"-c", "--command", "-e", "--eval"} for part in argv[1:]):
        raise DetectionError("Test command must run a test file or module, not inline code")
    for part in argv:
        value = part.split("=", 1)[1] if part.startswith("-") and "=" in part else part
        if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", value):
            raise DetectionError("Test command cannot reference a URL")
        windows_path = PureWindowsPath(value)
        posix_path = PurePosixPath(value.replace("\\", "/"))
        if windows_path.is_absolute() or windows_path.drive or posix_path.is_absolute() or value.startswith("~"):
            raise DetectionError("Test command path must stay inside the repository")
        if repo is not None and ("/" in value or "\\" in value or ".." in posix_path.parts):
            resolved = (Path(repo).resolve() / str(posix_path)).resolve()
            if not resolved.is_relative_to(Path(repo).resolve()):
                raise DetectionError("Test command path must stay inside the repository")
    if repo is not None and argv[0] == "npm" and len(argv) >= 2:
        script_name = "test" if argv[1] == "test" else argv[2] if len(argv) >= 3 and argv[1] == "run" else None
        package = Path(repo) / "package.json"
        if script_name and package.is_file() and package.stat().st_size <= 1_000_000:
            try:
                script = json.loads(package.read_text()).get("scripts", {}).get(script_name, "")
            except (ValueError, TypeError):
                raise DetectionError("Invalid package.json test script") from None
            if isinstance(script, str) and re.search(r"[;&|`$<>\n\r]", script):
                raise DetectionError("package.json test script contains shell operators")
    return argv


def _workflow_hint(repo: Path, kind: str) -> list[str] | None:
    workflows = repo / ".github" / "workflows"
    if not workflows.is_dir():
        return None
    for path in sorted((*workflows.glob("*.yml"), *workflows.glob("*.yaml"))):
        if path.is_symlink() or path.stat().st_size > 64_000:
            continue
        lines = path.read_text(errors="replace").splitlines()
        for index, line in enumerate(lines):
            match = re.match(r"\s*(?:-\s*)?run:\s*(.+?)\s*$", line)
            if not match:
                continue
            candidates = [match[1]]
            if match[1] in {"|", ">", "|-", ">-"}:
                candidates = []
                indent = len(line) - len(line.lstrip())
                for following in lines[index + 1:]:
                    if not following.strip():
                        continue
                    if len(following) - len(following.lstrip()) <= indent:
                        break
                    candidates.append(following.strip())
            for candidate in candidates:
                try:
                    argv = parse_test_command(candidate.strip("'\""))
                except DetectionError:
                    continue
                if kind == "python" and (argv[0] == "pytest" or
                                          argv[:3] == ["python", "-m", "pytest"] or
                                          argv[:3] == ["python", "-m", "unittest"]):
                    return argv
                if kind == "node" and argv[:2] == ["npm", "test"]:
                    return argv
    return None


def detect(repo: Path, repo_name: str = "", test_override: list[str] | None = None,
           image_override: str | None = None) -> TestPlan:
    repo = Path(repo)
    pyproject = repo / "pyproject.toml"
    requirements = repo / "requirements.txt"
    package = repo / "package.json"
    node_test = False
    if package.is_file() and package.stat().st_size <= 1_000_000:
        try:
            script = json.loads(package.read_text())["scripts"]["test"]
            node_test = isinstance(script, str) and bool(script.strip()) and "no test specified" not in script.lower()
        except (KeyError, ValueError, TypeError):
            pass
    override = validate_test_argv(test_override, repo) if test_override else None
    if override:
        if override[0] in {"python", "python3", "pytest"}:
            kind = "python"
        elif override[0] in {"npm", "node", "npx"}:
            kind = "node"
        elif pyproject.is_file() or requirements.is_file():
            kind = "python"
        elif node_test:
            kind = "node"
        else:
            raise DetectionError("Could not detect a Python or Node test environment")
    elif pyproject.is_file() or requirements.is_file():
        kind = "python"
    elif node_test:
        kind = "node"
    else:
        raise DetectionError("Could not detect a test command")

    if kind == "python":
        default_argv = ["python", "-m", "pytest"]
        lock_names = ("uv.lock", "poetry.lock", "Pipfile.lock", "requirements.txt")
        manifest = pyproject if pyproject.is_file() else requirements
        image = "python:3.12-slim"
    else:
        default_argv = ["npm", "test"]
        lock_names = ("package-lock.json", "npm-shrinkwrap.json")
        manifest = package
        image = "node:20-slim"
    argv = override or _workflow_hint(repo, kind) or default_argv
    validate_test_argv(argv, repo)

    lock = next((repo / name for name in lock_names if (repo / name).is_file()), manifest)
    digest = hashlib.sha256()
    digest.update(repo_name.encode())
    digest.update(manifest.read_bytes() if manifest.is_file() else b"")
    digest.update(lock.read_bytes() if lock.is_file() else " ".join(argv).encode())
    cache_key = f"healer-deps-{kind}-{digest.hexdigest()[:32]}"
    return TestPlan(kind, image_override or image, argv, cache_key,
                    requirements.is_file(), pyproject.is_file(),
                    any((repo / name).is_file() for name in lock_names) if kind == "node" else False)
