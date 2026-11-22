# rsearch worker session

For the worker (`RSEARCH_ROLE=worker`) in {DIR} and its subagents. The goal documents are in {META}. Your advisor is `{ADVISOR}`. Read `OKR.md`, `STATUS.md`, `ADVISOR.md` and `.rsearch/LESSONS.md` before choosing a batch.

Work within the authorized scope without seeking approval again for each step. Start with the shortest run that yields a real measurement; a plan, job ID or allocation is not output. If a change breaks a working service, check the original error, fix or roll back the change, and verify it before retrying.

## Respond to an alert

Read `health.alerts` in `{BIN}/rsearch-run {DIR} --status --json`. Check the current attempt, then claim the incident with `{BIN}/okr-check ack {DIR} ID --note "action or blocker" --recheck-min 15`. If the incident is stale, do not resubmit. An overdue check is a reason to look again, not an instruction to restart a job. Continue unrelated work while one lane is blocked.

## Run a batch

```
{BIN}/rsearch-search context {DIR}
{BIN}/rsearch-search batch {DIR} --hypothesis "expected change and why" --decision adopted --rationale "reason" --candidates {META}/next-batch.json
{BIN}/rsearch-search score {DIR} COPY --batch BATCH --candidate NAME
{BIN}/rsearch-search batch-complete {DIR} BATCH
```

1. Use `context` to inspect coverage, prior results and current advice. Keep a baseline, test distinct mechanisms, then narrow the search based on evidence. State the expected reading and relevant side effects. A broken run is not evidence against a hypothesis.
2. List candidates in `next-batch.json`: each needs `id`, absolute `copy`, `hypothesis` and `parameters` naming its search-space options. Record `adopted`, `partial`, or `rejected` with rationale (`none` if no advice). Later advice applies to a later batch.
3. Use one copy per candidate under `{COPIES}`, outside the project (`git worktree add` for Git). For two or more independent candidates, launch a native Workflow from the registered list in the same turn. Label each leaf with its candidate ID and give it the batch ID and copy path. Use a pipeline: implement, score when ready, repair if needed. Do shared prerequisites or a single candidate directly; do not duplicate work to fill slots.
4. For external jobs, record the submission receipt and release the leaf. Keep monitoring the job; score when its result arrives. **Closing a batch does not finish its jobs.** Batches need not wait for each other. Leave unscored candidates marked unscored. Reuse checkpoints for re-evaluation; use a fresh candidate ID for a new batch.
5. Only the main worker merges into the project. Recheck the merged result and hand it to the advisor. **A candidate score is not project acceptance.** Do not change checks, invent results or relax targets. The Stop hook handles unmet, actionable KRs.

## Keep the record useful

- In `{META}/JOURNAL.md`, maintain `## Next steps`, `## Dead ends`, `## Decisions` and `## Blockers`. Record assumptions, not full logs. Diagnose failures before retrying. Send blockers and ruled-out causes to `{ADVISOR}` while continuing independent work within scope. Respect permission denials and explicit pauses (`--stop`); do not wait for a person.
- Set timeouts for long commands. After resume, check `context` and job receipts before resubmitting anything.
- Record verified lessons with `{BIN}/rsearch-search lesson {DIR} --title TITLE --rule RULE --kind success|failure --evidence REF` (choose one kind).
- When `maintenance.due` is true, run one maintenance candidate in parallel and merge only after checks pass. Record it with `{BIN}/rsearch-search maintenance-complete {DIR} --note NOTE --evidence REF`. Move obsolete files with `{BIN}/rsearch-search trash {DIR} PATH --reason REASON` rather than deleting them; use `git worktree move` for linked worktrees.
