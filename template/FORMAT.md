# rsearch: how to write a goal

A goal is three things under `.rsearch/` in the project. `okr-check lock` freezes them together into one version:

| File | Content |
|---|---|
| `OKR.md` | Objective, KRs (each with a check command), rules |
| `okr/` | Check scripts and acceptance data |
| `search.yaml` | Search spec: what to optimize, constraints, search space |

After locking, checks run only from the frozen version. The project's `OKR.md` and `search.yaml` are replaced by copies of the locked version; `okr/` is not, so editing it has no effect.
To change the next version: `okr-check draft DIR` gives you the draft directory; edit there (`OKR.md`, `okr/`, `search.json`), pre-check with `okr-check try DIR`, then apply with `okr-check lock DIR`.

Old projects that only have `OKR.md` at the root: goal documents stay at the root, state lives in `~/.rsearch`, everything else is the same.

## OKR.md

```markdown
# OKR

## Objective
One sentence: for whom, what, and to what level.

## KR1 validation score
- check: `python3.12 "$OKR_DIR/score.py"`
- target: >= 80

## KR2 no old test lost
- check: `bash "$OKR_DIR/guard.sh"`

## Rules
- review: 2
```

KR fields:

| Field | Meaning |
|---|---|
| `- check: command` | Required. Runs with bash in the project directory (in the candidate's copy when scoring it). Put scripts in the okr directory and write `"$OKR_DIR/script"` |
| `- target: >= 80` | Optional. Requires exit code 0 and a single number on the last stdout line. Operators: `>= <= == > <`. Without it, exit code 0 means met |
| `- signal: command` | Optional read-only progress probe, separate from acceptance and candidate scoring. See [Output signals](#output-signals). |
| `- wait: note` | The model cannot move this KR (it waits for an external result). It does not block a stop while unmet |
| `- timeout: 120` | Seconds, default 120. The sum of all KR timeouts must not exceed 1500 |
| `- closed: reason` | Closed: evidence shows it cannot be done. Only the owner or the advisor can add it |

Rules:

| Field | Meaning | Default |
|---|---|---|
| `- budget: 48h` | Optional reference runtime (m, h, d). Shown in `STATUS.md` alongside elapsed time; **never halts the run**. Time when neither session runs does not count | none (optional) |
| `- review: 2` | After all KRs are met the advisor accepts; reference number of extra rounds (advisory soft note if exceeded; never halts) | 0 (no review) |
| `- stall: 3` | How many consecutive no-progress stop attempts count as stalled (1 to 8) | 3 |
| `- patience: 6h` | How long without progress counts as stalled | 6h |

Six rules for writing KRs:

1. The check command recomputes; it does not read numbers the worker wrote.
2. Put check logic and acceptance data in the okr directory, which is frozen. In the project the worker could change them, or special-case them.
3. Checks are rerun at any time, while the worker is working: they must be read-only and repeatable. Faster is better: every candidate score runs all KRs.
4. A constraint is only checked if it is a guardrail KR. Before locking, confirm with `okr-check try`: every check gives a real value, and goal KRs are not met yet.
5. Include observable staged/numeric progress KRs (e.g., runnable baseline score or best achieved metric) rather than only a single distant binary pass/fail check, so real progress is visible early and stall detection works cleanly.
6. Do not invent approvals. If an operation really requires permission, verify it **before** that operation. Record the dependency and continue independent work.

## Output signals

Add `- signal: python3.12 "$OKR_DIR/progress.py"` to each independent, long-running KR. Guardrails don't need signals. The sampler runs the frozen command from the project root with a five-second limit. It does not score candidates or change acceptance. If no KR declares a signal, the sampler reuses the KR checks at a lower frequency; a final pass/fail check cannot reveal intermediate steps.

Print a nonnegative count on the last line, or a JSON receipt:

```json
{"count": 12, "state": "running", "attempt": "job-2", "since": 1700000000, "evidence": "receipts/job-2.json"}
```

Use the job's own receipts. `since` is the transition time in Unix seconds, not the poll time. `queued`, `running`, `succeeded`, `failed` and `blocked` require an attempt ID and evidence. `observed` needs only a measurement. For missing evidence use `{"state":"unknown","count":null,"detail":"result file unavailable"}`. Use `metrics` for separate counters and `scope` when their units or baseline change (e.g. pilot vs. full run).

A resumable attempt need not get a new ID to clear a failure: a verified increase in the same scope, a newer running transition, or a completion receipt suffices. A replacement needs a newer execution receipt. A queued replacement clears the repair alert but adds no output. Counts alone cannot release a permission hold.

`health.alerts` reports failed attempts immediately and flags a lane with no new output after 60 minutes. After 15 minutes, recheck the receipt and responder; do not retry automatically. A role claims a current alert with `okr-check ack DIR ID --note "action or blocker" --recheck-min 15`. This records ownership, not recovery. `PAUSED`, `REVIEW` and `DONE` dispatch no work.

## search.yaml

```yaml
objective:
  description: Raise the validation score
  maximize: validation_score        # name of the main metric; use minimize to minimize
  constraints:                      # declaration only. Enforced constraints belong in guardrail KRs
    - evaluation data is fixed
search_space:                       # dimension: [option, option]
  data_pipeline: [baseline, dedup, reweight]
  training: [adamw, sgd]
evaluation:
  primary_kr: KR1                   # which KR's check gives the main metric; default KR1
maintenance:
  every_batches: 5                  # schedule code maintenance every N batches; default 5, 0 = never
```

- Each candidate records its position in the space in `parameters`, for example `{"data_pipeline": "dedup", "training": "sgd"}`. The `coverage` of `rsearch-search context` shows how many times each option was tried.
- Comparing candidates: those that meet all other KRs (guardrails) come first, then the direction of the main metric. Compare only within one locked version and one search spec.
- To widen the search space: add dimensions or options in the draft, then lock.

## Status

| Status | Meaning | Who takes over |
|---|---|---|
| WORKING | A KR the worker can move is unmet. A stop attempt is blocked | worker |
| STALLED | `stall` consecutive no-progress stop attempts, no progress for `patience`, or `OKR.md` is unusable | advisor unblocks (or repairs draft and re-locks) |
| WAITING | Only KRs waiting for external results remain | advisor rechecks when due |
| REVIEW | All KRs met, waiting for acceptance | advisor: `accept`, or lock a new KR that is currently unmet |
| DONE | All met; accepted if review was required | — |

"Real KR progress" means: a KR is met for the first time, or a numeric KR gets closer to its target than its previous best. Publishing new advice unblocks `STALLED`, but advice chatter during `WORKING` never resets `patience`/`stall` clocks; locking a new version resets `progress` (not `real_progress` unless `--new-cycle`).

## Who may do what

| | lock | lock --force | accept | publish advice | --go, --stop, --reload |
|---|---|---|---|---|---|
| owner (launcher) | ✓ | ✓ | ✓ | ✓ | ✓ |
| advisor | ✓ | ✗ | ✓, in REVIEW | ✓ | ✗, may `--recover` |
| worker | ✗ | ✗ | ✗ | ✗ | ✗ |

`lock` refuses changes that make the goal easier unless `--force` is given: deleting a KR, relaxing a target, turning a KR into wait, increasing `patience` or `stall`, lowering `review`, or a new version that instantly meets a KR that was unmet.

This is a guard against mistakes, not a sandbox: sessions run as your account, and a worker that deliberately uses the shell can still write any file. Check commands are arbitrary shell: whoever can lock can execute commands on this machine.
