"""Startup readiness checks. Never include credentials or raw errors in output."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, TextIO


MIN_FREE_BYTES = 5 * 1024**3
REQUIRED_ENV = ("AGENT_SEED_PHRASE", "ASI_ONE_API_KEY",
                "HEALER_BOT_GITHUB_TOKEN", "HEALER_BOT_USER")


@dataclass(frozen=True)
class Check:
    ok: bool
    detail: str
    hint: str = ""


def check_docker() -> Check:
    hint = "Start Docker Engine 26 or newer and grant this process daemon access."
    try:
        result = subprocess.run(["docker", "version", "--format", "{{.Server.Version}}"],
                                capture_output=True, text=True, timeout=15, check=False)
        if result.returncode != 0:
            return Check(False, "Docker daemon is not reachable.", hint)
        match = re.fullmatch(r"v?(\d+)(?:\.\d+){1,3}(?:[-+][A-Za-z0-9_.-]+)?",
                             result.stdout.strip())
        if not match:
            return Check(False, "Could not read Docker Engine version.", hint)
        if int(match[1]) < 26:
            return Check(False, "Docker Engine is older than 26.", hint)
        return Check(True, "Docker daemon reachable; Engine 26 or newer.")
    except Exception:
        return Check(False, "Docker daemon or CLI is unavailable.", hint)


def check_env(env: Mapping[str, str]) -> Check:
    missing = [name for name in REQUIRED_ENV if not env.get(name, "").strip()]
    if missing:
        return Check(False, "Missing required variables: " + ", ".join(missing) + ".",
                     "Set the listed variables in the agent environment; see .env.example.")
    return Check(True, "All required variables are set.")


def check_bot(env: Mapping[str, str]) -> Check:
    hint = "Use the dedicated bot account's classic PAT with public_repo scope and matching HEALER_BOT_USER."
    token = env.get("HEALER_BOT_GITHUB_TOKEN", "").strip()
    user = env.get("HEALER_BOT_USER", "").strip()
    if not token or not user:
        return Check(False, "Bot identity cannot be checked without both bot variables.", hint)
    try:
        request = urllib.request.Request(
            "https://api.github.com/user", method="GET",
            headers={"Authorization": f"Bearer {token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})
        with urllib.request.urlopen(request, timeout=10) as response:
            if response.status != 200:
                return Check(False, "Bot token was rejected by GitHub.", hint)
            identity = json.loads(response.read(65536))
            scopes = {scope.strip() for scope in response.headers.get("X-OAuth-Scopes", "").split(",")}
        if not isinstance(identity, dict) or not isinstance(identity.get("login"), str):
            return Check(False, "GitHub did not return a bot login.", hint)
        if identity["login"].casefold() != user.casefold():
            return Check(False, "Bot token login does not match HEALER_BOT_USER.", hint)
        if "public_repo" not in scopes:
            return Check(False, "Bot token does not report public_repo scope.", hint)
        return Check(True, "Bot login and public_repo scope verified.")
    except Exception:
        return Check(False, "Could not validate bot token with GitHub.", hint)


def check_asi(env: Mapping[str, str]) -> Check:
    hint = "Set a working ASI_ONE_API_KEY and check ASI:One API access."
    key = env.get("ASI_ONE_API_KEY", "").strip()
    if not key:
        return Check(False, "ASI:One key is missing.", hint)
    try:
        from openai import OpenAI
        client = OpenAI(api_key=key, base_url="https://api.asi1.ai/v1",
                        timeout=10, max_retries=0)
        client.chat.completions.create(
            model=env.get("ASI_MODEL_FAST") or "asi1-mini",
            messages=[{"role": "user", "content": "Reply OK."}],
            max_tokens=4,
        )
        return Check(True, "ASI:One model call succeeded.")
    except Exception:
        return Check(False, "ASI:One model call failed.", hint)


def check_state(env: Mapping[str, str]) -> Check:
    hint = "Create HEALER_STATE_DIR on a writable volume with at least 5 GB free."
    try:
        path = Path(env.get("HEALER_STATE_DIR") or ".healer")
        if not path.is_dir():
            return Check(False, "HEALER_STATE_DIR does not exist as a directory.", hint)
        with tempfile.NamedTemporaryFile(prefix=".healer-doctor-", dir=path):
            pass
        if shutil.disk_usage(path).free < MIN_FREE_BYTES:
            return Check(False, "HEALER_STATE_DIR has less than 5 GB free.", hint)
        return Check(True, "HEALER_STATE_DIR exists, is writable, and has at least 5 GB free.")
    except Exception:
        return Check(False, "HEALER_STATE_DIR is not writable or cannot be checked.", hint)


def run_doctor(env: Mapping[str, str] | None = None, stream: TextIO | None = None) -> bool:
    """Print five sanitized results and return whether every check passed."""
    env = os.environ if env is None else env
    stream = sys.stdout if stream is None else stream
    checks = (("Docker", lambda: check_docker()),
              ("Environment", lambda: check_env(env)),
              ("GitHub bot", lambda: check_bot(env)),
              ("ASI:One", lambda: check_asi(env)),
              ("State directory", lambda: check_state(env)))
    passed = True
    for name, check in checks:
        try:
            result = check()
        except Exception:
            result = Check(False, "Check could not complete.",
                           "Review this service's configuration and connectivity.")
        passed &= result.ok
        print(f"{'PASS' if result.ok else 'FAIL'} {name}: {result.detail}" +
              (" Fix: " + result.hint if not result.ok else ""), file=stream)
    return passed
