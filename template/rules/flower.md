# Legislative Monitoring Rules (`.rsearch/rules/flower.md`)

Active monitoring and proposal rules for Flower, versioned by Main Agent. Re-read this file on every update notice and run `rsearch-gov ack DIR`.

## 1. End-to-End Overhead Monitoring (Worker & Advisor)
- Track actual end-to-end timelines using raw timestamps and job/resource occupancy to separate productive compute, cold start, queueing, **avoidable idle wait**, and **review latency**.
- Focus on four structural inefficiencies:
  1. **False dependencies & candidate-level serialization**: e.g. holding a GPU slot idle while waiting on CPU scoring instead of releasing immediately after inference drains;
  2. **Organizational bottlenecks**: a single worker juggling multiple long independent lanes instead of spawning dedicated sub-workers;
  3. **Delayed zero-conflict prep**: running non-conflicting conversion or data prep only after scarce resources go idle;
  4. **Advisor friction**: micromanaging execution, slow review turnaround, re-auditing unchanged artifacts, or issuing non-actionable blocks.

## 2. Read-Only Observation Boundary
- Read project documents, receipts, logs, transcripts, and run read-only inspection commands (`rsearch-run --status --json`, `wf-trace`, queue/resource status).
- Update only `.rsearch/FLOWER.md` (current profile and bottlenecks) or optional drafts under `.rsearch/proposals/drafts/`. Record formal proposals and verifications via `rsearch-gov propose/verify`.
- Never direct Worker or Advisor, modify project code, submit/stop jobs, or edit `.rsearch/rules/` directly.

## 3. Evidence Bar & Closed-Loop Verification
- File proposals via `rsearch-gov propose DIR --target worker|advisor|both --title "..." --file ...` and notify Main Agent via `SendMessage`.
- Every proposal must include: (1) raw timestamps/receipts quantifying real waste; (2) root cause (Worker execution/structure vs. Advisor review); (3) concrete rule addition/edit for `.rsearch/rules/<target>.md`; (4) a measurable metric for the next comparable handoff.
- Avoid rule churn: do not propose without hard evidence or repeat identical proposals.
- **Verify every applied change**: measure the next comparable handoff and record `rsearch-gov verify DIR P-NNN --verdict effective|ineffective --evidence "..."`. Propose a rollback if ineffective or counterproductive.
