import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agents.gateway import ChatService, parse_command
from core.models import Run
from core.state import Store
from uagents_core.contrib.protocols.chat import ChatAcknowledgement, ChatMessage, TextContent


class ChatServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.store = Store(Path(self.temp.name))
        self.run = Run.new("owner/repo", 12, "sender-A", [], "")
        self.run.status = "awaiting_approval"
        self.run.diff_hash = "a" * 64
        self.store.save(self.run)
        self.approvals = []
        self.extract_calls = []

        class Worker:
            def __init__(inner, store):
                inner.store = store

            def approve(inner, run_id, sender, expected):
                inner.store.load_for_sender(run_id, sender)
                self.approvals.append((run_id, sender, expected))
                return SimpleNamespace(repo="owner/repo", issue=12,
                                       pr_url="https://github.com/owner/repo/pull/3")

            def cancel(inner, run_id, sender):
                return inner.store.load_for_sender(run_id, sender)

        def extract(text, fallback):
            self.extract_calls.append((text, fallback))
            return None

        self.service = ChatService(self.store, Worker, extract)

    async def ask(self, sender, text):
        messages = []

        async def send(value):
            messages.append(value)

        await self.service.handle(sender, text, send)
        return messages

    async def test_commands_and_sender_isolation(self):
        run_id = self.run.id
        self.assertEqual(parse_command("my runs"), ("my_runs",))
        for command in ("status", "show", "approve", "cancel"):
            self.assertEqual(parse_command(f"{command} {run_id}"), (command, run_id))
        self.assertIn(run_id, "".join(await self.ask("sender-A", "my runs")))
        self.assertNotIn(run_id, "".join(await self.ask("sender-B", "my runs")))
        for command in ("status", "show", "approve", "cancel"):
            answer = "".join(await self.ask("sender-B", f"{command} {run_id}"))
            self.assertIn("No run found for this sender", answer)
            self.assertNotIn("owner/repo", answer)
        self.assertFalse(self.approvals)
        self.assertFalse(self.extract_calls)

    async def test_short_approval_requires_immediately_viewed_current_diff(self):
        run_id = self.run.id
        self.assertIn("Next: show", "".join(await self.ask("sender-A", f"approve {run_id}")))
        with patch("agents.gateway.diff_hash", return_value=self.run.diff_hash), patch(
            "agents.gateway.git", return_value="diff --git a/a b/a\n"
        ):
            viewed = await self.ask("sender-A", f"show {run_id}")
            self.assertIn("Next: approve", viewed[-1])
            await self.ask("sender-A", f"status {run_id}")
            self.assertIn("Next: show", "".join(await self.ask("sender-A", f"approve {run_id}")))
            await self.ask("sender-A", f"show {run_id}")
            answer = await self.ask("sender-A", f"approve {run_id}")
        self.assertIn("Pull request opened", answer[-1])
        self.assertEqual(self.approvals, [(run_id, "sender-A", self.run.diff_hash)])

    async def test_stale_diff_cannot_enable_short_approval(self):
        with patch("agents.gateway.diff_hash", return_value="b" * 64):
            answer = await self.ask("sender-A", f"show {self.run.id}")
        self.assertIn("Proposal changed", answer[-1])
        self.assertNotIn("sender-A", self.service.viewed)

    async def test_help_is_three_lines_with_one_example(self):
        answer = await self.ask("sender-A", "hello")
        self.assertEqual(len(answer), 1)
        self.assertEqual(len(answer[0].splitlines()), 3)
        self.assertEqual(answer[0].count("Example:"), 1)

    async def test_natural_language_investigation_reports_stages_and_next_command(self):
        captured = []

        class Worker:
            def __init__(inner, store):
                pass

            def investigate(inner, repo, issue, sender, argv, image, progress):
                captured.append((repo, issue, sender, argv))
                progress(self.run.id, "Reading the issue and repository")
                progress(self.run.id, "Running baseline tests")
                return self.run

        self.service = ChatService(self.store, Worker,
                                   lambda text, fallback: ("owner/repo", 12, ["npm", "test"]))
        answer = await self.ask("sender-A", "Could you repair the bug described in issue twelve?")
        self.assertEqual(captured, [("owner/repo", 12, "sender-A", ["npm", "test"])])
        self.assertEqual(len(answer), 3)
        self.assertIn("Reading the issue", answer[0])
        self.assertIn("Running baseline", answer[1])
        self.assertIn(f"Next: show {self.run.id}", answer[2])

    async def test_gateway_acknowledges_before_text_and_publishes_manifest(self):
        from agents.gateway import create_agent
        from datetime import datetime, timezone
        from uuid import uuid4

        class AgentStub:
            def __init__(inner, **kwargs):
                inner.settings = kwargs
                inner.address = "agent1test"

            def include(inner, protocol, publish_manifest=False):
                inner.protocol = protocol
                inner.publish_manifest = publish_manifest

        class ProtocolStub:
            def __init__(inner, **kwargs):
                inner.spec = kwargs["spec"]
                inner.handlers = {}

            def on_message(inner, model):
                def decorate(handler):
                    inner.handlers[model] = handler
                    return handler
                return decorate

        async def service_handle(sender, text, send, address):
            await send("Summary: ready. Next: my runs")

        messages = []

        class Context:
            async def send(inner, sender, message):
                messages.append(message)

        incoming = ChatMessage(timestamp=datetime.now(timezone.utc), msg_id=uuid4(),
                               content=[TextContent(type="text", text="my runs")])
        with patch.dict("os.environ", {"AGENT_SEED_PHRASE": "test", "HEALER_STATE_DIR": self.temp.name}), patch(
            "agents.gateway.GitHub.from_env"
        ), patch("uagents.Agent", AgentStub), patch("uagents.Protocol", ProtocolStub), patch(
            "agents.gateway.ChatService", return_value=SimpleNamespace(handle=service_handle)
        ):
            agent = create_agent()
        await agent.protocol.handlers[ChatMessage](Context(), "sender-A", incoming)
        self.assertIsInstance(messages[0], ChatAcknowledgement)
        self.assertIsInstance(messages[1], ChatMessage)
        self.assertTrue(agent.publish_manifest)
        self.assertEqual(agent.protocol.spec.name, "AgentChatProtocol")
        self.assertIn("GitHub issues", agent.settings["description"])


if __name__ == "__main__":
    unittest.main()
