# GitHub Issue Repair Agent

A text-only [Chat Protocol](https://innovationlab.fetch.ai/resources/docs/agent-communication/agent-chat-protocol) agent that investigates a public GitHub issue, proposes a tested fix, and opens a pull request after the requester approves it in chat. It runs on a Docker-capable host and connects to Agentverse through a mailbox. There is no separate web UI or callback endpoint.

## Chat commands

Send these in ASI:One or Agentverse chat with the agent:

```text
fix issue 12 in owner/repo
https://github.com/owner/repo/issues/12
my runs
status <run-id>
show <run-id>
approve <run-id>
cancel <run-id>
retry with test: "python -m pytest -q"
```

Natural wording such as “please fix issue 12 in owner/repo” also works. ASI:One extracts the repository, issue number, and optional test command; a regex parser provides a fallback. If test detection fails, the agent asks for `retry with test: "<command>"`. Test commands must be argument lists without shell operators or paths outside the repository.

The agent acknowledges each message first. During an investigation it sends short stage updates, then a summary with the exact next command. `my runs` and `status` show only runs belonging to your chat sender address. `show` sends the evidence and complete diff in chat. You may send `approve <run-id>` only as your next message after viewing that exact diff; you can also supply `approve <run-id> <full-diff-sha256>`. The agent checks the sender, stored hash, and checkout again before publishing. `cancel` stops an active investigation at its next stage boundary or cancels a proposal awaiting approval.

## What an investigation does

1. Check that the GitHub repository is public and not archived, the issue number refers to an issue rather than a pull request, and the checkout has no `.no-healer` opt-out file.
2. Detect Python from `pyproject.toml` or `requirements.txt`, or Node from a `package.json` test script. GitHub Actions workflows may provide a test command hint. Optional `HEALER_DOCKER_IMAGE` and `HEALER_TEST_ARGV` values override detection.
3. Install dependencies in a resource-limited setup container with network access and no agent credentials. Cache dependencies by repository and lockfile hash; discard the cache after a failed or timed-out setup.
4. Run baseline tests in a separate Docker container without network access. Add a regression test, observe it fail, apply a fix, and verify the tests pass. If any required check fails, stop without a pull request.
5. Wait for approval in chat. The dedicated bot account forks the repository or reuses its fork, pushes `healer/issue-<number>-<run12>`, and opens a pull request against the upstream default branch. The PR includes the issue-closing reference, AI-generation disclosure, and test evidence. The agent does not merge it.

Runs are persistent and scoped to the sender address. Only one investigation can be active per sender. By default, each sender can start 5 runs per UTC day and the service has a separate global cap of 100. Both reset at midnight UTC; the chat reply identifies the limit and reset time when reached. Docker setup and test runs share a global concurrency limit of 2 by default.

## Run the agent

The host needs Python 3.10–3.13, Git, Docker, and outbound access to GitHub, ASI:One, Agentverse, and the Docker image registry. For a Linux deployment, copy [.env.example](.env.example) to `.env`, fill in `AGENT_SEED_PHRASE`, `ASI_ONE_API_KEY`, `HEALER_BOT_USER`, and `HEALER_BOT_GITHUB_TOKEN`, then run:

```bash
docker compose up --build -d
```

The agent runs five readiness checks before joining the mailbox: Docker Engine 26 or newer, required environment variables, bot login and `public_repo` scope, a tiny ASI:One model call, and a writable state directory with at least 5 GB free. Each check prints PASS or FAIL with a fix hint; startup stops if any check fails. After installing the package, run the same checks directly with `healer doctor` in the agent's environment.

`HEALER_BOT_GITHUB_TOKEN` must be a classic PAT with `public_repo` scope from the dedicated bot GitHub account. Do not use an operator's personal `GITHUB_TOKEN` for publishing. Compose mounts the Docker socket for the agent and a persistent state volume. The setup and test containers do not receive the socket or agent secrets. See [deployment/README.md](deployment/README.md) for host requirements and deployment checks.

Run the local test suite with:

```bash
python -m unittest discover -s tests -q
```

## Roadmap

Potential future work includes screenshot and OCR input, OpenAPI and live API investigation, specialist multi-agent workflows, and a dashboard. These are not part of the current chat-based implementation.
