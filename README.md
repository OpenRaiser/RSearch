# RSearch

[中文](README_ZH.md)

**Run a series of experiments in Claude Code against a fixed target.** Give rsearch a result to aim for and a constraint to preserve:

```text
/rsearch Raise the validation score in /data/proj to at least 80 without changing the evaluation data. Budget: 3 days.
```

Instead of prompting Claude after each experiment, you get two background sessions: a **worker** that tries alternatives and an **advisor** that reviews the evidence and recommends what to try next. Open `.rsearch/STATUS.md` at any point to see which targets the project meets and the evidence for each.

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

Generated concept illustrations, not measured trajectories or performance results. [Image provenance](docs/figures/NOTICE.md).

## How a run works

1. **Fix the scoring rules before searching.** For the example above, reaching 80 is one key result (KR); keeping the evaluation data unchanged is another. Each gets a check command in `OKR.md`. The launcher tests the checks, then locks them, their scripts and the search space (`search.yaml`) together. Both the baseline and later candidates are judged by the same rules within that version.
2. **Try alternatives without waiting for the whole batch.** The worker runs independent candidates in separate project copies and scores each as soon as it is ready. Each batch records its hypothesis and the version of the advice it used. The advisor reviews new evidence every 30 minutes by default, so it can steer the next batch without approving each experiment.
3. **Verify the project, not just the best score.** A candidate scoring 81 is promising, not proof that the project is done. The worker merges the change and the locked checks run on the project itself. A Stop hook blocks an early finish while there is work the worker can do. If review is enabled, the advisor inspects the deliverable; accepting it reruns the checks. If the budget runs out first, the run reports `HUMAN`, not `DONE`.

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

Scores come from rsearch; resource figures need a source Claude can query. The advisor can recover a missing worker, and the foreground watch can recover either session when needed. Closing your foreground session stops **its reports**, not the two background sessions. After a machine restart, run `/rsearch watch /data/proj` to recover the run, then recreate the schedule.

**Configuration:** Override [the defaults](config.yaml) in `DIR/.rsearch/config.yaml` to change models, concurrency or the advisor interval. `budget` limits run time, not API spend. Check commands run as your account; review them before locking.

[Goal and check format](template/FORMAT.md) · [MIT license](LICENSE)
