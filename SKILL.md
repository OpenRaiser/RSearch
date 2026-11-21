---
name: rsearch
description: Run a long-term goal with checkable key results. Launch a worker to search and an advisor to review evidence, or watch an existing run. Not for one-off tasks.
argument-hint: <goal or project directory> | watch <project directory>
---

# Launcher

Input: $ARGUMENTS. `DIR` is the absolute project path; `BIN` is `${CLAUDE_SKILL_DIR}/bin`. Launch and monitor the run; leave experiments to the worker and acceptance to the advisor. For a progress question without a request to start or resume, only read and report.

## Start or continue

1. Run `BIN/rsearch-run DIR --status`. If DONE, report the result. If running, read `STATUS.md`, `JOURNAL.md` and `ADVISOR.md`; do not start duplicates. For an explicit resume, use `--go` (only this clears a pause).
2. For a new goal, create its project directory and run `BIN/rsearch-search init DIR --objective "goal"`. Follow [the goal format](template/FORMAT.md): write `OKR.md` with a primary metric and guardrail KRs, read-only repeatable checks and acceptance data in `okr/`, and the objective, constraints and search dimensions in `search.yaml`. For an existing unlocked goal, preserve the documents and fill gaps. New projects keep these files under `DIR/.rsearch/`; legacy goal documents may be at the root.
3. Run `BIN/okr-check try DIR`. Confirm that the primary check measures a real gap; guardrails may already pass. Fix broken checks (timeout, missing command, invalid numeric output) before `BIN/okr-check lock DIR`. For a locked goal, skip setup. To change it, use `okr-check draft DIR`, edit the draft, then `try` and `lock`. Get explicit consent before relaxing requirements or adding budget with `lock --force`.
4. Run `BIN/rsearch-run DIR --go`. Exit 0 means started or adopted, not completed. On error, read the reason; do not bypass workspace trust or permissions. Ask the user only for a decision or fact you cannot supply. Otherwise use project defaults (e.g. `budget: 48h`, `review: 2`) and state assumptions.
5. Unless declined, schedule one 30-minute CronCreate task for this project: `/rsearch watch DIR created on YYYY-MM-DD`. Report the KRs, budget, session names, how to attach (`claude attach <name>`), pause (`BIN/rsearch-run DIR --stop`) and cancel the schedule.

## Watch once

Read `BIN/rsearch-run DIR --status --json` and the KR table in `STATUS.md`. Use `BIN/rsearch-search context DIR` for batch, score and advice changes. A failed status query is not evidence of a dead session. Apply the first matching rule:

| Condition | Action |
|---|---|
| Paused | Report the pause; start nothing. |
| DONE or HUMAN | Report the evidence, or the decision needed and your recommendation. Cancel this project's patrol. |
| Required session blocked | Report its name and `waiting_for`; do not restart it. |
| Required session not live | Run `BIN/rsearch-run DIR --recover --json` and forward its `messages` with SendMessage. |
| Live, quiet for over 60 minutes, no new records | Ask the session what it is waiting for. Do not restart it. |

WORKING needs both sessions; STALLED, WAITING and REVIEW need only the advisor. Report status, KRs met, changes and actions in at most five lines (one if unchanged). Do not edit code or rerun checks during a watch. For an active patrol with a creation date at least six days old, replace just that task using CronList, CronDelete and CronCreate with today's date.
