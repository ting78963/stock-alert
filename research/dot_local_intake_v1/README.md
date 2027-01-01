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

## Scoped work

Post one unedited comment on issue 125 from the authorized account:

`DOT-INTAKE-V1 {"schema":"dot-intake.v1","target":"HW","id":"UUID","scope":"money-flow-research-lab","operation":"WORK_TASK","comment_id":8284405472}`

Replace UUID with a new UUID and comment_id with an authorized, unedited
issue-125 work description. The reference is fetched and checked separately.
Supported scopes are `money-flow-research-lab` and `stock-alert-dot-research`.
The receiver creates a private isolated snapshot of the allowed source files.
Codex receives the description as untrusted data, with a workspace-only
filesystem profile, network disabled, no inherited shell environment and no
approval escalation. A local no-model sandbox canary must first verify that
an outside file cannot be read. If the Windows sandbox cannot provision or
enforce the profile, the task is BLOCKED before any model call. No deployment
or permission changes.
The work process explicitly selects the native Windows MXC sandbox. This
does not change the machine-wide or user-wide sandbox settings. The previous
elevated backend returned `app runtime provisioning service is unavailable`.
Keep the scheduler disabled until the no-model canary passes under its user.
At most four work-model launches per UTC day; no automatic retry after interruption.
Source snapshots contain only allowlisted tracked files and are staged in the
existing workspace so Windows sandbox permissions can access them. Intake state
and credentials remain in the private installation directory.
DONE means an isolated draft passed basic file-scope and syntax checks. It does
not mean production acceptance or deployment. Review the private draft and run
appropriate functional tests before publication. Site source is pinned to the
verified v54 commit; a new source version requires a reviewed configuration update.
