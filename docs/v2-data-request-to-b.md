# 给成员 B 的数据交付请求单（组 C）

- 发起：组 C（边缘/云集成）
- 目的：补齐交付材料中「结果/失败案例/原始数据位置」的缺口，数字需回指 `run_id`
- 依据：`docs/v2-experiment-contract.md` 契约 `2.0.0`、validation-r1 判据与种子
- 时限：**12/04 前**首版（对应提案「对照与集成」阶段），12/06 前补差异

## 1. 需要交付的内容

| # | 交付物 | 字段/格式要求 | 用途 |
|---|---|---|---|
| 1 | 实验汇总 `summary.runs[]` | JSON；每条含契约第 2 节 Run 字段；`run_id` 全局唯一 | 结果统计、报告数字 |
| 2 | 运行清单 | `run_id` + `scenario_id` + `strategy` + `seed` 列表（CSV 即可） | 核对条数与配对完整性 |
| 3 | 失败案例清单 | `run_id` + 现象 + 判定原因（`NO_FEASIBLE_PLAN`/未恢复/未停稳） | 报告第 7 章 |
| 4 | 原始轨迹位置 | 每 `run_id` 对应文件路径 + `sha256`（**文件不必上传**） | 追溯与复核 |
| 5 | 算法/配置版本 | `algorithm_version` + `meta.source_sha256` | 结论可复现 |
| 6 | 判据最终版 | 若与 `a0a6b3b` 有差异，给出变更说明 | 避免口径不一致 |

## 2. 必须明确的数字口径

- 场景共 **24 组**：J0–J3 × 注入 {0.4, 0.8, 1.2} s × {T1, T2}
- 种子 **300 / 301 / 302**：~~请说明每组是否各跑一次（24 条还是 72 条）~~ 已核对，实际 72 条；但见 §6 的混淆问题，请确认设计意图
- 判据（请确认与实现一致）：
  - 恢复：末端 ≤0.05 m 且连续保持 0.25 s 至结束，未发 STOP
  - 停止：发 STOP 后 2 s 内全部关节 ≤0.05 rad/s 并保持 0.25 s
  - 规划容差 0.02 m；锁定检测 10 N·m；合成 12.5 N·m
- `task.status` 四值分布必须能对上总数（`RECOVERED`/`SAFE_STOPPED`/`FAILED`/`NOT_APPLICABLE`）

## 3. 格式与验收

交付方式：任意目录，附一个 `manifest.json` 列出文件与哈希，路径告知即可。

C 侧收到后按以下条件验收：

- [ ] 每条 Run 通过 `v2_run.schema.json`
- [ ] `run_id` 唯一，条数与清单一致
- [ ] `strategy` 覆盖 off / v1 / v2 三策略
- [ ] `trace.sha256` 为 64 位小写十六进制
- [ ] 失败案例的 `run_id` 都能在汇总里找到
- [ ] 状态分布与总数自洽

不满足时 C 侧只记录不回填，避免数字混用。

## 4. 我方（C）提供

- 导入工具：`edge/edge_node/test/experiments/replay_trace_to_mqtt.py`（按 `run_id` 回放，页面可复现）
- 契约与 schema：`docs/v2-experiment-contract.md`、`edge/edge_node/docs/contract/`
- 查询/导出：`GET /api/experiments/runs/{runId}`、`/events`、`/series`、`/export`
- 收到数据后 1 个工作日内回执：条数、schema 校验结果、缺失项

## 5. 另需（ROS 2）

真实 ROS 2/Gazebo 链路目前只有文档降级（`docs/v2-ros2-fallback.md`）。若你那边有可用环境，请提供：

- 接入方式（机器/容器/远程）
- ROS 2 版本与 Gazebo 版本
- `joint_states` 与 `sim_state` 的实际话题名

无环境则维持降级结论，报告第 9 章按「未验证」表述。

## 6. 已发现的数据口径问题（2026-11-28 入库核对）

C 侧核对 72 条 validation Run 后确认，frozen-r1 的 `fault_onset_s` 与 `seed` 一一对应。`scenarios.py` 按 `seed = 300 + onset_index` 为 `s1/s2/s3` 生成确定性的注入档位编号。

| fault_onset_s | 0.4 | 0.8 | 1.2 |
|---|---|---|---|
| 对应 seed | 300 | 301 | 302 |

- 交叉表只有 0.4↔300、0.8↔301、1.2↔302 三种组合，各 24 条，无其他组合。
- frozen-r1 无随机传感器噪声。`seed` 与 `fault_onset_s` 共线，按 `seed` 分组等同于按注入时刻分组。
- r2 含噪复核给每个注入场景额外交叉三个独立的传感器力矩噪声种子 `noise_seed`（42、43、44，`σ = 1.5 N·m`）。24 场景 × 3 噪声种子 × 3 策略共计 216 次故障运行和 216 次配对无故障对照。详见 `docs/member-b-all-joints-repeat-validation-r2.md` 和 `docs/experiments/member-b-all-joints-noise-geometry-guard-r2/manifest.json`。

C 侧的 frozen-r1 对照分析记录见 `docs/v2-strategy-comparison.md` §0。
