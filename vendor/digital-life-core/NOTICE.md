# digital-life-core — 来源与许可说明

本目录收的是上游项目的**原字节副本**，用于对拍与审计。JARVIS 的 Python 对译在
`packaging/dlc_port/`，两者必须逐字段给出同一个答案；改了这里的任何一个字节，
`packaging/test_dlc_port.py` 里的 sha256 校验就会红。

## 来源

| 项 | 值 |
|---|---|
| 项目名 | `digital-life-core` |
| 仓库 | https://github.com/mashangshui/digital-life-core.git |
| 作者 | mashangshui（温水） |
| 版本 | package.json `1.0.1` |
| 提交 | `d984665ff2e452cf9f57d845cfb93bfb9a64b6b1` |
| 提交标题 | v1.0.1 补漏：默认每回合能耗降到 1/40，清掉器官的空壳能力声明 |
| 提交时间 | 2026-10-30T15:45:11+08:00 |
| 入库时间 | 2026-10-30 |
| 入库方式 | 原样复制，未改一个字节（`UPSTREAM.json` 逐文件记 sha256 与行数） |

收录的文件：`index.ts`、`src/chemistry-core.ts`、`src/epiphany.ts`、
`src/json-safe.ts`、`src/sleep-energy.ts`、`src/organs/memory-affinity.ts`。
原件里没有其他运行时依赖需要一起搬；对拍时 `node_oracle.mjs` 按行号从
`index.ts` 切出纯函数区段执行，切片区间登记在 `UPSTREAM.json`。

## 许可

上游仓库**没有 LICENSE 文件**。许可依据是上游自己在 README 与 package.json
里做的声明：

- `package.json`：`"license": "MIT"`
- `README.md`：项目声明以 MIT 许可发布

据此，本目录按其声明的 MIT 条款使用与再分发，并保留上述作者署名。若上游后续
补上 LICENSE 文件且条款与此声明不一致，以 LICENSE 文件为准，本目录随上游同步。

## 我们改了什么

- **对 `vendor/digital-life-core/` 下的上游文件：什么都没改。** 一个字节都没动，
  测试逐文件校验 sha256。
- 我们在仓库里**新增**了以下内容（不属于上游）：
  - `packaging/dlc_port/`：逐函数 Python 对译，每个函数上方注明上游文件与行号。
  - `packaging/dlc_port/node_oracle.mjs`：按行号切片执行上游源码的对拍装置。
  - `packaging/dlc_port/fixtures/`：合成语料与录制件（不含任何生产数据）。
  - `packaging/dlc_port/replay_production.py`：只读快照的统计脚本（不入库数据）。

## 未搬进 JARVIS 运行路径的部分

按 Sir 的裁决（JARVIS 是管家），上游的内分泌/情绪层（激素、化学池、情绪劫持
温度）**不进运行路径**：`chemistry.py` 只作为对译忠实度的一部分存在，生产模块
不得 import 它，`test_dlc_port.py` 有扫描测试守着这条线。
