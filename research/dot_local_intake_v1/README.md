# HW local intake

Per-user Windows Task Scheduler, once per minute while the user is logged in.
No model calls when idle. GitHub credential helper is used in memory only for
the fixed GitHub API origin; no credential is stored by this program.

Only unedited issue comments by the pinned GitHub account, created after
initialization, can request a fixed operation. A request is exactly one line:

`DOT-INTAKE-V1 {"schema":"dot-intake.v1","target":"HW","id":"UUID","scope":"stock-alert-dot-research","operation":"SELF_TEST"}`

Operations: SELF_TEST, REPO_STATUS, HISTORY_PROXY_VERIFY, HANDOFF_VERIFY,
CODEX_SMOKE. The two VERIFY operations run the pinned repository's offline
historical proxy and handoff contract test suites respectively. They require a
nonempty passing suite and do not call external market, AI or LINE services.
CODEX_SMOKE runs a fixed
read-only Codex prompt at most once per UTC day. No arbitrary prompts, commands,
paths, approval bypass, or network tools are accepted from comments. GitHub
account identity authenticates the account, not a particular human author.

Receipts are idempotent and bounded to three delivery attempts per status.
Interrupted executions become BLOCKED instead of being automatically repeated.
An empty DISABLED file in the private installation directory pauses polling.
The task can also be disabled through Windows Task Scheduler. Unsent receipts
that exhaust retries require local review; the receiver stops further work.
The installation pins the worktree HEAD; changes require a reviewed reinstall.
Console child processes use Windows CREATE_NO_WINDOW. The task runs under
the existing interactive limited user and remains independently disableable.
