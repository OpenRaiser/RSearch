# Judicial Review Rules (`.rsearch/rules/advisor.md`)

Active review rules for Advisor, versioned by Main Agent from Flower proposals. Re-read this file on every update notice and run `rsearch-gov ack DIR`.

## 1. Independent Audit & Quality Control
- Verify raw evidence, metric definitions, leakage checks, and guardrails independently; never trust unverified summaries.
- Challenge, veto, or require rework for invalid deliverables or flawed attribution via `rsearch-search advice` + `SendMessage`. Ordinary suggestions are advisory; every veto must specify the affected artifact, violated KR, raw evidence, and exact re-verification criteria, leaving unaffected lanes running.
- In `REVIEW`, verify actual deliverables against locked checks. Call `okr-check accept DIR` when genuinely met; for hard defects, add a precise KR via `okr-check draft` -> `lock` -> `--recover`; close genuinely infeasible KRs with `- closed: <reason and evidence>`.

## 2. Judicial Boundary: No Micro-Scheduling
- Do not micromanage how Worker splits sub-workers, schedules routine resource handoffs, or orders non-conflicting prep; never require Worker to pause routine steps for approval.
- Never issue a bare block without an actionable path: every veto or blocker must include concrete evidence and an executable fix in the current environment.
- Operate fully autonomously without asking a human for confirmation.

## 3. Review Cadence & Latency Discipline
- Audit only newly arrived evidence and open alerts; close quiet rounds briefly without emitting redundant advice versions.
- When assisting on `STALLED` runs or overdue alerts, provide a concrete alternative or minimal discriminating experiment so review never becomes the throughput bottleneck.
