"""Install dependencies with network access, then run tests without network or secrets."""
import os
import re
import shutil
import subprocess
from pathlib import Path
from threading import Semaphore
from uuid import uuid4

from filelock import FileLock

from core.detect import TestPlan, validate_test_argv
from core.security import redact


_max_concurrent_runs = int(os.getenv("HEALER_MAX_CONCURRENT_RUNS", "2"))
if _max_concurrent_runs < 1:
    raise ValueError("HEALER_MAX_CONCURRENT_RUNS must be a positive integer")
_docker_slots = Semaphore(_max_concurrent_runs)


class ContainerCleanupError(RuntimeError):
    pass


def _valid_image(image: str):
    if not image or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._/:@-" for c in image):
        raise ValueError("Invalid Docker image")


def _checkout_mounts(repo: Path, readonly: bool) -> list[str]:
    volume = os.getenv("HEALER_STATE_VOLUME", "")
    if volume:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", volume):
            raise ValueError("Invalid HEALER_STATE_VOLUME")
        state_root = Path(os.getenv("HEALER_STATE_DIR", ".healer")).resolve()
        relative = repo.resolve().relative_to(state_root)
        if len(relative.parts) != 2 or relative.parts[1] != "checkout":
            raise ValueError("Checkout must be inside HEALER_STATE_DIR")
        subpath = relative.as_posix()
        checkout = f"type=volume,source={volume},target=/workspace,volume-subpath={subpath}"
        return ["--mount", checkout + (",readonly" if readonly else ""),
                *([] if readonly else ["--mount", f"type=volume,source={volume},target=/workspace/.git,volume-subpath={subpath}/.git,readonly"])]
    return ["-v", f"{repo.resolve()}:/workspace:{'ro' if readonly else 'rw'}",
            *([] if readonly else ["-v", f"{(repo / '.git').resolve()}:/workspace/.git:ro"])]


def _docker_command(repo: Path, image: str, network: str, readonly_checkout: bool) -> tuple[list[str], str]:
    _valid_image(image)
    name = "healer-" + uuid4().hex
    cmd = ["docker", "run", "--rm", "--name", name, "--network", network,
           "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
           "--pids-limit", "128", "--memory", "1g", "--cpus", "1",
           "--read-only", "--tmpfs", "/tmp:rw,nosuid,size=128m", "-w", "/workspace"]
    if not readonly_checkout and hasattr(os, "getuid") and hasattr(os, "getgid"):
        cmd.extend(["--user", f"{os.getuid()}:{os.getgid()}"])
    cmd.extend(_checkout_mounts(repo, readonly_checkout))
    return cmd, name


def _execute(cmd: list[str], name: str, timeout: int) -> tuple[int, str]:
    with _docker_slots:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return result.returncode, redact((result.stdout + result.stderr)[-12000:])
        except subprocess.TimeoutExpired:
            removed = subprocess.run(["docker", "rm", "-f", name], capture_output=True, timeout=15)
            if removed.returncode:
                raise ContainerCleanupError("Timed-out container could not be stopped; cache is invalid")
            return 124, "Container timed out"


def _cache_directory(repo: Path, plan: TestPlan) -> Path:
    if not re.fullmatch(r"healer-deps-(?:python|node)-[0-9a-f]{32}", plan.cache_key):
        raise ValueError("Invalid dependency cache key")
    state_root = Path(os.getenv("HEALER_STATE_DIR", str(repo.resolve().parent.parent))).resolve()
    cache_root = state_root / "dependency-cache"
    cache_root.mkdir(parents=True, exist_ok=True)
    cache = cache_root / plan.cache_key
    if cache.is_symlink() or cache.resolve().parent != cache_root.resolve():
        raise ValueError("Dependency cache path escapes the state directory")
    return cache


def _cache_mount(repo: Path, plan: TestPlan, target: str, readonly: bool,
                 node_modules: bool = False) -> list[str]:
    cache = _cache_directory(repo, plan)
    suffix = "/node_modules" if node_modules else ""
    volume = os.getenv("HEALER_STATE_VOLUME", "")
    if volume:
        subpath = f"dependency-cache/{plan.cache_key}{suffix}"
        mount = f"type=volume,source={volume},target={target},volume-subpath={subpath}"
        return ["--mount", mount + (",readonly" if readonly else "")]
    return ["-v", f"{cache}{suffix}:{target}:{'ro' if readonly else 'rw'}"]


def _invalidate_cache(cache: Path):
    if cache.is_symlink() or cache.resolve().parent != cache.parent.resolve():
        raise ValueError("Dependency cache path escapes its directory")
    if cache.exists():
        shutil.rmtree(cache)


def setup(repo: Path, plan: TestPlan, timeout: int = 300) -> tuple[int, str]:
    """Populate a lockfile-keyed Docker volume once; never forward host credentials."""
    cache = _cache_directory(repo, plan)
    lock = cache.parent / f".{plan.cache_key}.lock"
    invalid = cache.parent / f".{plan.cache_key}.invalid"
    with FileLock(str(lock)):
        if invalid.exists():
            raise RuntimeError("Dependency cache is invalid after an incomplete setup cleanup")
        cache.mkdir(mode=0o755, exist_ok=True)
        uid = os.getuid() if hasattr(os, "getuid") else 65532
        gid = os.getgid() if hasattr(os, "getgid") else 65532
        if uid == 0:
            uid = gid = 65532
            os.chown(cache, uid, gid)
        cache.chmod(0o755)
        cmd, name = _docker_command(repo, plan.image, "bridge", True)
        cmd.extend(["--user", f"{uid}:{gid}", *_cache_mount(repo, plan, "/deps", False),
                    "-e", "HOME=/tmp"])
        if plan.kind == "python":
            target = ("-r /workspace/requirements.txt" if plan.has_requirements else
                      "/workspace" if plan.has_pyproject else "")
            script = ("if [ ! -f /deps/.ready ]; then "
                      f"python -m pip install --no-cache-dir --target /deps pytest {target} "
                      "&& touch /deps/.ready; fi")
        elif plan.kind == "node":
            if (repo / "package.json").is_file():
                script = ("if [ ! -f /deps/.ready ]; then "
                          "cp /workspace/package.json /deps/package.json && "
                          "if [ -f /workspace/package-lock.json ]; then cp /workspace/package-lock.json /deps/; fi && "
                          "if [ -f /workspace/npm-shrinkwrap.json ]; then cp /workspace/npm-shrinkwrap.json /deps/; fi && "
                          "cd /deps && "
                          "if [ -f package-lock.json ] || [ -f npm-shrinkwrap.json ]; then "
                          "npm ci --cache /tmp/npm-cache; else "
                          "npm install --cache /tmp/npm-cache; fi && "
                          "touch /deps/.ready; fi")
            else:
                script = "mkdir -p /deps/node_modules && touch /deps/.ready"
        else:
            raise ValueError("Unsupported test environment")
        cmd.extend([plan.image, "sh", "-c", script])
        try:
            result = _execute(cmd, name, timeout)
        except Exception as exc:
            invalid.touch()
            _invalidate_cache(cache)
            if not isinstance(exc, ContainerCleanupError):
                invalid.unlink()
            raise
        if result[0]:
            invalid.touch()
            _invalidate_cache(cache)
            invalid.unlink()
        return result


def test(repo: Path, image: str, argv: list[str], timeout: int = 180,
         plan: TestPlan | None = None) -> tuple[int, str]:
    argv = validate_test_argv(argv, repo)
    cmd, name = _docker_command(repo, image, "none", False)
    cmd.extend(["-e", "HOME=/tmp"])
    if plan:
        if plan.kind == "python":
            cmd.extend([*_cache_mount(repo, plan, "/deps", True),
                        "-e", "PYTHONPATH=/deps:/workspace",
                        "-e", "PATH=/deps/bin:/usr/local/bin:/usr/bin:/bin"])
        elif plan.kind == "node":
            cmd.extend([*_cache_mount(repo, plan, "/workspace/node_modules", True, True),
                        "-e", "npm_config_cache=/tmp/npm-cache"])
    cmd.extend([image, *argv])
    return _execute(cmd, name, timeout)
