# K3.1 控制面验收清单（2026-11-14）

## 通过

| 项 | 证据 |
|---|---|
| 事件去重、规则匹配、run 状态机、receipt、卡片 | `test_spine_core.py` 12 passed |
| TaskPool 后端幂等/状态映射 | `test_spine_task_backend.py` 5 passed |
| ask → 卡片 → 回答 → 新 run、一卡一答 | `test_spine_cards.py` 5 passed |
| 卡片 outbox 邮件 + 入站回复 | `test_spine_card_delivery.py` 2、`test_spine_mail_inbound.py` 2、`packaging/test_mail_bridge.py` 9 |
| K0 固定 argv、真实 Seatbelt df -h | `spine-0003` SUCCEEDED；`jarvis why 3` |
| TaskPool 低风险真实链路 | run 17 `done`；attempt `completed`；`outbound_text=K3.1 TaskPool 验收 OK`；`jarvis why 17` |
| Company GitHub upstream → CEO | run 19 `done`；Company task `c-d9b6490ec7c6`；step 0 `ok`；`jarvis why 19` |
| 真实 upstream 队列 | run 22 `done`；队列节点 `k3.1-real-upstream-20261114-4` 自动 `finished` |
| Delegation 真实生产 | run 28 `done`；lane `20261114-161227-4ef9b7` `status=done`、`exit_code=0` |
| 真实邮件往返 | 独立 163 邮箱 SMTP/IMAP 自环；卡片 `#2` 收到真实回信并 `decided` |
| Company/Delegation 后端幂等与状态 | 各 4 passed |
| Runtime off/shadow/on、规则热更新、静默时段、每日上限、租约 | `test_spine_runtime.py` 9 passed |
| `why` 跨账本 | `test_spine_why.py` 2、`test_spine_cli.py` 3 |
| 20k 步 + 200 崩溃 | `docs/goals/K3_1_FAULT_EVIDENCE.md` |
| 生产部署 | `JARVIS_SPINE_MODE=on`，daemon heartbeat healthy，配置备份 |

## 可选演练

| 项 | 现状 |
|---|---|
| Sir 本人 QQ 回信 | 独立 163 邮箱 SMTP/IMAP 自环已通过；真实 QQ 回信需 Sir 本人回复一次 |

## 未通过

- 无（K3.1 控制面范围内，且本轮三项补验全部通过）

## Sir 决定（2026-11-14）

Sir 要求把未完成的 Company 板块拿回来处理，随后要求补三项：真实 upstream 队列、Delegation 真跑、真实邮件往返。

本轮已完成：Company run 19、真实 upstream 队列 run 22、Delegation run 28、独立 163 邮箱真实 SMTP/IMAP 自环。仅“Sir 本人 QQ 回信”留作可选演练。

## 结论

控制面层（事件→规则→run→租约→回执→why→off/shadow/on）已具备并部署；K0、TaskPool、Company、Delegation、真实 upstream 队列、真实邮件自环全部跑通。K3.1 控制面 MVP 按 PLAN 收口。
