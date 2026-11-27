# RSearch

围绕一个明确、可验证的目标，让 Agent 连续做实验。 · [English](README.md)

![蓝色搜索路径穿过层叠的等高线](docs/figures/cover.jpg)

告诉 RSearch 想达到什么结果，以及哪些条件不能动：

```text
/rsearch 把 /data/proj 的验证集分数提到至少 80，评测数据不能改。
```

RSearch 尽量简单，直接复用 Claude Code 已有的能力。发起 `/rsearch` 的窗口作为 **Main** 负责锁目标、派任务和管规则，后台跑着三个会话：**Worker** 试方案，**Advisor** 审证据并验收，**Flower** 盯耗时并提流程改进。

## 搜索的四个方面

想让搜索持续、稳定地 scaling tokens，关键是做好下面四件事：

<table>
  <tr><th>搜索空间</th><th>搜索速度</th></tr>
  <tr>
    <td><img src="docs/figures/search-space.png" alt="不同候选区域与已有探索痕迹，表现搜索空间。" width="360"></td>
    <td><img src="docs/figures/search-speed.png" alt="多条独立推进的探索轨迹，表现搜索速度。" width="360"></td>
  </tr>
  <tr>
    <td valign="top">锁定 <code>OKR.md</code> 保证评分尺子不变，放开 <code>search.yaml</code> 允许随时扩展维度，每批保留快照独立跑分。</td>
    <td valign="top">主 Worker 不阻塞等待，把独立长线拆给专职子 Worker，单 Worker 内用 Dynamic Workflows 并行推进。</td>
  </tr>
  <tr><th>搜索效率</th><th>搜索持续性</th></tr>
  <tr>
    <td><img src="docs/figures/search-efficiency.png" alt="证据线索帮助选择值得继续探索的方向。" width="360"></td>
    <td><img src="docs/figures/search-continuity.png" alt="探索轨迹跨过工作边界，从已有位置接续。" width="360"></td>
  </tr>
  <tr>
    <td valign="top">Advisor 用强模型独立审查方案和原始证据，及时纠偏并给出更优的搜索方向。</td>
    <td valign="top">Flower 盯 Worker 和 Advisor 的空等与审查延迟并推动改规则；状态全落盘，支持跨会话接续与掉线恢复。</td>
  </tr>
</table>

## 角色分工

| 角色 | 负责什么 | 不做什么 |
|---|---|---|
| **Main**（启动窗口） | 锁目标、派发和修改任务、裁定规则提案、恢复掉线会话 | 不代跑实验，不在前台干等 |
| **Worker**（主 + 子 Worker） | 扩展搜索空间、拆分长线给子 Worker、跑实验并交回执 | 不改锁定检查和规则，不能自己验收 |
| **Advisor**（后台强模型） | 独立查原始证据、提方向建议、否决不合格产物、最终验收 | 不插手日常排期和资源调度 |
| **Flower**（后台效率观察） | 统计 Worker 和 Advisor 的空等与延迟、向 Main 提规则修改并回验 | 不直接指挥执行，不改任务或规则 |

## 开始使用

把 `rsearch` 复制到 Claude Code 的技能目录（辅助脚本目前依赖 Linux、Python 3.12 和 `PyYAML`）：

```sh
mkdir -p ~/.claude/skills
cp -r rsearch ~/.claude/skills/
```

然后在 Claude Code 里运行 `/rsearch`，写明项目路径、目标和约束即可：

```text
/rsearch 把 /data/proj 的验证集分数提到至少 80，评测数据不能改。
```

跑起来之后，日常交互都在 Claude Code 里完成，底层命令由 Agent 自己调用：

- **看进展**：直接在启动窗口问进度，或运行 `/rsearch watch /data/proj`（配合 `/loop` 可定时汇报）。
- **中途调整**：想补充思路、改约束，或者暂停/继续，直接在这个窗口告诉 Main。
- **看后台会话**（可选）：想直接进入某个后台角色，在终端运行 `claude attach <会话名>`。

如需按项目调整模型、巡检间隔或并发数，可在 `DIR/.rsearch/config.yaml` 中覆盖 [config.yaml](config.yaml)。检查脚本会以你的账号执行，锁定前请先确认内容。

[目标与治理格式](template/FORMAT.md) · [MIT 许可证](LICENSE)
