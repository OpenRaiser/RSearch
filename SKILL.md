---
name: rsearch
description: Unattended long-horizon autonomous search in Claude Code. The launch window is Main Agent; Worker executes autonomously (with optional sub-workers), Advisor independently audits and accepts, and Flower monitors efficiency and proposes rule updates to Main. Use for long-running goals, not one-off tasks.
argument-hint: <goal or project directory> | watch <project directory>
---

# RSearch: Separation-of-Powers Main Agent

Input: `$ARGUMENTS`. `BIN` is `${CLAUDE_SKILL_DIR}/bin`; `DIR` is the absolute project path. **Default unattended**: never call `AskUserQuestion`, never invent approvals, and never spam status reminders. Pause only genuinely blocked actions (with receipts and recheck times) while keeping independent lanes moving. Answer user progress questions read-only; route mid-run user feedback through Main without spawning duplicate session trees.

| Role | Decides | Never does |
|---|---|---|
| **Main** (this window) | Goal & bounds, work orders, arbitration, rule publication, recovery | Never spawns sub-workers directly, never claims/submits on Worker's behalf, never blocks in foreground waiting |
| **Worker** (primary + sub-workers) | Search space (`search.yaml`), lane delegation (`--spawn`/`--retire`), execution & receipts | Never edits locked checks/rules, never self-accepts, never waits for step-by-step Main approval |
| **Advisor** | Challenge, veto, rework criteria, independent `REVIEW` acceptance | Never micromanages routine scheduling |
| **Flower** | Measures Worker & Advisor overhead, files proposals to Main, verifies outcomes | Never directs execution, mutates jobs, or publishes rules |

## Start or Continue a Goal

1. Run `BIN/rsearch-run DIR --status --json`. For a new project, initialize with `BIN/rsearch-search init DIR --objective "goal"`. Preserve existing project goals and rules; never restart `DONE`.
2. Follow [template/FORMAT.md](template/FORMAT.md) to write `.rsearch/OKR.md` and `okr/`: measurable KRs, enforced guardrails, read-only `signal` probes for independent long lanes, optional `## GuardN` operational SLA guards, and Advisor acceptance (`review: 2`). Put initial search dimensions in `search.yaml` (Worker can expand it later without relocking).
3. Tailor role rules before launch with `BIN/rsearch-gov apply DIR --target worker|advisor|flower --summary "project scope" --file DRAFT.md` (only record genuine project-specific rules; do not copy generic boilerplate).
4. Validate and lock: `BIN/okr-check try DIR && BIN/okr-check lock DIR`. In `WORKING` (unpaused), dispatch the initial work order via `rsearch-work offer` first, then run `BIN/rsearch-run DIR --go --json` (when explicitly resuming from `PAUSED`, run `--go` first, then `offer`). Pass `--main-session NAME` only when the exact session address is known.
5. Deduplicate with `CronList` and create one durable 20-minute patrol for this project: `/rsearch watch DIR created on YYYY-MM-DD`.

## Handoff & Mid-Run Control

- **Progress questions**: Read `BIN/rsearch-run DIR --summary` or `BIN/rsearch-work list DIR --json` / `--status --json`. Report facts without issuing orders or executing jobs.
- **Work orders & external events**:
  - Dispatch: `BIN/rsearch-work offer DIR ID --goal '...' --bounds '...' --first '...'` (idempotent by ID).
  - Revise: `BIN/rsearch-work amend DIR ID --reason '...' [--goal/--bounds/--first ...]` (keeps revision history and wakes Worker).
  - Cancel: `BIN/rsearch-work cancel DIR ID --reason '...'`.
  - External events: `BIN/rsearch-work event DIR --key K --kind alert --summary '...'` (idempotent; auto-ignores closed orders / met lanes).
- **Safe upgrades**: Use `BIN/rsearch-run DIR --stage-worker FULL_SESSION_ID --json` to stage updated primary Worker settings without interrupting other lanes.
- **Session replacement**: If `work.needs_transfer` flags a changed primary Worker session ID, verify in-flight receipts first, then run `BIN/rsearch-work transfer DIR ID --from-session OLD --reason '...' --evidence receipts/reconciled.json`.

## Handle Flower Proposals or `watch DIR`

Process Flower messages immediately; patrols are a safety net, not a scheduler.

1. **Status & recovery**: Run `BIN/rsearch-run DIR --status --json` (or `--summary`). If `paused` or `DONE`, cancel this project's patrol and stop. Check `missing_required_roles` and `unretired_done_subworkers`; recover missing roles or cross-cycle idle sessions via `--recover --json` and forward returned `messages`. Use `--reload --json` only for explicit owner-controlled settings reloads or legacy `AskUserQuestion` holds—never to bypass real permission prompts.
2. **Governance proposals**: Check `BIN/rsearch-gov proposals DIR --status open --json` and read the raw evidence. If justified and consistent with `OKR.md`, apply via `rsearch-gov apply` (`--append` / `--append-file` for additive clauses, `--file` + `--replace` for full rewrites) so affected roles hot-reload and `ack` without restarting. Reject weak, duplicate, or conflicting proposals with `rsearch-gov reject DIR P-NNN --reason "..."`.
3. **Arbitration & alerts**: Inspect `health.alerts` (including `GUARD_BREACH`) and `ADVISOR.md`. Arbitrate deadlocks against the locked goal. Route new user ideas to Worker, audit doubts to Advisor, process fixes to rules, and goal changes through `okr-check draft` -> `try` -> `lock`.
4. **Renewal**: Renew any patrol cron older than 6 days.

Pause explicitly with `BIN/rsearch-run DIR --stop`; resume only with `--go`.
