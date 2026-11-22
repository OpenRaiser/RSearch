![蓝色搜索路径穿过层叠的等高线](docs/figures/cover.jpg)

# RSearch

[English](README.md)

**让 Claude Code 围绕一个明确的目标连续做实验。** 告诉 rsearch 想达到什么结果，以及哪些条件不能改：

```text
/rsearch 把 /data/proj 的验证集分数提到至少 80，评测数据不能改。
```

你不用在每轮实验结束后再催一次。后台有两个全自动会话：**worker** 负责试方案，**advisor** 负责看证据、建议下一轮试什么。随时打开 `.rsearch/STATUS.md`，就能看到项目目前达到了哪些目标，以及每项结论的证据。

## 搜索的四个方面

核心目标是持续、稳定地 scaling tokens：让尝试可比较，让独立实验及时推进，让证据指导下一步，并让探索跨会话接续。

<table>
  <tr><th>搜索空间</th><th>搜索速度</th></tr>
  <tr>
    <td><img src="docs/figures/search-space.png" alt="不同候选区域与已有探索痕迹，表现搜索空间。" width="360"></td>
    <td><img src="docs/figures/search-speed.png" alt="多条独立推进的探索轨迹，表现搜索速度。" width="360"></td>
  </tr>
  <tr>
    <td>明确允许改什么，保留共同的比较条件。</td>
    <td>独立尝试谁就绪谁推进，不等待整批齐活。</td>
  </tr>
  <tr><th>搜索效率</th><th>搜索持续性</th></tr>
  <tr>
    <td><img src="docs/figures/search-efficiency.png" alt="证据线索帮助选择值得继续探索的方向。" width="360"></td>
    <td><img src="docs/figures/search-continuity.png" alt="探索轨迹跨过工作边界，从已有位置接续。" width="360"></td>
  </tr>
  <tr>
    <td>根据反馈决定下一批 token 投入哪里。</td>
    <td>保留已有发现，下一会话不用从头开始。</td>
  </tr>
</table>

## 一次实验是怎么跑的

1. **先定评分规则，再试方案。** 在上面的例子里，「分数至少 80」是一条关键结果（KR），「评测数据不变」是另一条。每条 KR 在 `OKR.md` 里都有一条检查命令。启动者先试跑检查，再把目标、检查脚本和搜索空间（`search.yaml`）一起锁定。同一版本内，基线和后续候选都用同一把尺子衡量。
2. **独立方案并行做，谁做完就先评谁。** worker 在不同的项目副本里做实验，不必等整批结束。每批都记录要验证的假设，以及参考了哪一版建议。advisor 默认每 30 分钟看一次新证据，可以据此调整下一批方向，不必阻塞或逐个审批实验。
3. **验收合并后的结果。** 某个候选拿到 81 分，只说明它值得合并。改动合回项目后，还要重跑锁定的检查。如果启用了验收，advisor 会核对实际产物再接受。使用 `--stop` 可以暂停任务，已有记录会保留。

## 开始使用

在 Linux 上登录支持后台会话（`--bg`）的 Claude Code，然后在包含 `rsearch/` 的目录安装技能和 Python 依赖：

```sh
python3.12 -m pip install PyYAML
mkdir -p ~/.claude/skills
cp -r rsearch ~/.claude/skills/
```

回到 Claude Code，把开头 `/rsearch` 指令里的路径换成你的项目目录即可。启动者会告诉你两个会话的名字，并建好每 30 分钟一次的巡检。

| 想做什么 | 怎么做 |
|---|---|
| 现在看一次进展 | 在 Claude Code 输入 `/rsearch watch /data/proj` |
| 进入 worker 或 advisor 会话 | 在终端运行 `claude attach <会话名>` |
| 暂停或继续两个会话 | `~/.claude/skills/rsearch/bin/rsearch-run /data/proj --stop` 或 `--go` |

## 定期汇报实验结果和资源占用

`/rsearch watch` 只查一次，交给 `/loop` 就能定期查。要替换默认巡检，先取消这个项目原有的巡检，再写明间隔和想看的内容：

```text
/loop 1h /rsearch watch /data/proj，汇报新增的候选成绩、哪些 KR 的达标情况有变化，并从项目作业队列查询 GPU 占用。
```

`rsearch-run DIR --status --json` 把验收状态（`status`）与实际产出（`health.lanes`）分开。给独立长任务各写一条[进度探针](template/FORMAT.md#output-signals)，例如训练看已完成步数，评测看已评分样本数。关闭前台后，后台仍逐条采样：训练在跑不会掩盖评测停滞，新作业 ID 也不算跑出了一步。告警的 `handoff` 记录谁已接手、何时复查。

成绩来自 rsearch；资源用量需要可查询的数据源。退出的会话可以恢复，但不会替你批准权限请求，也不会靠重启绕过它。机器重启后，运行 `/rsearch watch /data/proj` 并重建汇报计划。

**配置：** 在 `DIR/.rsearch/config.yaml` 覆盖[默认配置](config.yaml)，可以调整模型、并发上限和 advisor 巡检间隔。`budget` 为可选参考时长，仅用于展示，不会中断任务（如需暂停请显式运行 `--stop`）。检查命令以你的账号执行，锁定前请确认命令内容。

**升级已有任务：** 用 `--status --json` 查看 `sessions.*.generated_policy`。在适合中断会话的时候，启动者可运行 `rsearch-run DIR --reload`，让策略过时或加载状态未核实的角色使用新设置，或退出旧版遗留的 `AskUserQuestion`。它不会代答、覆盖手改文件、绕过权限或工作区信任提示，也不解除暂停。已加载当前设置且无需处理的会话不重启。

测试命令：`python3.12 -B -m unittest discover -s tests`，无需模型或网络。

[目标与检查格式](template/FORMAT.md) · [MIT 许可证](LICENSE)
