# RSearch

[English](README.md)

**让 Claude Code 围绕一个明确的目标连续做实验。** 告诉 rsearch 想达到什么结果，以及哪些条件不能改：

```text
/rsearch 把 /data/proj 的验证集分数提到至少 80，评测数据不能改，预算 3 天。
```

你不用在每轮实验结束后再催一次。后台有两个会话：**worker** 负责试方案，**advisor** 负责看证据、建议下一轮试什么。随时打开 `.rsearch/STATUS.md`，就能看到项目目前达到了哪些目标，以及每项结论的证据。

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

以上为模型生成的概念插画，不是实测轨迹或性能结果。[图片来源说明](docs/figures/NOTICE.md)。

## 一次实验是怎么跑的

1. **先定评分规则，再试方案。** 在上面的例子里，「分数至少 80」是一条关键结果（KR），「评测数据不变」是另一条。每条 KR 在 `OKR.md` 里都有一条检查命令。启动者先试跑检查，再把目标、检查脚本和搜索空间（`search.yaml`）一起锁定。同一版本内，基线和后续候选都用同一把尺子衡量。
2. **独立方案并行做，谁做完就先评谁。** worker 在不同的项目副本里做实验，不必等整批结束。每批都记录要验证的假设，以及参考了哪一版建议。advisor 默认每 30 分钟看一次新证据，可以据此调整下一批方向，不必逐个审批实验。
3. **验收的是项目，不是最高分。** 某个候选拿到 81 分，只说明它值得合并。改动合回项目后，还要在项目本身重跑锁定的检查。只要还有 worker 能推进的 KR，Stop 钩子就会阻止它提前收工。如果目标要求验收，advisor 还会核对实际产物，验收命令会再次运行检查。预算先用完，会报告 `HUMAN`（需要人决定），而不是 `DONE`。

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

成绩来自 rsearch 的实验记录；资源用量需要指定 Claude 能查询的数据源。worker 意外退出时，advisor 可以恢复它；前台巡检则会检查两个会话，按需恢复。关闭前台会话只会停止**它的巡检汇报**，不会停止后台实验。机器重启后，先运行 `/rsearch watch /data/proj` 恢复任务，再重建巡检。

**配置：** 在 `DIR/.rsearch/config.yaml` 覆盖[默认配置](config.yaml)，可以调整模型、并发上限和 advisor 巡检间隔。`budget` 限制运行时间，不限制 API 花费。检查命令以你的账号执行，锁定前请确认命令内容。

[目标与检查格式](template/FORMAT.md) · [MIT 许可证](LICENSE)
