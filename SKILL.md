---
name: rsearch
description: Run a long-term goal with checkable key results. Launch a worker to search and an advisor to review evidence, or watch an existing run. Not for one-off tasks.
argument-hint: <goal or project directory> | watch <project directory>
---

# Launcher

Input: $ARGUMENTS. `DIR` is the absolute project path; `BIN` is `${CLAUDE_SKILL_DIR}/bin`. The launcher defines the goal and reports progress. The worker executes within the authorized scope; the advisor checks the evidence. For a progress question, read and report without starting anything.

## Start or continue

1. Run `BIN/rsearch-run DIR --status`. If DONE, report the result. If running, read `STATUS.md`, `JOURNAL.md` and `ADVISOR.md`; do not start duplicates. For an explicit resume, use `--go` (only this clears a pause).
2. For a new goal, create its project directory and run `BIN/rsearch-search init DIR --objective "goal"`. Follow [the goal format](template/FORMAT.md): write the primary metric and guardrails in `OKR.md`, place read-only checks in `okr/`, and define the search space in `search.yaml`. Give independent long-running KRs a `signal` that reads real output, not log activity. Respect required permissions before the affected operation; keep other work moving. Preserve existing goals. New projects use `DIR/.rsearch/`; legacy goal documents may be at the root.
3. Run `BIN/okr-check try DIR`. Confirm that the primary check measures a real gap; guardrails may already pass. Fix broken checks (timeout, missing command, invalid numeric output) before `BIN/okr-check lock DIR`. For a locked goal, skip setup. To change it, use `okr-check draft DIR`, edit the draft, then `try` and `lock`. Only use `lock --force` when intentionally relaxing requirements.
4. Run `BIN/rsearch-run DIR --go`. Exit 0 means the sessions and output sampler were started or adopted, not that the goal was met. Respect workspace trust and permission prompts. A run may continue other work while one operation is blocked.
5. Unless declined, schedule one 30-minute CronCreate task for this project: `/rsearch watch DIR created on YYYY-MM-DD`. Report the KRs, session names, how to attach (`claude attach <name>`), pause (`BIN/rsearch-run DIR --stop`) and cancel the schedule.

## Watch once

Read `BIN/rsearch-run DIR --status --json` and the KR table in `STATUS.md`. If paused, start nothing. If `DONE`, report the evidence and cancel this patrol. Otherwise:

- Recover a missing required session or sampler with `--recover --json`. Forward returned `messages` with SendMessage. A failed query is not a dead session. Reserve `--reload` for an explicit owner request at a safe point, never for an automatic patrol or a permission prompt.
- Inspect **each** `health.alerts` entry. The attempt, evidence and `handoff` distinguish an unclaimed failure from an active repair. `SIGNAL_UNKNOWN` means missing evidence, not zero output. A deadline calls for a recheck, not another submission.
- For score, advice or batch changes, use `BIN/rsearch-search context DIR`. Report only what changed or needs attention. Don't block an unattended patrol with an interactive question.

WORKING needs both sessions; STALLED, WAITING and REVIEW need only the advisor. Report status, KRs met, changes and actions in at most five lines (one if unchanged). Do not edit code or rerun checks during a watch. For an active patrol with a creation date at least six days old, replace just that task using CronList, CronDelete and CronCreate with today's date.
