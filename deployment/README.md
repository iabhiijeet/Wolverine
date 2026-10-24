# Agentverse deployment: mailbox agent on a worker host

**Deployment model:** Agentverse is the registration, discovery, mailbox, and ASI:One chat surface.
`agents.gateway` and the Docker test runner live on your always-on Linux VM. Do **not** paste the whole
application into an Agentverse hosted-agent editor: hosted agents do not provide this application's
Git checkout, persistent filesystem, or Docker execution. Users complete every step through Chat Protocol
text messages. No separate app UI, callback endpoint, or end-user login is needed.

## Prerequisites

1. A Linux VM with Python **3.10–3.13**, Git, Docker daemon, outbound HTTPS to Agentverse, ASI:One,
   GitHub, and Docker registry. Tests themselves run with Docker `--network none`.
2. A dedicated service account with access to Docker and a private, persistent state directory.
   **Docker socket access is effectively root-equivalent:** run this on an isolated VM, not a shared host.
3. Docker access to pull `python:3.12-slim` or `node:20-slim`, or a custom image set with
   `HEALER_DOCKER_IMAGE`. Dependency installation uses a separate, limited setup container.
4. An ASI:One API key, a stable agent seed phrase, `HEALER_BOT_USER` (the dedicated bot GitHub
   username), and `HEALER_BOT_GITHUB_TOKEN` (that bot account's classic PAT with `public_repo`
   scope). The agent fails at startup if either bot variable is missing. Do not use an operator's
   personal `GITHUB_TOKEN` for publishing. Keep credentials in a protected environment file,
   never in source control or the Agentverse profile.
5. An Agentverse account for the operator to register the mailbox agent and test ASI:One discovery.

## Start

For the supplied Compose deployment, copy `.env.example` to `.env`, fill in the required
bot credentials and the desired optional overrides, then run
`docker compose up --build -d` on a Linux host. Compose mounts the Docker socket and a
named `healer-state` volume at `/state`; `HEALER_STATE_VOLUME` can change its name.
On startup, the agent runs `healer doctor` checks and exits if Docker, required variables,
the bot account or scope, ASI:One access, or the state directory is not ready. Each
failure prints a one-line fix hint without credentials. You can run `healer doctor`
manually in the configured agent environment.
Docker Engine 26 or newer is required for the test runner's volume-subpath mounts, which
give each test container access only to its current checkout. `HEALER_MAX_CONCURRENT_RUNS`
limits simultaneous Docker setup and test containers in the agent process (default 2). The mailbox agent
does not need a published HTTP port.
Only one investigation may be active per chat sender. `HEALER_MAX_RUNS_PER_SENDER_PER_DAY`
defaults to 5; the separate `HEALER_MAX_RUNS_PER_DAY_GLOBAL` cost cap defaults to 100.
Both count new investigations, including failed runs, and reset at midnight UTC.

The agent detects Python from `pyproject.toml` or `requirements.txt` and Node from a
`package.json` test script. It also looks for a test-command hint in `.github/workflows`.
`HEALER_DOCKER_IMAGE` and `HEALER_TEST_ARGV` override the detected image and argv only
when set. Dependency setup runs as a non-root user in an ephemeral container with
network access, a read-only checkout, dropped capabilities, no-new-privileges, and
CPU, memory, PID, and time limits. It receives no Docker socket or agent credentials;
its only persistent mounts are the checkout and its dependency cache subdirectory.
The cache is keyed by repository and lockfile contents, writable only during setup,
read-only during tests, and removed after failed or timed-out setup. Tests run in a
separate container without network access. Test commands are argv arrays: shell
operators and paths outside the checkout are rejected. If detection fails, reply in the same chat with
`retry with test: "python -m pytest -q"` (or another command for that repository).

The Docker socket gives the agent host-level Docker control. Run it only on a dedicated
host with trusted operators and protect the `.env` file. Keep the named state volume
across container restarts and do not use `docker compose down -v` unless you intend to
delete its run history.

For a direct host deployment:

Install the project into a 3.12 virtual environment on the VM, then set the required
variables in `.env.example`. Use a private persistent path for
`HEALER_STATE_DIR` (not `/tmp`). A process supervisor such as systemd should run
`/path/to/.venv/bin/python -m agents.gateway` with the repository as its working directory and restart it
on failure. Ensure the secrets file is readable only by the service account. Keep the same
`AGENT_SEED_PHRASE` across restarts: changing it changes the agent address.

Check the startup logs for mailbox connection and registration. In Agentverse verify the agent is Active,
its profile description is visible, and its standard Chat Protocol manifest is published. `AGENTVERSE.md`
is its marketplace description. The operator may use Agentverse registration tools; chat users need no
separate login to this application.

## Acceptance test

1. From Agentverse chat or ASI:One, send `fix issue 12 in owner/repo` or a GitHub issue URL for a public,
   non-archived test repo without a `.no-healer` file. PR numbers are rejected.
2. Confirm the acknowledgement arrives first, followed by one short message per investigation stage and a
   final summary with the exact next command.
3. Send `my runs`, `status <run-id>`, and `show <run-id>`. The diff and evidence must arrive in chat.
4. Immediately send `approve <run-id>` from the same sender. Check the branch in the bot fork and the PR
   against the upstream default branch. An incorrect full hash or a different sender must not publish.
5. For another run, send `cancel <run-id>` while it is active and confirm its final status is cancelled.
6. Restart the process and confirm the address and run history persist. View the diff again before using
   short approval; the earlier view authorization is deliberately not retained across restarts.

If Docker is unavailable, the run must fail before approval; this machine currently has a Docker client
but **no daemon**, so the end-to-end test must run on a properly configured VM.

## Operations and limits

Monitor process health, Agentverse Active status, mailbox delivery, disk space, Docker availability,
GitHub rate limits, and failed runs. Back up the state directory securely; it contains repository data
and evidence. Rotate the bot GitHub and ASI:One keys without changing the agent seed. Restrict access to the
service account and the Docker daemon. Avoid putting a public HTTP submit endpoint on the VM: mailbox
connectivity uses an outbound channel. A live Agentverse/ASI:One verification is still required before
calling this deployment complete.

References: [uAgent creation and mailbox registration](https://innovationlab.fetch.ai/resources/docs/agent-creation/uagent-creation),
[Chat Protocol](https://innovationlab.fetch.ai/resources/docs/agent-communication/agent-chat-protocol).
