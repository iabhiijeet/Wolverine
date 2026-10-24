"""Small GitHub REST client. Git operations never put a token in the URL."""
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

from core.security import command, redact, validate_repo


class GitHub:
    def __init__(self, token: str, user: str):
        missing = [name for name, value in (("HEALER_BOT_GITHUB_TOKEN", token),
                                           ("HEALER_BOT_USER", user)) if not value]
        if missing:
            raise ValueError("Bot publishing configuration missing: " + ", ".join(missing))
        if not re.fullmatch(r"[A-Za-z0-9-]+", user):
            raise ValueError("Invalid HEALER_BOT_USER")
        self.token = token
        self.user = user

    @classmethod
    def from_env(cls):
        return cls(os.getenv("HEALER_BOT_GITHUB_TOKEN", ""), os.getenv("HEALER_BOT_USER", ""))

    def request(self, method: str, path: str, data: dict | None = None,
                missing_ok: bool = False) -> dict | list | None:
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request("https://api.github.com" + path, data=body, method=method,
                                     headers={"Authorization": f"Bearer {self.token}",
                                              "Accept": "application/vnd.github+json",
                                              "Content-Type": "application/json",
                                              "X-GitHub-Api-Version": "2022-11-28"})
        try:
            with urllib.request.urlopen(req, timeout=30) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            if missing_ok and exc.code == 404:
                return None
            raise RuntimeError(f"GitHub API {exc.code}: {redact(exc.read(1000).decode(errors='replace'))}") from None

    def repository(self, repo: str) -> dict:
        validate_repo(repo)
        details = self.request("GET", f"/repos/{repo}")
        if details.get("private") or details.get("visibility", "public") != "public":
            raise ValueError("Repository must be public")
        if details.get("archived"):
            raise ValueError("Repository is archived")
        return details

    def issue(self, repo: str, number: int) -> dict:
        issue = self.request("GET", f"/repos/{repo}/issues/{number}")
        if "pull_request" in issue:
            raise ValueError("The requested number is a PR, not an issue")
        return issue

    def default_branch(self, repo: str) -> str:
        return self.repository(repo)["default_branch"]

    def branch_sha(self, repo: str, branch: str) -> str:
        from urllib.parse import quote
        return self.request("GET", f"/repos/{repo}/git/ref/heads/{quote(branch, safe='/')}")["object"]["sha"]

    def pr(self, repo: str, title: str, body: str, head: str, base: str) -> str:
        return self.request("POST", f"/repos/{repo}/pulls",
                            {"title": title, "body": body, "head": f"{self.user}:{head}", "base": base})["html_url"]

    def existing_pr(self, repo: str, branch: str) -> str:
        from urllib.parse import quote
        pulls = self.request("GET", f"/repos/{repo}/pulls?state=open&head={quote(self.user + ':' + branch, safe='')}")
        return pulls[0]["html_url"] if pulls else ""

    def ensure_fork(self, repo: str, base: str) -> str:
        validate_repo(repo)
        if repo.split("/", 1)[0].lower() == self.user.lower():
            raise ValueError("The upstream repository is owned by the bot account")
        destination = f"{self.user}/{repo.split('/', 1)[1]}"
        details = self.request("GET", f"/repos/{destination}", missing_ok=True)
        created = details is None
        if details is None:
            response = self.request("POST", f"/repos/{repo}/forks", {})
            destination = response["full_name"]
        validate_repo(destination)
        if destination.split("/", 1)[0].lower() != self.user.lower():
            raise ValueError("Fork was not created under HEALER_BOT_USER")
        for _ in range(30):
            details = self.request("GET", f"/repos/{destination}", missing_ok=True)
            if details is not None:
                parents = {details.get(key, {}).get("full_name", "").lower()
                           for key in ("parent", "source")}
                if not details.get("fork") or repo.lower() not in parents:
                    raise ValueError("Bot repository is not a fork of the upstream repository")
                if not created or self.request("GET", f"/repos/{destination}/git/ref/heads/{base}", missing_ok=True):
                    return destination
            time.sleep(2)
        raise TimeoutError("Bot fork is not ready; retry approval later")

    def clone(self, repo: str, destination: Path):
        # v1 supports public repositories only. No credential is passed to untrusted checkout operations.
        command(["git", "clone", "--no-checkout", f"https://github.com/{repo}.git", str(destination)], timeout=180)

    def push(self, directory: Path, fork: str, branch: str):
        validate_repo(fork)
        if fork.split("/", 1)[0].lower() != self.user.lower():
            raise ValueError("Push destination is not owned by HEALER_BOT_USER")
        # Git prompts invoke this fixed helper. Neither the URL nor command arguments contain the token.
        with tempfile.TemporaryDirectory(prefix="healer-auth-") as temp:
            script = Path(temp) / "askpass"
            script.write_text('#!/bin/sh\ncase "$1" in *Username*) printf %s x-access-token;; *) printf %s "$HEALER_BOT_GITHUB_TOKEN";; esac\n')
            script.chmod(0o700)
            env = dict(os.environ)
            env.pop("GITHUB_TOKEN", None)
            env.update(HEALER_BOT_GITHUB_TOKEN=self.token, GIT_ASKPASS=str(script), GIT_TERMINAL_PROMPT="0")
            command(["git", "-c", f"safe.directory={directory.resolve()}", "-c", "credential.helper=", "push",
                     f"https://github.com/{fork}.git",
                     f"HEAD:refs/heads/{branch}"], cwd=directory, timeout=120, env=env)
