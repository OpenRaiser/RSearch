# RSearch

Run continuous experiments against a fixed, verifiable goal. · [中文](README_ZH.md)

![Blue search paths across a layered landscape](docs/figures/cover.jpg)

Give RSearch a target and the constraints that must hold:

```text
/rsearch Raise the validation score in /data/proj to at least 80 without changing the evaluation data.
```

RSearch stays as simple as possible by reusing what Claude Code already provides. The window where you run `/rsearch` acts as **Main** (locking goals, dispatching work, approving rule edits), coordinating three background sessions: **Worker** runs experiments, **Advisor** audits evidence and accepts results, and **Flower** tracks overhead and proposes process fixes.

## Four aspects of search

The goal is to scale tokens steadily over hours or days, which comes down to four things:

<table>
  <tr><th>Search space</th><th>Search speed</th></tr>
  <tr>
    <td><img src="docs/figures/search-space.png" alt="Distinct regions and retained exploration traces illustrate search space." width="360"></td>
    <td><img src="docs/figures/search-speed.png" alt="Independent exploration ribbons illustrate parallel search progress." width="360"></td>
  </tr>
  <tr>
    <td valign="top">Lock <code>OKR.md</code> to keep the scoring ruler fixed while leaving <code>search.yaml</code> open to new dimensions, with per-batch snapshots and isolated scoring.</td>
    <td valign="top">Keep the primary Worker non-blocking, delegate independent long lanes to dedicated sub-workers, and run candidates in parallel with Dynamic Workflows.</td>
  </tr>
  <tr><th>Search efficiency</th><th>Search continuity</th></tr>
  <tr>
    <td><img src="docs/figures/search-efficiency.png" alt="Evidence markers guide exploration toward directions worth trying." width="360"></td>
    <td><img src="docs/figures/search-continuity.png" alt="An exploration trace resumes across successive work periods." width="360"></td>
  </tr>
  <tr>
    <td valign="top">Run Advisor on a stronger model to audit plans against raw evidence, catch mistakes early, and steer toward better directions.</td>
    <td valign="top">Flower tracks idle waits and review delays across Worker and Advisor to refine rules; all state lives on disk for cross-session resume and auto-recovery.</td>
  </tr>
</table>

## Roles

| Role | Decides | Never does |
|---|---|---|
| **Main** (launch window) | Locks goals, dispatches/revises tasks, approves rule edits, recovers sessions | Does not run experiments or block waiting in the foreground |
| **Worker** (primary + sub-workers) | Expands the search space, delegates long lanes to sub-workers, runs experiments and files receipts | Cannot edit locked checks or rules, cannot self-accept |
| **Advisor** (strong background model) | Audits raw evidence, recommends directions, vetoes invalid artifacts, runs final acceptance | Does not micromanage routine scheduling |
| **Flower** (efficiency observer) | Measures Worker & Advisor idle wait and review latency, proposes rule edits to Main and verifies impact | Does not direct execution or modify jobs/rules directly |

## Get started

Copy `rsearch` into Claude Code's skills directory (the helper scripts currently require Linux, Python 3.12, and `PyYAML`):

```sh
mkdir -p ~/.claude/skills
cp -r rsearch ~/.claude/skills/
```

Then start a run in Claude Code with `/rsearch`, naming the project path, target, and constraints:

```text
/rsearch Raise the validation score in /data/proj to at least 80 without changing the evaluation data.
```

Day-to-day interaction happens in Claude Code; the underlying status, work, and governance scripts are called by the agents themselves:

- **Check progress**: Ask in the launch window, or run `/rsearch watch /data/proj` (pair with `/loop` for periodic updates).
- **Steer mid-run**: Share new ideas, adjust constraints, or pause/resume directly in the Main window.
- **Inspect a background session** (optional): Run `claude attach <session-name>` in a terminal.

To override models, patrol intervals, or concurrency per project, edit `DIR/.rsearch/config.yaml` (defaults in [config.yaml](config.yaml)). Check commands run as your account; review them before locking.

[Goal & governance format](template/FORMAT.md) · [MIT license](LICENSE)
