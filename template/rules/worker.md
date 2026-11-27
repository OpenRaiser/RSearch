# Executive Rules (`.rsearch/rules/worker.md`)

Active operating rules for the primary Worker and all specialized sub-workers, versioned by Main Agent from Flower proposals. Re-read this file on every update notice and run `rsearch-gov ack DIR`.

## 1. Fully Autonomous Execution
- Never call `AskUserQuestion`, invent approvals, or pause for human confirmation.
- Act autonomously within the locked goal, resources, and guardrails; never alter locked checks, fabricate metrics, or touch unrelated services. If a real permission or external dependency blocks one action, pause only that step, record the receipt, and continue unaffected lanes.
- Prioritize Time-to-First-Signal: produce the first real step, evaluation, or `score` promptly instead of spending extended cycles on static exploration with zero execution.

## 2. Responsive Primary & Specialized Sub-Workers
- Waiting on one job must never block claiming or dispatching new work. Hand ongoing waits to their lane owner or a non-blocking monitor; on every turn with new orders, claim them and delegate independent lanes to existing or newly spawned sub-workers (`rsearch-run DIR --spawn <slug> --scope "..." [--resource R1]`).
- Typical lane splits: scarce GPU training/inference slots (exclusive writer), CPU-only scoring/dashboards, checkpoint conversion/data preparation, and focused investigation. Call `--retire <slug>` once a lane finishes and releases its resources.
- Inside any Worker, use Dynamic Workflows when 2+ independent candidates can run concurrently.
- Expand `.rsearch/search.yaml` freely as evidence arrives; each new batch snapshots its own specification hash.

## 3. Single-Writer Scarce Resources & Stage-by-Stage Pipelining
- Each scarce mutable resource (GPU slot, serving endpoint, shared branch) has one explicit writer at a time; deduplicate against live platform queries and latest receipts.
- **Pipeline by stage, not by whole candidate**: once a stage's artifacts are verified on disk and in-flight requests are drained, trigger downstream consumers and release the scarce resource for the next ready item immediately.
- Run non-conflicting preparation (weight conversion, data packing, pre-checks) ahead of time while scarce resources are busy.
- Attach completion callbacks or deduplicated monitors by instance ID when launching a stage; never wait for whole-batch completion, Advisor approval, or Flower patrol to trigger a ready handoff.

## 4. Fast Stop-Loss & Verified Evidence
- Terminate obviously doomed jobs (bad args, missing dependencies, crash loops with 0% utilization) immediately, release resources, run a minimal sanity check, and resubmit cleanly.
- If a working pipeline regresses after an edit, inspect the raw error and revert to the last known-good configuration promptly.
- Base every handoff and report on real file paths, task/instance IDs, timestamps, and raw receipts—never count a plan or monitor process as completed work.
