"""Atomic state snapshots; the directory must be private to this service."""
import json
import os
import re
import tempfile
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

from filelock import FileLock

from core.models import Run, now


class Store:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.root.chmod(0o700)

    def directory(self, run_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{32}", run_id):
            raise ValueError("Invalid run ID")
        return self.root / run_id

    def admit(self, run: Run, per_sender_limit: int, global_limit: int):
        """Count and reserve a run atomically across workers on this state directory."""
        if per_sender_limit < 1:
            raise ValueError("HEALER_MAX_RUNS_PER_SENDER_PER_DAY must be a positive integer")
        if global_limit < 1:
            raise ValueError("HEALER_MAX_RUNS_PER_DAY_GLOBAL must be a positive integer")
        with FileLock(str(self.root / ".admission.lock")):
            today = datetime.now(timezone.utc).date()
            reset = datetime.combine(today + timedelta(days=1), time.min, tzinfo=timezone.utc)
            total = 0
            sender_total = 0
            for directory in self.root.iterdir():
                if directory.is_dir() and re.fullmatch(r"[0-9a-f]{32}", directory.name):
                    existing = self.load(directory.name)
                    if datetime.fromisoformat(existing.created_at).astimezone(timezone.utc).date() == today:
                        total += 1
                        if existing.requester == run.requester:
                            sender_total += 1
            if sender_total >= per_sender_limit:
                raise ValueError(f"Per-sender daily limit reached ({per_sender_limit} runs). Resets {reset.isoformat()}")
            if total >= global_limit:
                raise ValueError(f"Global daily cost cap reached ({global_limit} runs). Resets {reset.isoformat()}")
            self.save(run)

    def save(self, run: Run):
        directory = self.directory(run.id)
        directory.mkdir(mode=0o700, exist_ok=True)
        run.updated_at = now()
        fd, path = tempfile.mkstemp(dir=directory, prefix=".state-")
        try:
            with os.fdopen(fd, "w") as file:
                json.dump(run.as_dict(), file, indent=2)
                file.flush()
                os.fsync(file.fileno())
            os.replace(path, directory / "run.json")
        finally:
            if os.path.exists(path):
                os.unlink(path)

    def load(self, run_id: str) -> Run:
        with (self.directory(run_id) / "run.json").open() as file:
            return Run.from_dict(json.load(file))

    def for_sender(self, sender: str) -> list[Run]:
        """Return only this chat address's runs, newest first."""
        runs = []
        for directory in self.root.iterdir():
            if directory.is_dir() and re.fullmatch(r"[0-9a-f]{32}", directory.name):
                run = self.load(directory.name)
                if run.requester == sender:
                    runs.append(run)
        return sorted(runs, key=lambda item: item.created_at, reverse=True)

    def load_for_sender(self, run_id: str, sender: str) -> Run:
        try:
            run = self.load(run_id)
        except (FileNotFoundError, ValueError) as exc:
            raise ValueError("No run found for this sender") from exc
        if run.requester != sender:
            raise ValueError("No run found for this sender")
        return run
