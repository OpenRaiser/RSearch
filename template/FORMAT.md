# RSearch Goal & Governance Format

A project stores its constitution, working rules, and search spec under `.rsearch/`:

| Path | Role | Who edits |
|---|---|---|
| `OKR.md`, `okr/` | **Constitution**: objective, KRs, operational guards, rules, and check scripts. Frozen by `okr-check lock` with SHA-256 `manifest.json` and read-only bits | Main Agent / Advisor (via `draft -> try -> lock`) |
| `rules/{worker,advisor,flower}.md` | **Working rules**: operational norms, versioned and hot-reloaded without restarting sessions | Main Agent (via `rsearch-gov apply`, proposed by Flower) |
| `search.yaml` | **Search space**: optimization direction, dimensions, and options. Snapshotted per batch | Worker may expand freely |

After locking, checks run exclusively from the frozen gate (`$OKR_DIR`). To revise a locked goal: `okr-check draft DIR` prints the editable draft directory; edit `OKR.md` and `okr/`, verify with `okr-check try DIR`, and lock with `okr-check lock DIR`.

Legacy projects with `OKR.md` at the project root keep goal documents at the root and state in `~/.rsearch`.

## OKR.md

```markdown
# OKR

## Objective
One sentence: for whom, what, and to what level.

## KR1 validation score
- check: `python3.12 "$OKR_DIR/score.py"`
- signal: `python3.12 "$OKR_DIR/progress.py"`
- target: >= 80

## KR2 no regression on held-out suite
- check: `bash "$OKR_DIR/guard.sh"`

## Guard1 free disk GB
- check: `python3.12 "$OKR_DIR/disk_free.py"`
- target: >= 20
- interval: 300
- severity: alarm

## Rules
- stall: 3
- patience: 6h
- review: 2
```

### KR Fields

| Field | Meaning |
|---|---|
| `- check: command` | Required. Runs with `bash -c` from the project root (or candidate copy during `score`). Store scripts in `okr/` and reference `"$OKR_DIR/script"`. |
| `- target: >= 80` | Optional. Requires exit 0 and a single finite number on the last stdout line (`>= <= == > <`). Without it, exit 0 means met. |
| `- signal: command` | Optional read-only progress probe (5s timeout), separate from acceptance and scoring. See [Output signals](#output-signals). |
| `- wait: note` | External dependency the worker cannot move; does not block worker stops while unmet. |
| `- timeout: 120` | Seconds (default 120). Total timeout of all active KRs + guards must not exceed 1500s. |
| `- closed: reason` | Retired with evidence that it is infeasible. Only Main Agent or Advisor may add it. |

### Optional Operational Guards (`## GuardN` / `## GN`)

Continuous SLA checks sampled during the run without blocking `DONE`:
- `- check:` (required), `- target:` (optional), `- timeout:` (default 30s), `- interval:` (default 300s), `- severity: alarm|warn` (default `alarm`), `- closed: reason`.
- `severity: alarm` emits `GUARD_BREACH` alerts while failing and clears automatically on recovery.
- Deleting a guard, relaxing its target, or downgrading `alarm -> warn` is refused by `okr-check lock` unless `--force` is passed by Main Agent.

### Rules

| Field | Meaning | Default |
|---|---|---|
| `- budget: 48h` | Optional reference runtime (`m`, `h`, `d`). Informational only in `STATUS.md`; **never halts the run**. | none |
| `- review: 2` | Independent Advisor acceptance in `REVIEW` (reference extra rounds; soft note only, never halts). | 0 (template defaults to 2) |
| `- stall: 3` | Consecutive no-progress stop attempts before `STALLED` (1 to 8). | 3 |
| `- patience: 6h` | Quiet duration without progress before `STALLED`. | 6h |

## Output Signals

Attach `- signal:` to each independent long-running KR. Print a nonnegative number on the last stdout line, or a JSON receipt:

```json
{"count": 12, "state": "running", "attempt": "arm-2", "since": 1700000000, "evidence": "receipts/arm-2.json", "metrics": {"inferred": 12, "judged": 4}, "waiting_on": ["KR1"]}
```

- `since`: Unix timestamp of the state transition (not poll time).
- `queued`, `running`, `succeeded`, `failed`, `blocked` require `attempt` and `evidence`.
- Missing evidence: `{"state": "unknown", "count": null, "detail": "receipt unavailable"}`.
- Per-`(scope, attempt)` and per-metric high-water marks allow multi-arm runs and multi-stage pipelines to advance the quiet clock without treating a queued `count: 0` restart as real output.
- `waiting_on`: optional upstream KR ID(s); if an upstream lane is healthy and open, this lane reports `WAITING_UPSTREAM` instead of false `NO_OUTPUT`.
- Claim an alert via `okr-check ack DIR ID --note "action or blocker" --recheck-min 15` (1–240 min; Advisor may pass `--handback` to return ownership to Worker after review).

## Status & Roles

| Status | Meaning | Required Sessions |
|---|---|---|
| `WORKING` | Unmet worker-movable KRs remain | Worker (+ active sub-workers), Advisor, Flower |
| `STALLED` | `stall` consecutive stops or `patience` exceeded | Advisor, Flower |
| `WAITING` | Only external `wait` KRs remain | Advisor, Flower |
| `REVIEW` | All KRs met; awaiting Advisor acceptance | Advisor, Flower |
| `DONE` | All met (and accepted if `review > 0`) | None |

## Permissions Matrix

| Action | Main Agent | Worker (Primary) | Sub-Worker | Advisor | Flower |
|---|---|---|---|---|---|
| `okr-check lock` | ✓ (incl. `--force`) | ✗ | ✗ | ✓ (no `--force`) | ✗ |
| `okr-check accept` | ✓ | ✗ | ✗ | ✓ (in `REVIEW`) | ✗ |
| `rsearch-gov apply / reject` | ✓ | ✗ | ✗ | ✗ | ✗ |
| `rsearch-gov propose / verify` | ✓ | ✗ | ✗ | ✗ | ✓ |
| `rsearch-work offer / amend / cancel / transfer` | ✓ | ✗ | ✗ | ✗ | ✗ |
| `rsearch-work claim / report / ack-event` | ✗ | ✓ | ✗ | ✗ | ✗ |
| `rsearch-run --spawn / --retire` | ✗ | ✓ | ✗ | ✗ | ✗ |
| `rsearch-run --go / --stop / --reload / --stage-worker` | ✓ | ✗ | ✗ | ✗ | ✗ |
| `rsearch-run --recover` | ✓ | ✗ | ✗ | ✓ | ✗ |
| `rsearch-search advice` | ✓ | ✗ | ✗ | ✓ | ✗ |
