# 模型分工速查（2026-11-17 Sir 令后）

这份文件只回答一个问题：**"这件事是哪个东西在跑模型？"**
配置位置在括号里，改之前先看下一节的生效规则。

## 一、五个"会用到模型"的地方，各是谁

| 名字 | 是什么 | 干什么 | 模型从哪来 | 现在挂的是 |
|---|---|---|---|---|
| **对话主脑** | 一条模型线路（不是岗位） | 跟 Sir 实时说话，闲聊/问答都由它出字 | `etc/jarvis/config.json`（主线 + 兜底自动切） | 官方 `deepseek-flash`；失败自动切 77api `deepseek-v4.1-flash` |
| **秘书（分流）** | 消息进门的第一扇窗 | 判断这句话是闲聊、查询、还是要干活的活；`direct` 交回主脑回答，`new_task` 才建任务给 CEO | `policy.roles.secretary` + **秘书专线**（`JARVIS_SECRETARY_KEY_FILE`／`JARVIS_SECRETARY_BASE_URL`） | 官方 `deepseek-flash`，low（走官方专线 `deepseek-official.key` + `api.deepseek.com`） |
| **CEO** | 公司里的总经理岗位 | 接单后拆计划、给每一步点名模型、最后验收 | `policy.roles.ceo`；计划里每步仍可自选名单内模型 | `claude-opus-5-5`（095 线），high |
| **工头**（内部键 `worker`） | 派活/记账的岗位 | 把 CEO 派下来的每一步，交给下面三个"工人"之一去干，并记账、触发红队 | 计划里的 `model_id`；没指定时才用默认 | 默认 `qwen3.8-flash`（兜底 `glm-5.3`），low |
| **红队** | 对抗审查岗位 | 审计划、审产物、审代码；必须与执行方不同模型 | **代码硬钉** `redteam_pin.py`（policy 写了也会被运行时覆盖） | `deepseek-v4.1-flash`，high |

## 术语（2026-11-17 Sir 定）

- **工头** = 原来的 `worker` 岗位：它是**派活的**，不是干活的。
- **工人** = 工头手下的三个执行工具：① **后台引擎（Hermes）**——用模型多步干活；② **WorkBuddy 账号池**（腾讯 CodeBuddy，免费额度）；③ **本机 Codex**（ChatGPT 订阅）。
- 内部键名（`worker` / `secretary` 等）保持不变，避免动代码和审计记录；对外说话一律用"工头/前台/秘书/CEO"。

顺带两条：
- **思考线**（`etc/jarvis/thought-route.json`）不属于公司流水线，是独立进程的"醒来自省"，现在是 `deepseek-v4.1-flash`。
- **thinker 岗位**（`policy.roles.thinker`）是公司里"被派去思考"的角色，现在是 `deepseek-v4-pro`，high。

## 二、"两个思考"的分工（2026-11-17 明确）

| | 思考线（独立进程） | thinker 岗位 |
|---|---|---|
| 谁触发 | 自己定时醒（15 分钟到 1 小时） | CEO 派活 |
| 目的 | 自省：回顾未解决的请求、看告警、挑一个可验证的小改进 | 交付：为某个具体任务做深度思考/分析 |
| 产出 | 内部思考记录，不对外 | 交给下游步骤的产物 |
| 模型 | `deepseek-v4.1-flash` | `deepseek-v4-pro` |
| 关系 | **不同模型是故意的**：自省要快而便宜，深度思考要强；两者不能合并成同一个模型，因为 thinker 属执行岗位，一旦与红队（`deepseek-v4.1-flash`）同模型就会触发 `redteam_differs_from_executor` 底线而被拒跑。 |

## 三、改模型的生效规则（最容易踩的坑）

| 改什么 | 怎么生效 |
|---|---|
| `policy.json`、`roster.json` | **热读**，改完即用 |
| `redteam_pin.py` | **必须重启**（进程内常量），且 policy 里的红队值会被它覆盖 |
| `company-supervisor.toml` 里的环境变量 | **必须重启** company-supervisor |
| `etc/jarvis/config.json`（主脑线路） | 重启 daemon |

所有岗位/模型的改动一律走 `model_roster.propose_swap → promote` 与 `company_policy.update`（两者都写审计），不要手改文件。

## 四、秘书专线：key 必须与模型同组（实测过的坑）

秘书分流走专线（`JARVIS_SECRETARY_KEY_FILE` + `JARVIS_SECRETARY_BASE_URL`），**key 的分组必须能提供该模型**，否则 404 → 分流失败 → 「保守转 CEO」→ 表现为**每句闲聊都被当成新任务**（每条都要过 CEO + 红队，烧钱又慢）。

2026-11-17 实测三种候选（真实分流提示词，各两轮）：

| 秘书模型 | 线路 | 耗时 | 结果 |
|---|---|---|---|
| 官方 `deepseek-flash` | api.deepseek.com | **0.6–1.9s** | 判定正确、稳定吐 JSON ✅ 当前采用 |
| `gemini-3.8-flash-medium` | 77api（gemini 组） | 6.8–9.2s | 判定正确但**会超 8s 预算**，间歇 fallback ⚠️ |
| `gemini-3.8-flash-low` | 77api（gemini 组） | 2.8–8.6s | 同上，勉强 ⚠️ |
| `deepseek-v4.1-flash` | 77api（DeepSeek 组） | 0.7s | **不遵守「只输出 JSON」**，直接跟人聊天 → 解析失败 ❌ |

分流岗位要的是「稳定吐 JSON + 秒级」，不是「聪明」。要用 gemini 当秘书，必须同时把 `secretary.TIMEOUT_SECONDS`（8.0，代码里写死）抬上去，代价是每句话之前多等 7–20 秒。
