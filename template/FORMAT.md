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
- budget: 48h
- review: 2
```

KR fields:

| Field | Meaning |
|---|---|
| `- check: command` | Required. Runs with bash in the project directory (in the candidate's copy when scoring it). Put scripts in the okr directory and write `"$OKR_DIR/script"` |
| `- target: >= 80` | Optional. Requires exit code 0 and a single number on the last stdout line. Operators: `>= <= == > <`. Without it, exit code 0 means met |
| `- wait: note` | The model cannot move this KR (it waits for an external result). It does not block a stop while unmet |
| `- timeout: 120` | Seconds, default 120. The sum of all KR timeouts must not exceed 1500 |
| `- closed: reason` | Closed: evidence shows it cannot be done. Only a person or the advisor can add it |

Rules:

| Field | Meaning | Default |
|---|---|---|
| `- budget: 48h` | How long this cycle may run at most (m, h, d). When exhausted the status becomes HUMAN. Time when neither session runs does not count | required |
| `- review: 2` | After all KRs are met the advisor accepts; this is the maximum number of extra rounds | 0 (no review) |
| `- stall: 3` | How many consecutive no-progress stop attempts count as stalled (1 to 8) | 3 |
| `- patience: 6h` | How long without progress counts as stalled | 6h |

Four rules for writing KRs:

1. The check command recomputes; it does not read numbers the worker wrote.
2. Put check logic and acceptance data in the okr directory, which is frozen. In the project the worker could change them, or special-case them.
3. Checks are rerun at any time, while the worker is working: they must be read-only and repeatable. Faster is better: every candidate score runs all KRs.
4. A constraint is only checked if it is a guardrail KR. Before locking, confirm with `okr-check try`: every check gives a real value, and goal KRs are not met yet.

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
| STALLED | `stall` consecutive no-progress stop attempts, or no progress for `patience` | advisor unblocks |
| WAITING | Only KRs waiting for external results remain | advisor rechecks when due |
| REVIEW | All KRs met, waiting for acceptance | advisor: `accept`, or lock a new KR that is currently unmet |
| HUMAN | Budget exhausted; the advisor handed it to a person; review rounds exhausted with remaining objections; OKR.md is unusable | person |
| DONE | All met; accepted if review was required | — |

"Progress" means: a KR is met for the first time; a numeric KR gets closer to its target than its previous best; a new advice version exists; a new version is locked.

## Who may do what

| | lock | lock --force | accept | publish advice | --go, --stop |
|---|---|---|---|---|---|
| person (launcher) | ✓ | ✓ | ✓ | ✓ | ✓ |
| advisor | ✓, not in HUMAN | ✗ | ✓, in REVIEW | ✓ | ✗, may `--recover` |
| worker | ✗ | ✗ | ✗ | ✗ | ✗ |

`lock` refuses changes that make the goal easier unless `--force` is given: deleting a KR, relaxing a target, turning a KR into wait, increasing budget / patience / stall, changing review, or a new version that instantly meets a KR that was unmet.

This is a guard against mistakes, not a sandbox: sessions run as your account, and a worker that deliberately uses the shell can still write any file. Check commands are arbitrary shell: whoever can lock can execute commands on this machine.
