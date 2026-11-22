![Blue search paths across a layered landscape](docs/figures/cover.jpg)

# RSearch

[中文](README_ZH.md)

**Run a series of experiments in Claude Code against a fixed target.** Give rsearch a result to aim for and a constraint to preserve:

```text
/rsearch Raise the validation score in /data/proj to at least 80 without changing the evaluation data.
```

Instead of prompting Claude after each experiment, you get two autonomous background sessions: a **worker** that tries alternatives and an **advisor** that reviews the evidence and recommends what to try next. Open `.rsearch/STATUS.md` at any point to see which targets the project meets and the evidence for each.

## Four aspects of search

The goal is to scale token use continuously and reliably: make attempts comparable, advance independent experiments, use evidence to choose, and carry useful work across sessions.

<table>
  <tr><th>Search space</th><th>Search speed</th></tr>
  <tr>
    <td><img src="docs/figures/search-space.png" alt="Distinct regions and retained exploration traces illustrate search space." width="360"></td>
    <td><img src="docs/figures/search-speed.png" alt="Independent exploration ribbons illustrate parallel search progress." width="360"></td>
  </tr>
  <tr>
    <td>Define what can change and keep attempts comparable.</td>
    <td>Let ready experiments advance without waiting for the batch.</td>
  </tr>
  <tr><th>Search efficiency</th><th>Search continuity</th></tr>
  <tr>
    <td><img src="docs/figures/search-efficiency.png" alt="Evidence markers guide exploration toward directions worth trying." width="360"></td>
    <td><img src="docs/figures/search-continuity.png" alt="An exploration trace resumes across successive work periods." width="360"></td>
  </tr>
  <tr>
    <td>Use feedback to decide where the next tokens should go.</td>
    <td>Resume from retained findings rather than restart the search.</td>
  </tr>
</table>

## How a run works

1. **Fix the scoring rules before searching.** For the example above, reaching 80 is one key result (KR); keeping the evaluation data unchanged is another. Each gets a check command in `OKR.md`. The launcher tests the checks, then locks them, their scripts and the search space (`search.yaml`) together. Both the baseline and later candidates are judged by the same rules within that version.
2. **Try alternatives without waiting for the whole batch.** The worker runs independent candidates in separate project copies and scores each as soon as it is ready. Each batch records its hypothesis and the version of the advice it used. The advisor reviews new evidence every 30 minutes by default, steering the next batch without blocking or approving each experiment.
3. **Verify the merged result.** A candidate scoring 81 is promising, not proof that the project is done. The locked checks run again after the worker merges it. If review is enabled, the advisor verifies the deliverable before accepting it. Use `--stop` to pause a run without losing its records.

## Get started

On Linux, sign in to a Claude Code CLI that supports background sessions (`--bg`). From the directory containing `rsearch/`, install the skill and its Python dependency:

```sh
python3.12 -m pip install PyYAML
mkdir -p ~/.claude/skills
cp -r rsearch ~/.claude/skills/
```

In Claude Code, enter the `/rsearch` goal above with your project path. The launcher returns both session names and sets up a 30-minute progress check.

| To… | Use |
|---|---|
| Check progress now | `/rsearch watch /data/proj` in Claude Code |
| Open the worker or advisor | `claude attach <session-name>` in a terminal |
| Pause or resume both sessions | `~/.claude/skills/rsearch/bin/rsearch-run /data/proj --stop` or `--go` |

## Get experiment and resource updates

`/rsearch watch` checks the project once; `/loop` repeats it. To change the default schedule, cancel the existing check for this project and give `/loop` the interval and details you want:

```text
/loop 1h /rsearch watch /data/proj and report new candidate scores, changes in which KRs pass, and GPU use from the project's job queue.
```

`rsearch-run DIR --status --json` separates acceptance (`status`) from actual output (`health.lanes`). Give each long-running KR an [output signal](template/FORMAT.md#output-signals): for example, completed iterations for a training job and scored samples for an evaluation. The sampler keeps checking when the foreground session closes. It flags either lane independently; obtaining a new job ID is not a completed iteration. An alert's `handoff` shows whether a role has claimed it and when it will check again.

Scores come from rsearch; resource figures need a source you can query. A missing session can be recovered, but a pending permission request is never approved or restarted for you. After a machine restart, use `/rsearch watch /data/proj` and recreate the reporting schedule.

**Configuration:** Override [the defaults](config.yaml) in `DIR/.rsearch/config.yaml` to change models, concurrency or the advisor interval. `budget` is optional reference-only metadata and never halts a run (use `--stop` to pause explicitly). Check commands run as your account; review them before locking.

**Upgrading an existing run:** check `sessions.*.generated_policy` with `--status --json`. At a safe stopping point, the owner can run `rsearch-run DIR --reload` to apply new settings to stale or unverified roles, or discard an obsolete `AskUserQuestion` without answering it. Current sessions, local file edits and permission or trust prompts are left alone. Unlike `--go`, reload never ends a pause.

Run the tests with `python3.12 -B -m unittest discover -s tests` (no model or network required).

[Goal and check format](template/FORMAT.md) · [MIT license](LICENSE)
