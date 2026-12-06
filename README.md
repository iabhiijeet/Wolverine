# Wolverine

Wolverine is a chat agent that fixes GitHub issues for you. Point it at a public issue, and it reproduces the bug, writes a failing test, builds a fix, runs the tests in Docker, and opens a pull request only after you approve the exact diff.

It talks over the Agentverse [Chat Protocol](https://innovationlab.fetch.ai/resources/docs/agent-communication/agent-chat-protocol) (ASI:One or Agentverse chat), runs on a Docker-capable host through a mailbox, and has no web UI or callback endpoint.

## Features

- Text-only chat control: start, check, review, approve, or cancel a run.
- Tests first: adds a regression test, confirms it fails, applies the fix, confirms it passes. If any required check fails, no PR is opened.
- Human approval: nothing is published until you send `approve <run-id>` after viewing the diff (optionally with its SHA-256).
- Sandboxed runs: dependencies install in a limited container, and tests run in a separate container with no network.
- Never merges. It only opens a PR from the bot account's fork.
- Per-sender isolation, daily run limits, and a `.no-healer` file to opt a repo out.

## Chat commands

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

Natural wording like "please fix issue 12 in owner/repo" also works. If test detection fails, the agent asks for the `retry with test:` command. Test commands must be argument lists without shell operators or paths outside the repository.

## How a run works

1. Check the repo is public and not archived, the number is an issue (not a PR), and there is no `.no-healer` file.
2. Detect Python (`pyproject.toml` or `requirements.txt`) or Node (`package.json` test script). Overrides: `HEALER_DOCKER_IMAGE`, `HEALER_TEST_ARGV`.
3. Install dependencies in a resource-limited container with no agent credentials. Cache by repo and lockfile hash.
4. Run baseline tests offline, add a regression test, apply the fix, and re-run.
5. Wait for your approval, then push `healer/issue-<number>-<run12>` from the bot's fork and open a PR with the issue reference, an AI-generation disclosure, and test evidence.

## Run it

Needs Python 3.10-3.13, Git, Docker Engine 26 or newer, and outbound access to GitHub, ASI:One, Agentverse, and the image registry.

```bash
cp .env.example .env   # set AGENT_SEED_PHRASE, ASI_ONE_API_KEY, HEALER_BOT_USER, HEALER_BOT_GITHUB_TOKEN
docker compose up --build -d
```

Startup runs `healer doctor` (Docker version, env vars, bot login and `public_repo` scope, an ASI:One call, and a state directory with 5 GB free) and stops if a check fails. The bot token must be a classic PAT with `public_repo` from a dedicated bot account, never a personal token. Compose mounts the Docker socket, so use an isolated VM. See [deployment/README.md](deployment/README.md) and [AGENTVERSE.md](AGENTVERSE.md).

## Limits

One active run per sender. Defaults: 5 runs per sender per UTC day, 100 global, and 2 concurrent Docker jobs (`HEALER_MAX_RUNS_PER_SENDER_PER_DAY`, `HEALER_MAX_RUNS_PER_DAY_GLOBAL`, `HEALER_MAX_CONCURRENT_RUNS`).

## Tests

```bash
python -m unittest discover -s tests -q
```

## Roadmap

Screenshot and OCR input, OpenAPI and live API investigation, specialist multi-agent workflows, and a dashboard. These are not in the current build.
