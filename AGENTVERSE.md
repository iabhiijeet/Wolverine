# GitHub Issue Repair Chat Agent

Send this agent a Chat Protocol text message from ASI:One or Agentverse. It investigates a public GitHub issue, tests a proposed fix, and opens a pull request only after your approval. The workflow needs no separate web UI, callback, or end-user login.

## Commands

- `fix issue 123 in owner/repo` or `https://github.com/owner/repo/issues/123` — start an investigation. Natural wording also works.
- `my runs` — list your runs.
- `status <run-id>` — check a run's current stage and next action.
- `show <run-id>` — view the evidence and full proposed diff in chat.
- `approve <run-id>` — publish immediately after viewing that exact diff. You can also supply its full SHA-256 hash.
- `cancel <run-id>` — cancel your run; active work stops at the next stage boundary.
- `retry with test: "python -m pytest -q"` — supply a test command when automatic detection fails.

Runs, diff views, and approvals are tied to your chat sender address. Other senders cannot view or act on them. Each request gets an acknowledgement first, stage updates during an investigation, and a final summary with the next command.

The agent does not merge pull requests. Repositories can opt out with a `.no-healer` file. Do not paste secrets into chat.
