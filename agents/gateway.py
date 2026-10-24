"""Text-only Chat Protocol gateway with sender-bound run access and approval."""
import asyncio
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from core.detect import parse_test_command
from core.doctor import run_doctor
from core.github import GitHub
from core.intent import extract_issue
from core.security import diff_hash, git, redact
from core.state import Store


def parse_command(text: str, agent_address: str | None = None):
    """Accept a plain command, an issue URL, or a pasted Markdown command."""
    text = text.strip()
    # ASI:One addresses direct agent chats by prepending @<our agent address>.
    # Strip only our own address. In particular, do not permit arbitrary prose
    # around an approval command.
    if agent_address:
        target = re.match(r"^@([a-z0-9]+)[:：]?\s+", text, re.I)
        if target and target[1] == agent_address:
            text = text[target.end():].strip()
    if text.startswith("```") and text.endswith("```"):
        text = re.sub(r"^```(?:text)?\s*", "", text, flags=re.I).removesuffix("```").strip()
    retry = re.fullmatch(r'retry\s+with\s+test:\s*"([^"\n]+)"', text, re.I)
    if retry:
        return "retry", retry[1]
    inline = re.fullmatch(
        r'fix\s+issue\s+#?(\d+)\s+in\s+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)\s+(?:with\s+)?test:\s*"([^"\n]+)"[.!]?',
        text, re.I)
    if inline:
        return "fix", inline[2], int(inline[1]), inline[3]
    simple = re.fullmatch(r"my\s+runs[.!]?", text, re.I)
    if simple:
        return ("my_runs",)
    run_command = re.fullmatch(r"(status|show|approve|cancel)\s+([0-9a-f]{32})(?:\s+([0-9a-f]{64}))?[.!]?", text, re.I)
    if run_command and (run_command[1].lower() == "approve" or run_command[3] is None):
        return (run_command[1].lower(), run_command[2].lower(), *([run_command[3].lower()] if run_command[3] else []))
    text = text.strip("`\"'“” ").rstrip(".! ")
    issue = re.fullmatch(r"fix\s+issue\s+#?(\d+)\s+in\s+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", text, re.I)
    if issue:
        return "fix", issue[2], int(issue[1])
    url = re.fullmatch(r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)/?", text, re.I)
    if url:
        return "fix", url[1], int(url[2])
    # ASI:One sometimes wraps the user's request in explanatory prose before
    # forwarding it. Only allow this loose matching for investigation, never
    # for show/approve, which remain exact and identity-bound.
    embedded = re.findall(r"\bfix\s+issue\s+#?(\d+)\s+in\s+([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", text, re.I)
    urls = re.findall(r"https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(\d+)", text, re.I)
    candidates = {(repo, int(number)) for number, repo in embedded} | {(repo, int(number)) for repo, number in urls}
    if len(candidates) == 1:
        repo, number = candidates.pop()
        return "fix", repo, number
    approval = re.fullmatch(r"approve\s+([0-9a-f]{32})\s+([0-9a-f]{64})", text, re.I)
    if approval:
        return "approve", approval[1], approval[2]
    inspection = re.fullmatch(r"show\s+([0-9a-f]{32})", text, re.I)
    if inspection:
        return "show", inspection[1]
    # ASI:One may forward a read-only inspection inside extra prose. Access is
    # still restricted to the original sender in the handler below.
    inspections = set(re.findall(r"\bshow\s+([0-9a-f]{32})\b", text, re.I))
    if len(inspections) == 1:
        return "show", inspections.pop()
    return None


def outgoing_text(value: str) -> str:
    """Apply the final redaction boundary to every chat response."""
    return redact(value)


def next_command(run) -> str:
    if run.status == "awaiting_approval":
        return f"show {run.id}"
    if run.status == "needs_test_command":
        return 'retry with test: "python -m pytest -q"'
    if run.status == "investigating":
        return f"status {run.id}"
    if run.status == "approved":
        return f"approve {run.id} {run.diff_hash}"
    return "my runs"


class ChatService:
    """All chat state and run access are scoped to the sender address."""

    def __init__(self, store: Store, worker_factory=None, issue_extractor=extract_issue):
        if worker_factory is None:
            from agents.orchestrator import Orchestrator
            worker_factory = Orchestrator
        self.store = store
        self.worker_factory = worker_factory
        self.issue_extractor = issue_extractor
        self.viewed: dict[str, tuple[str, str, int]] = {}
        self.message_number: dict[str, int] = {}

    async def handle(self, sender: str, text: str, send, agent_address: str | None = None):
        sequence = self.message_number.get(sender, 0) + 1
        self.message_number[sender] = sequence
        command = parse_command(text, agent_address)
        try:
            if not command or command[0] != "approve":
                self.viewed.pop(sender, None)
            if command and command[0] == "my_runs":
                runs = self.store.for_sender(sender)
                if not runs:
                    await send("Summary: You have no runs. Next: fix issue 12 in owner/repo")
                else:
                    lines = [f"{run.id} {run.repo}#{run.issue} {run.status}" for run in runs[:10]]
                    await send("Summary: Your latest runs:\n" + "\n".join(lines) +
                               f"\nNext: status {runs[0].id}")
            elif command and command[0] == "status":
                run = self.store.load_for_sender(command[1], sender)
                detail = f" — {run.error}" if run.error else f" — {run.summary[:300]}" if run.summary else ""
                await send(f"Summary: Run {run.id} for {run.repo}#{run.issue}: {run.status}{detail}. "
                           f"Next: {next_command(run)}")
            elif command and command[0] == "show":
                run = self.store.load_for_sender(command[1], sender)
                if run.status != "awaiting_approval":
                    raise ValueError(f"No proposal available. Next: {next_command(run)}")
                checkout = self.store.directory(run.id) / "checkout"
                if diff_hash(checkout) != run.diff_hash:
                    raise ValueError(f"Proposal changed since verification. Next: status {run.id}")
                diff = git(checkout, "diff", "HEAD", "--", ".")
                report = "\n".join(f"{e.id} {e.trust}: {e.content[:600]}" for e in run.evidence)
                await send(f"Evidence for {run.id}:\n{report}\nDiff SHA-256: {run.diff_hash}")
                parts = [diff[i:i + 10000] for i in range(0, len(diff), 10000)] or ["(empty diff)"]
                for index, part in enumerate(parts, 1):
                    await send(f"Diff {index}/{len(parts)} for {run.id}:\n{part}")
                self.viewed[sender] = (run.id, run.diff_hash, sequence)
                await send(f"Summary: You viewed the verified proposal for {run.repo}#{run.issue}. "
                           f"Next: approve {run.id}")
            elif command and command[0] == "approve":
                run = self.store.load_for_sender(command[1], sender)
                expected = command[2] if len(command) > 2 else None
                viewed = self.viewed.pop(sender, None)
                if expected is None:
                    if viewed != (run.id, run.diff_hash, sequence - 1):
                        raise ValueError(f"View this exact diff immediately before short approval. Next: show {run.id}")
                    expected = run.diff_hash
                await send(f"Run {run.id}: Publishing the approved pull request.")
                result = await asyncio.to_thread(self.worker_factory(self.store).approve, run.id, sender, expected)
                await send(f"Summary: Pull request opened for {result.repo}#{result.issue}: {result.pr_url}. "
                           "Next: my runs")
            elif command and command[0] == "cancel":
                run = await asyncio.to_thread(self.worker_factory(self.store).cancel, command[1], sender)
                status = "Cancellation requested" if run.status == "investigating" else "Cancelled"
                await send(f"Summary: {status} for run {run.id}. Next: status {run.id}")
            elif command and command[0] == "retry":
                run = next((item for item in self.store.for_sender(sender)
                            if item.status == "needs_test_command"), None)
                if run is None:
                    raise ValueError("No issue is waiting for a test command from this sender. Next: my runs")
                await self._investigate(sender, run.repo, run.issue, parse_test_command(command[1]), send)
            else:
                fallback = command if command and command[0] == "fix" else None
                extracted = await asyncio.to_thread(self.issue_extractor, text, fallback)
                if extracted is None:
                    await send("Send a GitHub issue URL or ask me to fix an issue.\n"
                               "Commands: my runs | status <id> | show <id> | approve <id> | cancel <id>.\n"
                               "Example: fix issue 12 in owner/repo")
                else:
                    await self._investigate(sender, *extracted, send)
        except Exception as exc:
            detail = redact(str(exc))[:500]
            await send(f"Unable to proceed: {detail}" if "Next:" in detail else
                       f"Unable to proceed: {detail}. Next: my runs")

    async def _investigate(self, sender: str, repo: str, issue: int,
                           argv: list[str] | None, send):
        loop = asyncio.get_running_loop()

        def progress(run_id: str, stage: str):
            future = asyncio.run_coroutine_threadsafe(send(f"Run {run_id}: {stage}."), loop)
            try:
                future.result(timeout=30)
            except Exception:
                future.cancel()  # A delayed progress message must not discard the run.

        run = await asyncio.to_thread(self.worker_factory(self.store).investigate,
                                      repo, issue, sender, argv,
                                      os.getenv("HEALER_DOCKER_IMAGE", ""), progress)
        if run.status == "awaiting_approval":
            summary = f"Regression failed; tests pass after the fix. {run.summary[:500]}"
        elif run.status == "needs_test_command":
            summary = f"Test detection needs a command. {run.error}"
        else:
            summary = run.error or run.status
        await send(f"Summary: Run {run.id} for {run.repo}#{run.issue}: {run.status}. "
                   f"{summary} Next: {next_command(run)}")


def create_agent():
    GitHub.from_env()  # Fail at startup if the bot publishing identity is incomplete.
    from uagents import Agent, Protocol
    from uagents_core.contrib.protocols.chat import (
        ChatAcknowledgement, ChatMessage, TextContent, chat_protocol_spec,
    )

    store = Store(Path(os.getenv("HEALER_STATE_DIR", ".healer")))
    service = ChatService(store)
    agent = Agent(name="github-issue-repair-chat", seed=os.environ["AGENT_SEED_PHRASE"],
                  port=8000, mailbox=True, publish_agent_details=True,
                  description=("Chat to investigate public GitHub issues, inspect a tested diff, "
                               "and approve a bot-created pull request. Send 'fix issue 12 in owner/repo' "
                               "or 'my runs'. All replies and approvals stay in Chat Protocol."),
                  readme_path=str(Path(__file__).resolve().parent.parent / "AGENTVERSE.md"),
                  handle_messages_concurrently=True)
    chat = Protocol(spec=chat_protocol_spec)

    def reply(text):
        return ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                           content=[TextContent(type="text", text=outgoing_text(text))])

    @chat.on_message(ChatMessage)
    async def on_chat(ctx, sender: str, msg):
        await ctx.send(sender, ChatAcknowledgement(timestamp=datetime.now(timezone.utc),
                                                   acknowledged_msg_id=msg.msg_id))
        text = " ".join(item.text for item in msg.content if isinstance(item, TextContent)).strip()
        if not text:
            ctx.logger.info("Received a ChatMessage without TextContent; acknowledged without processing")
            return
        await service.handle(sender, text, lambda value: ctx.send(sender, reply(value)), agent.address)

    @chat.on_message(ChatAcknowledgement)
    async def on_acknowledgement(ctx, sender: str, msg):
        # Chat replies receive acknowledgements too; do not answer an ack with
        # another ChatMessage or the participants will loop indefinitely.
        ctx.logger.debug("Chat message acknowledged by %s", sender)

    agent.include(chat, publish_manifest=True)
    return agent


def main() -> int:
    if not run_doctor():
        return 1
    try:
        create_agent().run()
        return 0
    except Exception:
        print("FAIL Agent startup: Could not start the mailbox agent. Fix: Check agent configuration and connectivity.")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
