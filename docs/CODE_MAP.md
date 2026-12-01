# 代码地图

由 `scripts/gen_code_map.py` 从源码自动生成，不要手改。
每一行是「文件 / 职责（模块 docstring 首行）/ 行数」。

## 语音子系统（voice/，已隔离）

| 文件 | 职责 | 行数 |
|---|---|---|
| `voice/aec_eval.py` | Offline AEC acceptance math: ERLE, echo-path delay, residual leak. | 231 |
| `voice/piper_worker.py` | Resident Piper synthesis worker — runs under the isolated piper-venv, not the | 282 |
| `voice/sensevoice_worker.py` | Resident local SenseVoice ASR worker -- loads the sherpa-onnx SenseVoice int8 | 216 |
| `voice/voice.py` | File-only speech: injectable ASR/TTS, local lifelog reuse, no recording/playback. | 718 |
| `voice/voice_credentials.py` | Shared owner-only (0600) credential/token file safety check. | 109 |
| `voice/voice_dashscope.py` | Bailian REST speech adapter; no recording, playback or import-time I/O. | 427 |
| `voice/voice_gateway.py` | Authenticated private-address ears/mouth for the single JARVIS BRAIN timeline. | 3174 |
| `voice/voice_langid.py` | Shadow language identification for TTS voice routing. | 229 |
| `voice/voice_ledger.py` | Append-only voice observations on the authoritative MindStore.entries timeline. | 540 |
| `voice/voice_live.py` | Opt-in local live voice; no fixed speech, retained recordings, or cloud ASR. | 922 |
| `voice/voice_piper.py` | Language-routed TTS: Piper English "Jarvis" voice, Sisi (Volcengine/Bailian) Chinese. | 829 |
| `voice/voice_port.py` | Adapter contract for a future full-duplex voice model (JARVIS voice port). | 186 |
| `voice/voice_sensevoice.py` | Local SenseVoice ASR: cloud-ASR fallback and optional emotion/event supplement. | 586 |
| `voice/voice_speaker.py` | 声纹验证：判断一段 16 kHz PCM 是不是 Sir 本人在说。 | 219 |
| `voice/voice_stream_tts.py` | Incremental CosyVoice TTS over the Bailian duplex WebSocket protocol. | 443 |
| `voice/voice_volcengine.py` | 火山 seed-tts-2.0 双向流式 TTS — JARVIS 网关适配层。 | 770 |
| `voice/voice_xiaoai.py` | Guarded, single-device XiaoAI cloud TTS. Importing performs no I/O. | 259 |

## 语音相关设备接入（仍在 packaging/）

| 文件 | 职责 | 行数 |
|---|---|---|
| `packaging/avatar_signals.py` | Numeric-only, renderer-independent avatar cues on the audio playback timeline. | 571 |
| `packaging/avatar_stream.py` | Bounded, numeric avatar read projection; never initializes product stores. | 242 |
| `packaging/device_actions.py` | Device action surface for resident thinking. | 425 |
| `packaging/device_controller.py` | Unified, explicit-registration device control; importing never controls devices. | 468 |
| `packaging/device_registry.py` | Private ledger of Sir's devices and the catalog capabilities installed on them. | 741 |
| `packaging/device_routing.py` | Deterministic offline policies for wake ownership and audio output. | 226 |

## 守护进程与认知循环

| 文件 | 职责 | 行数 |
|---|---|---|
| `packaging/curiosity.py` | Generic belief bookkeeping and deterministic value-of-information scheduling. | 1675 |
| `packaging/daemon_wiring.py` | Product adapters for the resident scheduler; no work starts at import. | 7593 |
| `packaging/inner_loop.py` | Bounded, append-only product mind. No background service is installed. | 699 |
| `packaging/inner_loop_fts.py` | Local, disposable lexical recall projection; never edits source evidence. | 1060 |
| `packaging/inner_model.py` | Single-call mind adapter using the existing launcher's verified FD bootstrap. | 140 |
| `packaging/inner_runtime.py` | Thinking, epistemic routing, cadence and a bounded command-line runner. | 3802 |
| `packaging/inner_voice.py` | Inner-only system channel; ordinary chat persona is deliberately separate. | 49 |
| `packaging/mind_governance.py` | Read-only self-awareness for the thinking loop: cost, backlog, repetition. | 2983 |
| `packaging/mind_sources.py` | Ledger stream identities, importable without any dependency. | 45 |
| `packaging/reflection.py` | Read-only daily evidence collection and first-person JARVIS reflection. | 946 |
| `packaging/reflection_digest.py` | Shrink ``reflections.source_digest`` into a verifiable summary (BRAIN-007 follow-up). | 385 |

## 模型调用与路由

| 文件 | 职责 | 行数 |
|---|---|---|
| `packaging/chat_entry.py` | JARVIS one-shot text chat. Product Python -I -S -B required. | 2958 |
| `packaging/chat_launcher.py` | JARVIS dedicated one-shot chat launcher; no host Hermes config/resolver. | 2096 |
| `packaging/config_launcher.py` | JARVIS-owned read-only configuration check and future launcher handoff. | 267 |
| `packaging/engine_entry.py` | Offline JARVIS engine import check, using only the product interpreter. | 950 |
| `packaging/model_alerts.py` | 模型调用失败的推送（Sir 2026-11-18 令：任何模型"重复调用失败"都要推到手机 App）。 | 104 |
| `packaging/model_choice.py` | Pure, evidence-aware ranking of catalogued text models. | 152 |
| `packaging/model_failures.py` | Stable failure codes for model-call outcomes. | 288 |
| `packaging/model_group.py` | Ordered model-route group: sticky, at-most-once-safe automatic failover (A2). | 978 |
| `packaging/model_intel.py` | 模型情报部（model_intel）：CEO 定期联网评判模型，按功能换模并验收。 | 5377 |
| `packaging/model_intel_sources.py` | 模型情报「数据源」层：把公开评测榜/价格页/新闻检索变成统一观测记录。 | 2543 |
| `packaging/model_recommendations.py` | 带来源的“任务类别 → 模型”推荐表：受控数据文件的加载、校验、提示渲染与事后审计。 | 439 |
| `packaging/model_registry.py` | Private, durable model research metadata; never stores API key contents. | 253 |
| `packaging/model_roster.py` | 模型花名册（model roster）：谁家、哪个中转站、什么价、能干什么。 | 2766 |
| `packaging/model_router.py` | 分层模型路由：轻量分诊 + 花名册内最低够用成本选择，纯函数可复算。 | 663 |

## 记忆与知识

| 文件 | 职责 | 行数 |
|---|---|---|
| `packaging/citations.py` | Persistent citation ledger for JARVIS. | 152 |
| `packaging/kg_projector.py` | Bounded, deterministic MindStore -> KnowledgeGraph projection. | 670 |
| `packaging/knowledge_base.py` | Product knowledge base: readable conclusions with verifiable provenance. | 510 |
| `packaging/knowledge_graph.py` | Provenance-preserving SQLite fusion graph above profile and hypotheses. | 1320 |
| `packaging/memory_bus.py` | The only write entry for product memory/knowledge: append to mind.db, never block the reply. | 586 |
| `packaging/memory_distiller.py` | Bounded, incremental background distillation of Sir observations. | 1200 |
| `packaging/memory_growth.py` | SQLite-backed suppression of repetitive housekeeping entries. | 195 |
| `packaging/memory_index.py` | Memory and knowledge projections (rebuildable) over the mind.db append-only truth. | 1854 |
| `packaging/memory_retention.py` | Reference-safe bounded retention, authorized only inside a MindStore transaction. | 312 |
| `packaging/sir_profile.py` | Sir's persistent, provenance-bearing profile. | 638 |

## 健康、生活与外部数据

| 文件 | 职责 | 行数 |
|---|---|---|
| `packaging/device_actions.py` | Device action surface for resident thinking. | 425 |
| `packaging/device_controller.py` | Unified, explicit-registration device control; importing never controls devices. | 468 |
| `packaging/device_registry.py` | Private ledger of Sir's devices and the catalog capabilities installed on them. | 741 |
| `packaging/device_routing.py` | Deterministic offline policies for wake ownership and audio output. | 226 |
| `packaging/health_alert.py` | Health anomaly persistence and graph projection; no Sir-facing wording here. | 227 |
| `packaging/health_analyzer.py` | Local read-only health analytics, not medical diagnosis or emergency monitoring. | 763 |
| `packaging/health_rules.py` | Non-diagnostic engineering alerts for analyzer dictionaries. | 419 |
| `packaging/health_scheduler.py` | Non-diagnostic health scheduling; tick never reads a database or runs analytics. | 968 |
| `packaging/health_upload.py` | health_upload_v1 storage, validation and business logic. | 2074 |

## 运维、安全与工具

| 文件 | 职责 | 行数 |
|---|---|---|
| `packaging/approval_reason.py` | approval_reason_v1: reject reasons and the per-item decision history. | 248 |
| `packaging/approval_view.py` | 审批待批项的**只读统一视图**（审批闸合并 S1）。 | 604 |
| `packaging/evidence_support.py` | Disposable packaging evidence; persistent output requires an explicit opt-in. | 76 |
| `packaging/product_home.py` | Single-user product data directory validation, not an OS sandbox. | 314 |
| `packaging/search.py` | Bounded, failure-tolerant internet search for JARVIS. | 357 |
| `packaging/supervisor.py` | Single-owner JARVIS process supervisor (POSIX, macOS/Linux). | 636 |
| `packaging/supervisor_components.py` | Component definitions and bounded health adapters for web and resident daemon. | 252 |
| `packaging/tool_health.py` | 工具健康台账与同类替代：在 tool_router 统一调用口记录成功率/错误类别，失效自动改用替代。 | 190 |
| `packaging/tool_policy.py` | Pre-execution approval gate ("Sentinel") for every tool call, whoever executes it. | 2166 |
| `packaging/tool_router.py` | Lazy registry for local tools; route() is the validated/audited entry point. | 2426 |
| `packaging/web_server.py` | Loopback-only development HTTP adapter; no production authentication claim. | 2335 |

## 其它运行时模块

| 文件 | 职责 | 行数 |
|---|---|---|
| `packaging/__init__.py` | Local application modules, sharing dependency submodules with PyPA packaging. | 34 |
| `packaging/absorb.py` | Independent, provenance-aware archive absorption. No live personality changes. | 1002 |
| `packaging/absorb_formats.py` | Immutable, content-addressed archive snapshots and provenance-aware readers. | 271 |
| `packaging/absorb_memory.py` | Explicit publication of archive evidence into product-owned long-term memory. | 159 |
| `packaging/acceptance_ledger.py` | 独立验收台账：执行与验收分离（P4 F4.8）。 | 163 |
| `packaging/affect_engine.py` | Independent affect state, analytic time decay and durable decisions. | 982 |
| `packaging/affect_rules.py` | Bounded Chinese fallback appraisal and deterministic retort guard. | 248 |
| `packaging/agent_protocol.py` | JSON task/result envelopes shared by independent agent execution units. | 226 |
| `packaging/agent_quota.py` | 全局代理上限与分配：三层上限 + AIMD + 优先级分区 + 租约计数。 | 751 |
| `packaging/alipay_browser.py` | A dedicated, long-lived Chromium for JARVIS's own accounts. | 217 |
| `packaging/alipay_cdp.py` | Minimal Chrome DevTools Protocol client over a websocket. | 172 |
| `packaging/alipay_driver.py` | Drive JARVIS's own Alipay session in a dedicated, long-lived Chromium. | 313 |
| `packaging/alipay_vault.py` | Credential vault for JARVIS's own accounts, backed by the macOS keychain. | 245 |
| `packaging/amap.py` | Amap (高德地图) client: reverse geocoding and nearby POI search. | 505 |
| `packaging/android_agent.py` | Drive an Android emulator over adb, for the apps that have no web version. | 229 |
| `packaging/android_ui.py` | Structured Android control through uiautomator2. | 180 |
| `packaging/anthropic_relay.py` | Anthropic Messages（``POST /v1/messages``）直连与协议选择。 | 535 |
| `packaging/app_checkout.py` | In-app checkout: run a guarded recipe inside Pinduoduo / Didi. | 172 |
| `packaging/app_savings.py` | Cheap by default: claim the coupons, then pick the cheapest way to pay. | 210 |
| `packaging/archive_baidu.py` | Archive a finished recording to Baidu Netdisk before the local copy dies. | 244 |
| `packaging/attempt_reconcile.py` | 开机对账：把上一次被强杀留下的「结果未知」占位按证据收干净。 | 274 |
| `packaging/autonomy_loop.py` | Offline autonomy & evolution closure for long-term items (P5 F5.8/F5.9/F5.10). | 472 |
| `packaging/blackboard.py` | 代理协作共享黑板：按 Session 隔离、只追加、只放引用（P4 F4.9）。 | 68 |
| `packaging/bootstrap.py` | 工程本机 bootstrap；仅转交 JARVIS 的标准库检查入口，不安装依赖。 | 37 |
| `packaging/build_replay_set.py` | Deterministic structured SQLite replay builder; see replay_harness API docs. | 365 |
| `packaging/builtin_skills.py` | Deployment-authoritative provenance for builtin skills. | 48 |
| `packaging/capabilities.py` | Trusted senses, web search, citation ledger and synthetic fixture capabilities. | 870 |
| `packaging/capability_catalog.py` | Capability catalog: heavy capabilities that live on devices, not on the server. | 800 |
| `packaging/ceo.py` | CEO 规划：把秘书转来的任务拆成可执行步骤，并做结构校验与验收。 | 1880 |
| `packaging/ceo_judge.py` | CEO-line lightweight JSON judgments: the same exit shape as :mod:`light_judge`, | 112 |
| `packaging/ceo_pin.py` | Owner-authorized CEO identity — pinned, not swappable. | 54 |
| `packaging/channel_policy.py` | Single source of truth for *audience* decisions (internal vs user). | 266 |
| `packaging/chelaile_bus.py` | 「车来了」H5 实时公交 · 服务端接入层（realtime_bus_v1）。 | 558 |
| `packaging/code_search.py` | Code search backed by ripgrep (no shell or Python regex translation). | 190 |
| `packaging/codex_line.py` | Codex 线路的可用性判定与执行。 | 1118 |
| `packaging/company_ledger.py` | 公司任务账本（company.db）与本地策略读取；控制台只读 API 也在这里。 | 1565 |
| `packaging/company_model_selection.py` | Safe public projection and deterministic bootstrap; no model names. | 109 |
| `packaging/company_policy.py` | 公司策略（CEO 写、各模块读）：岗位用哪个模型、MoA、红队、思考节奏、并发与底线。 | 2799 |
| `packaging/company_runner.py` | 公司任务执行器：秘书分流 → CEO 规划 → 多步执行 → 红队 → CEO 验收 → 回报。 | 4352 |
| `packaging/company_steer.py` | Durable, revision-fenced Sir steering for company tasks. | 1447 |
| `packaging/confirm_policy.py` | The only three decisions that go back to Sir: spend, irreversible delete, direction change. | 89 |
| `packaging/conflict_check.py` | 跨 Session 四类冲突检测（资源/目标/安排/结果）（P4 F4.5）。 | 483 |
| `packaging/conftest.py` | pytest 引导：让 packaging/ 的测试能找到隔离出去的语音子系统。 | 55 |
| `packaging/context_limits.py` | One source for UTF-8 prompt budgets (not tokens or Unicode code points). | 166 |
| `packaging/context_metrics.py` | Offline, content-free context measurements; never called by the daemon. | 483 |
| `packaging/conversation_worker.py` | Dialogue lane: Sir's message must not queue behind the inner monologue. | 797 |
| `packaging/coord_ledger.py` | coord.db 底座：依赖图 / 文件租约 / 冲突记录 / 共享黑板 / 结果未知对账（P4 交付，默认 off）。 | 538 |
| `packaging/cost_ledger.py` | Cost ledger + daily spend cap (costcap) for JARVIS. | 1491 |
| `packaging/coupon_daily.py` | Daily coupon run: open each app, walk to its claim screen, press 领取. | 175 |
| `packaging/coupon_runner.py` | Claim every coupon the shopping apps will hand over, and know when not to. | 150 |
| `packaging/critic_agent.py` | Independent red-team review using the product's existing model transport. | 135 |
| `packaging/cron_runner.py` | JARVIS 自己的定时活运行器（不依赖本机 Hermes 安装）。 | 633 |
| `packaging/daily_life_section.py` | 19:00 日报里的「生活记忆」段（life-memory E 包）。 | 72 |
| `packaging/decision_inbox.py` | 统一待决策收件箱：把三处“等 Sir”归并为唯一待决策项（P1 交付，默认 off）。 | 254 |
| `packaging/delegation_child.py` | One delegation lane, executed *inside* the bwrap sandbox. | 129 |
| `packaging/delegation_lane.py` | Delegation lane — hand long-running research work to engine (Hermes) sub-agents. | 1614 |
| `packaging/dialogue_affect.py` | Product dialogue bridge: affect/memory data in, live first-person speech out. | 672 |
| `packaging/digest_reply.py` | Sir 回日报邮件时的回执归口（life-memory E 包）。 | 87 |
| `packaging/direct_answers.py` | Deterministic lookup answers for Sir's factual questions (dlg-l0). | 684 |
| `packaging/edge_availability.py` | Read-only availability decisions for edge dependencies. | 44 |
| `packaging/entity_extractor.py` | GLiNER shadow entity extraction beside JARVIS's memory-distiller. | 212 |
| `packaging/escalation_gate.py` | Single escalation gate: internal / digest / immediate. | 147 |
| `packaging/eval_curator.py` | 评测集自动策展器（eval_curator）：从日积月累的真实对话自动抽取、用轻量模型 | 1991 |
| `packaging/evolution_scheduler.py` | Non-blocking, proposal-only weekly research scheduling. | 459 |
| `packaging/fake_device_mcp_server.py` | Minimal JSON-RPC 2.0 stdio MCP server for E2E testing. | 208 |
| `packaging/feature_guard.py` | Feature guard: 指标采集 + 上线卡 + CEO 巡检 + 急刹（新功能上线/影子/降级/恢复全由 CEO 评判）。 | 775 |
| `packaging/file_lease.py` | 文件与资源租约逻辑层：路径规范化 / 认领 / 续 / 释放 / 僵尸写比对（P4 F4.4）。 | 104 |
| `packaging/file_ops.py` | UTF-8 file operations with component-aware optional root restrictions. | 649 |
| `packaging/file_task_chain.py` | Private local/semantic file chains; not the approved K0/P2 control kernel. | 688 |
| `packaging/git_ops.py` | Small subprocess-backed Git API, without shell interpolation or GitPython. | 291 |
| `packaging/global_view.py` | 全局任务视图：只读聚合，一句话知道所有在办的事卡在哪（P4 F4.1）。 | 251 |
| `packaging/goal_tracker.py` | Persistent caller-reported goals with a WAL-compatible durable audit outbox. | 329 |
| `packaging/hermes_budget_bridge.py` | 两层长度上限的桥（金字塔 dedup #12 第 2 项）。 | 134 |
| `packaging/host_platform.py` | Read-only host observations; Linux security primitives never degrade to bare execution. | 162 |
| `packaging/hosted_systems.py` | JARVIS's own inventory of the systems it hosts for Sir: addresses and live state. | 499 |
| `packaging/hypothesis_engine.py` | Persistent hypothesis lifecycle; callers adjudicate evidence relevance. | 378 |
| `packaging/imessage_input.py` | Owned, offline evaluation surface for the logical iMessage ingress resource. | 33 |
| `packaging/integration_registry.py` | Explicit product wiring ledger; importing never starts product components. | 3674 |
| `packaging/internal_bus.py` | 内部总线：只追加的事件/消息总线（<DATA>/internal-bus.db）。 | 229 |
| `packaging/internal_hold.py` | Internal hold review: the CEO (not Sir) decides what happens to internal tasks | 459 |
| `packaging/internal_intake.py` | 内在思考循环 outreach_intent / 问题 的受众归类与内部落地。 | 410 |
| `packaging/item_ledger.py` | Long-term item ledger: the single source of truth for the eight item kinds (00 §5.4 / P5 S5.1.1). | 969 |
| `packaging/jarvis.py` | JARVIS product CLI: distribution checks, explicit configuration and one-shot chat. | 813 |
| `packaging/jarvis_daemon.py` | Bounded resident scheduler. No service is installed by this entrypoint. | 918 |
| `packaging/jarvis_socket.py` | Private Unix-socket ingress and read-only mind queries for the resident daemon. | 1343 |
| `packaging/jarvis_ui.py` | JARVIS mini: a native, always-on-top macOS capsule and three recent turns. | 827 |
| `packaging/k0_tasks_runtime.py` | Thinking-loop side of self-initiated K0 tasks. | 298 |
| `packaging/k1_approval_bridge.py` | K1 邮件批复窄桥（守护进程侧）。 | 354 |
| `packaging/lane_supervisor.py` | Lane supervisor: a dead thread is restarted, not mourned. | 236 |
| `packaging/launcher_diagnostics.py` | Failure-frame forensics for the dialogue launcher (no free text, no secrets). | 984 |
| `packaging/learning_eval.py` | Offline evaluation and training for the shadow learning ledger. | 1048 |
| `packaging/learning_ledger.py` | Shadow learning ledger: bounded, de-identified samples for later small models. | 1045 |
| `packaging/ledger_base.py` | Append-only event ledger with same-transaction projection tables (00 §5.1). | 293 |
| `packaging/library_evaluator.py` | Two-layer library evaluation; imports and construction never use the network. | 480 |
| `packaging/life_memory.py` | 生活记忆闭环（D 包）：每天分析定位/健康 → 问 Sir → 学错因 → 定稿写分记忆库。 | 1303 |
| `packaging/light_judge.py` | The single exit for lightweight JSON judgments over a model line (00 §4.6). | 394 |
| `packaging/linux_preflight.py` | Read-only environment preflight; standard library only, Python >= 3.12. | 293 |
| `packaging/local_clock.py` | Sir 的当地时间（Asia/Shanghai），与服务器 UTC 时间戳分开表述。 | 60 |
| `packaging/mac_sandbox.py` | macOS worker sandbox backend: ``sandbox-exec`` (Seatbelt) profile for delegation lanes. | 544 |
| `packaging/mail_bridge.py` | JARVIS ↔ Sir 邮件通道（2026-10-28 Sir 令：通信窗口改为邮件，不再用 iMessage）。 | 593 |
| `packaging/mcp_bridge.py` | Synchronous MCP stdio client for explicitly configured local servers. | 488 |
| `packaging/migrate_beliefs.py` | One-shot, idempotent Sir-belief migration; never modifies mind.db. | 50 |
| `packaging/moa_ceo.py` | CEO chooses exactly three roster references, then independently checks their material. | 1465 |
| `packaging/mobile_approval_bridge.py` | Server-authoritative Watch/iPhone approval bridge. | 1023 |
| `packaging/mode_flags.py` | Three-position feature switches for JARVIS: off / shadow / on. | 177 |
| `packaging/notice_throttle.py` | 暂停通知的节流：同一个原因在窗口内只发一封，不再一崩一堆邮件。 | 130 |
| `packaging/order_flow.py` | The order path that does not overpay. | 89 |
| `packaging/outreach.py` | Durable, local-only outreach queue with replayable SSE and draft email. | 1821 |
| `packaging/path_guard.py` | 路径守卫：拒绝用户自建符号链接，放行系统别名。 | 54 |
| `packaging/presenter.py` | 呈现层：唯一对 Sir 说话的出口门面（P3）。 | 308 |
| `packaging/priority.py` | 优先级纯打分：六因素 + 老化（P4 F4.3，纯函数、无 IO）。 | 114 |
| `packaging/process_runner.py` | Run one task attempt in its own process so a hang can actually be killed. | 115 |
| `packaging/product_config.py` | JARVIS-owned non-secret route configuration and credential boundary. | 2077 |
| `packaging/product_memory.py` | Product-owned SQLite facts, provenance, tombstones and Chinese trigram search. | 311 |
| `packaging/recording_upload.py` | recording_upload_v1: chunked long-recording upload and minutes handoff. | 3876 |
| `packaging/redact_util.py` | 脱敏的单一来源（金字塔分层 dedup #12：能归 Hermes 的规则归 Hermes，JARVIS 只留“哪些值算秘密”）。 | 760 |
| `packaging/redteam_gate.py` | 红队对抗评审底层关口：执行 → 对抗评审 → 退回重做，直到通过或耗尽轮次。 | 4119 |
| `packaging/redteam_pin.py` | Owner-authorized red-team identity. No policy/env fallback or secret material. | 26 |
| `packaging/reminder_engine.py` | Reminder engine: daily pool, tiering, dedup and 19:00 digest trigger (P5 F5.3). | 624 |
| `packaging/replay_harness.py` | Deterministic, offline frozen replay harness for copied JARVIS SQLite data. | 479 |
| `packaging/replay_quota.py` | Fixed-quota inner request allocation. No I/O, model calls or persistent state. | 494 |
| `packaging/requirement_check.py` | Requirement checklist generation and grading (P5 F5.7, 裁决 D-P5-1 / A1 approved). | 103 |
| `packaging/resource_monitor.py` | 资源采样：六类信号 + 岗位断线可观测，写 coord.db 环形快照。 | 736 |
| `packaging/retry_policy.py` | 统一重试与「结果未知」语义（P4 F4.7）：唯一裁决处，纯函数 + 常量，无 IO。 | 101 |
| `packaging/review_lane.py` | Process-wide review admission shared by independent caller threads. | 99 |
| `packaging/ride_state.py` | The one ride JARVIS is currently running, as the phone needs to see it. | 181 |
| `packaging/ride_tracker.py` | Watch the Didi screen and publish the ride it shows. | 156 |
| `packaging/role_alerts.py` | 关键岗位模型断线的告警（2026-11-22 Sir：这些事必须让我知道）。 | 105 |
| `packaging/sandbox_backend.py` | One place that decides which OS sandbox wraps a child process. | 93 |
| `packaging/seatbelt_sandbox.py` | macOS Seatbelt backend for the K0 ``sandbox.exec`` handler. | 122 |
| `packaging/secretary.py` | 秘书分流：消息进来的第一扇窗。 | 800 |
| `packaging/secretary_reads.py` | （无模块说明） | 1267 |
| `packaging/self_evolution.py` | Proposal-only external research; never patches JARVIS or executes candidates. | 1196 |
| `packaging/self_skill.py` | Self-written skills: draft -> static check -> sandbox test -> install -> call. | 1886 |
| `packaging/semantic_memory.py` | Optional semantic (vector) recall layered on the existing FTS5 memory search. | 1776 |
| `packaging/session_context.py` | Assemble per-Session context: this Session's summary + recent msgs + relevant global memory. | 182 |
| `packaging/session_lifecycle.py` | Session lifecycle: direction change, research push, archive scoring and restore. | 1073 |
| `packaging/session_registry.py` | session.db 唯一写入口：Session 实体、关系、引用归属（P1 交付，默认 off）。 | 533 |
| `packaging/session_resume.py` | Private internal task checkpoints; no new user-visible conversation timeline. | 240 |
| `packaging/session_router.py` | Inbound attribution: decide which Session a message belongs to (local FTS5 + light judge). | 1673 |
| `packaging/session_summary.py` | Session 摘要卡：为归属判断与恢复简报生成并维护摘要（P1 交付，默认 off）。 | 246 |
| `packaging/shell_executor.py` | Synchronous argv-based command execution (not a PTY/unified_exec session). | 522 |
| `packaging/shortcut_forge.py` | Deterministic Shortcuts compiler. The LLM supplies intent, never plist fields. | 317 |
| `packaging/shortcut_forge_test_interpreter.py` | Behavioral interpreter for the emitted contract, no Apple execution claimed. | 199 |
| `packaging/shortcut_studio.py` | Shortcut studio: natural language -> signed Apple ``.shortcut`` file. | 1008 |
| `packaging/site_paths.py` | Host filesystem layout. JARVIS_HOME remains the engine's own home. | 67 |
| `packaging/skill_distiller.py` | Distil complex task traces into inert, pending skill proposals. | 409 |
| `packaging/skill_loader.py` | Runtime skill loading, capability-gated APIs and OS-enforced worker sandbox. | 1025 |
| `packaging/skill_manifest.py` | Runtime skill metadata. Declarations do not grant execution permissions. | 326 |
| `packaging/skill_markdown.py` | Instruction-type SKILL.md skills: index now, Markdown body and files on demand. | 776 |
| `packaging/skill_registry.py` | Persistent runtime skill metadata registry with atomic dependency checks. | 349 |
| `packaging/skill_review.py` | Skill proposal review pipeline: static checks -> independent model review -> promotion. | 1037 |
| `packaging/smtp_notify.py` | JARVIS 出站通知：邮件通道（服务器上唯一可用的主动联系通道）。 | 109 |
| `packaging/spend_executor.py` | Spend executor: turn an approved request into a real Alipay transfer. | 201 |
| `packaging/spend_ledger.py` | spend_v1 storage, state machine, strong auth and enrollment. | 3631 |
| `packaging/spend_notify.py` | Push a payment card to Sir's phone when an approval is waiting. | 322 |
| `packaging/spine_card_delivery.py` | Queue one JARVIS spine card into the existing email outbox. | 68 |
| `packaging/spine_cards.py` | Card helpers for the K3.1 control plane. | 178 |
| `packaging/spine_cli.py` | `jarvis why <run>`: one run across the control plane and execution ledgers. | 132 |
| `packaging/spine_company_backend.py` | Company backend for the K3.1 control plane. | 187 |
| `packaging/spine_delegation_backend.py` | Delegation backend for the K3.1 control plane. | 115 |
| `packaging/spine_k0_backend.py` | K0 backend for the K3.1 control plane. | 120 |
| `packaging/spine_mail_inbound.py` | Inbound email reply -> one spine card answer. | 69 |
| `packaging/spine_rules.py` | Trusted rule-file loader for the K3.1 control plane. | 85 |
| `packaging/spine_runtime.py` | Runtime seam for the K3.1 control plane. | 466 |
| `packaging/spine_task_backend.py` | TaskPool backend for the K3.1 control plane. | 123 |
| `packaging/spine_upstream_source.py` | Turn one `upstream_watch` queue entry into a K3.1 event. | 68 |
| `packaging/spine_why.py` | Cross-ledger `why` for one K3.1 run. | 256 |
| `packaging/spine_writer.py` | Cross-process write bridge for the spine fact log (D9). | 137 |
| `packaging/sql_bounded.py` | Bounded retry for idempotent SQLite reads. | 308 |
| `packaging/sql_bounded_write.py` | Bounded retry for daemon.db writes, plus the journal-mode policy. | 408 |
| `packaging/stall_detector.py` | Stall detection for long-term items: ratio vs p90 history and type rules (P5 F5.6). | 144 |
| `packaging/steer_control.py` | P1 dialogue steering. Independent implementation of the supplied specification. | 156 |
| `packaging/stream_response.py` | Text streaming protocol: ordered deltas and exactly one terminal chunk. | 123 |
| `packaging/subprocess_env.py` | Credential-safe subprocess environments and tool-output redaction. | 568 |
| `packaging/switch_model.py` | Fail-closed, offline-safe model-route migration for JARVIS data roots. | 707 |
| `packaging/system_alerts.py` | Durable, bounded system-alert log behind ``GET /v1/system-alerts``. | 315 |
| `packaging/task_api.py` | Durable task adapter with explicit fixture mode and bounded real tool plans. | 1289 |
| `packaging/task_executor.py` | Keyword task routing and text execution through the product chat boundary. | 187 |
| `packaging/task_ledger.py` | P0/P1 dialogue ledger, independent of daemon.db; no model or egress calls. | 515 |
| `packaging/task_presentation.py` | Read-only task phase projection; durable task state remains unchanged. | 50 |
| `packaging/task_scheduler.py` | Single-process threaded agent scheduler; not wired to daemon/inbox. | 841 |
| `packaging/task_workers.py` | Durable background work; one daemon pool, independent dialogue and mail consumers. | 5085 |
| `packaging/think_controller.py` | Local thinking policy. This standalone module is not wired into the daemon. | 1072 |
| `packaging/think_plan.py` | CEO-scheduled think rhythm: policy read, agenda, watch list, todos, summary. | 1598 |
| `packaging/think_schedule.py` | Self-determined thinking cadence. | 1451 |
| `packaging/thought_diagnostics.py` | Opt-in capture of rejected thought responses (diagnostics only). | 167 |
| `packaging/turn_judge.py` | 话语分类器（judge）：判断 Sir 这一句话该走快答还是交后台工人。 | 278 |
| `packaging/turn_policy.py` | 一句话的"执行档位"判定：先看后果，再决定走哪条路。 | 215 |
| `packaging/turn_trace.py` | Turn-trace: what each model call actually saw, for post-hoc review (F5). | 678 |
| `packaging/upstream_watch.py` | 外部项目监控（upstream_watch）：JARVIS 自己盯着关注的 GitHub 库，有像样的更新就交 CEO 判断。 | 3578 |
| `packaging/verify_avatar_web.py` | Offline browser acceptance fixture. Private stdin controls only, no HTTP writes. | 86 |
| `packaging/vision.py` | One-shot JARVIS vision: capture, describe, and emit a camera/vision event. | 620 |
| `packaging/vision_input.py` | Image attachments for JARVIS; no screenshot or network activity on import. | 346 |
| `packaging/voice_web.py` | Same-origin HTTP voice endpoints for the web chat: speech in, speech out. | 1564 |
| `packaging/watch_capabilities.py` | Server-side capability flags for the watch gateway. | 242 |
| `packaging/watch_chat_origin.py` | Gateway-side record of which device started a chat turn. | 250 |
| `packaging/watch_gateway.py` | Device-token gateway for the JARVIS Watch client. | 3825 |
| `packaging/watch_minutes.py` | Device-scoped recording jobs for the configured Lark user. | 167 |
| `packaging/wb_pool.py` | WorkBuddy（腾讯 CodeBuddy）账号池执行器：把 Sir 的四个号当成一个可派活的工人。 | 1427 |
| `packaging/wb_refresh.py` | WorkBuddy 令牌续期：服务器上不依赖 Mac 的 workbuddy-switch。 | 527 |
| `packaging/wb_sandbox.py` | WorkBuddy CLI 的 bwrap 牢笼：空根文件系统 + 显式白名单，默认拒绝访问宿主凭据。 | 360 |
| `packaging/web_tasks.py` | Private loopback document tasks, durable receipts and bounded workers. | 177 |

## 内核层（K0–K4 草案，未全部接线）

| 文件 | 职责 | 行数 |
|---|---|---|
| `src/jarvis/__init__.py` | JARVIS kernel: bootstrap only, no task execution enabled. | 3 |
| `src/jarvis/approval.py` | K1-007 DRAFT; NOT_APPROVED / NOT_FROZEN, runtime_enabled=False. | 446 |
| `src/jarvis/autonomy_budget.py` | K3-006 DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 344 |
| `src/jarvis/autonomy_controls.py` | K3-007 DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 359 |
| `src/jarvis/backup.py` | K0-017 DRAFT: local B1/B2 backup and restore. | 161 |
| `src/jarvis/budget.py` | K1-008 DRAFT: in-memory model budget reservations and accounting. | 208 |
| `src/jarvis/cancellation.py` | K0-014 cancellation DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 256 |
| `src/jarvis/cli.py` | K0-008 CLI DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 301 |
| `src/jarvis/context_builder.py` | K1-009 context-builder DRAFT; NOT_APPROVED / NOT_FROZEN. | 183 |
| `src/jarvis/controlled_release.py` | K4-009 Controlled Release DRAFT; NOT_FROZEN / NOT_APPROVED. | 327 |
| `src/jarvis/domain/__init__.py` | JARVIS domain layer: contract projections only, no persistence, no execution. | 25 |
| `src/jarvis/domain/states.py` | Pure state projections of the K0 machine-readable contracts. | 92 |
| `src/jarvis/environment.py` | Read-only platform inspection and isolated SQLite baseline verification. | 69 |
| `src/jarvis/episodic_memory.py` | K2-003 Episodic Memory DRAFT; NOT_FROZEN / NOT_APPROVED. | 223 |
| `src/jarvis/event_dedup.py` | K3-004 DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 281 |
| `src/jarvis/event_schema.py` | K3-001 DRAFT; NOT_FROZEN, NOT_APPROVED, runtime_enabled=False. | 389 |
| `src/jarvis/event_store.py` | K3-002 Durable Event Store DRAFT; NOT_FROZEN / NOT_APPROVED. | 340 |
| `src/jarvis/fault_injection.py` | K0-015 DRAFT: controlled fault injection for offline fixtures only. | 55 |
| `src/jarvis/health.py` | K0-016 DRAFT: health monitor, structured logging, resource limits. | 173 |
| `src/jarvis/improvement_proposal.py` | K4-005 Improvement Proposal DRAFT; NOT_FROZEN / NOT_APPROVED. | 388 |
| `src/jarvis/intent.py` | K0-011 DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 708 |
| `src/jarvis/isolated_runner.py` | K4-004 DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 314 |
| `src/jarvis/k0/__init__.py` | K0 runtime closure (store, guards, service). | 6 |
| `src/jarvis/k0/_schema_sql.py` | Contract-derived K0 schema DDL. | 39 |
| `src/jarvis/k0/guard.py` | Fail-closed domain guards for the K0 runtime closure. | 795 |
| `src/jarvis/k0/service.py` | K0 最小可运行闭环：submit → 执行 → 对账 → 独立验证。 | 525 |
| `src/jarvis/k0/store.py` | K0 storage: contract-derived schema, bounded retry constants, plan/step writes. | 246 |
| `src/jarvis/k0/tasks/__init__.py` | K0 task kinds v2: governed task execution beyond read-only inventory. | 45 |
| `src/jarvis/k0/tasks/contract.py` | One machine-readable request contract for every K0 task kind. | 273 |
| `src/jarvis/k0/tasks/errors.py` | Task-layer exceptions. | 56 |
| `src/jarvis/k0/tasks/handlers/__init__.py` | Handler registry: kind name → implementation module. | 69 |
| `src/jarvis/k0/tasks/handlers/device_agent.py` | ``device.agent``: hand one instruction to the agent CLI on a device. | 507 |
| `src/jarvis/k0/tasks/handlers/device_command.py` | ``device.command``: enqueue one allowlisted instruction for Sir's devices. | 256 |
| `src/jarvis/k0/tasks/handlers/device_receipt.py` | ``device.receipt``: record what happened to a device envelope. | 152 |
| `src/jarvis/k0/tasks/handlers/root_exec.py` | ``root.exec``: ask the root-side broker to run one argv as root. | 240 |
| `src/jarvis/k0/tasks/handlers/sandbox_exec.py` | ``sandbox.exec``: run one argv inside the OS isolation backend. | 742 |
| `src/jarvis/k0/tasks/handlers/skill_generate.py` | ``skill.generate``: JARVIS writes a skill, proves it, installs it, can call it. | 218 |
| `src/jarvis/k0/tasks/handlers/skill_read.py` | ``skill.read``: read one approved markdown skill (body or reference). | 129 |
| `src/jarvis/k0/tasks/handlers/system_maintain.py` | ``system.maintain``: ask the root-side broker to run one fixed maintenance subcommand. | 122 |
| `src/jarvis/k0/tasks/handlers/unified_diff.py` | A strict, dependency-free unified-diff applier. | 148 |
| `src/jarvis/k0/tasks/handlers/web_fetch.py` | ``web.fetch``: pull one URL into the workspace. | 345 |
| `src/jarvis/k0/tasks/handlers/workspace_write.py` | ``workspace.write``: create, overwrite, append or patch one file. | 159 |
| `src/jarvis/k0/tasks/journal.py` | Append-only ledger for task-layer K0 jobs. | 1059 |
| `src/jarvis/k0/tasks/kinds.py` | Task-kind registry: what each kind may read, write, run and reach. | 172 |
| `src/jarvis/k0/tasks/lease.py` | K0 工作区写租约：写/快照的目标相对路径先经 ``packaging/file_lease.py`` 取租约。 | 113 |
| `src/jarvis/k0/tasks/live.py` | Runtime live-release gate and filesystem safeguards for K0 task jobs. | 161 |
| `src/jarvis/k0/tasks/outcome.py` | Handler return value, kept in its own module to avoid an import cycle. | 22 |
| `src/jarvis/k0/tasks/paths.py` | Workspace-confined filesystem access with dirfd-based checks. | 367 |
| `src/jarvis/k0/tasks/review_policy.py` | 「这条任务要不要过红队评审、生效模式是什么」的唯一判定口径。 | 279 |
| `src/jarvis/k0/tasks/runner.py` | Job runner: validation → ledger → isolated execution → ledger. | 1521 |
| `src/jarvis/k0/tasks/self_dispatch.py` | Self-initiated K0 tasks. | 678 |
| `src/jarvis/k0/tasks/spec.py` | Request normalisation: the shape every task kind receives. | 244 |
| `src/jarvis/k1_approval_outbox.py` | K1 关口 + 出站诚实记账（opt-in，默认 off）。r4：审批方改为 JARVIS 自审。 | 1668 |
| `src/jarvis/k1_self_review.py` | K1 r4：JARVIS 自审关口——确定性规则分级 + 独立模型复核。 | 729 |
| `src/jarvis/memory_schema.py` | K2-001 DRAFT; NOT_FROZEN, NOT_APPROVED, runtime_enabled=False. | 364 |
| `src/jarvis/mock_provider.py` | K1-002 DRAFT mock provider; NOT_FROZEN; runtime_enabled=False. | 159 |
| `src/jarvis/mode.py` | ``JARVIS_K0_MODE`` switch: ``off`` (default) / ``shadow`` / ``on``. | 56 |
| `src/jarvis/model_provider.py` | K1-001 DRAFT: provider-independent call, response and error contracts. | 126 |
| `src/jarvis/openai_adapter.py` | K1-003 DRAFT: OpenAI-compatible Chat Completions transport. | 313 |
| `src/jarvis/outbox.py` | K3-003 DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 325 |
| `src/jarvis/path_control.py` | K0-009 path/permission DRAFT; NOT_APPROVED / NOT_FROZEN, runtime disabled. | 255 |
| `src/jarvis/persona.py` | K2-009 Persona Manager DRAFT; NOT_FROZEN / NOT_APPROVED. | 240 |
| `src/jarvis/plan_history.py` | K1-006 plan history DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 154 |
| `src/jarvis/planner.py` | K0-006 deterministic Planner DRAFT; NOT_FROZEN / NOT_APPROVED. | 280 |
| `src/jarvis/preference_store.py` | K2-005 Preference Store DRAFT; NOT_FROZEN / NOT_APPROVED. | 349 |
| `src/jarvis/prompt_guard.py` | K1-010 prompt-injection heuristic DRAFT; NOT_APPROVED / NOT_FROZEN. | 298 |
| `src/jarvis/provenance.py` | K2-007 Provenance & Conflict DRAFT; NOT_FROZEN / NOT_APPROVED. | 265 |
| `src/jarvis/provider_registry.py` | K1-004 DRAFT provider capability registry. | 200 |
| `src/jarvis/publisher.py` | K0-012 DRAFT; NOT_APPROVED / NOT_FROZEN, runtime_enabled=False. | 332 |
| `src/jarvis/reconciler.py` | K0-013 DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 256 |
| `src/jarvis/recovery.py` | K3-008 DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 408 |
| `src/jarvis/regression_evaluator.py` | K4-007 Regression Evaluator DRAFT; NOT_FROZEN / NOT_APPROVED. | 239 |
| `src/jarvis/release_approval.py` | K4-008 Release Approval DRAFT; NOT_FROZEN / NOT_APPROVED. | 159 |
| `src/jarvis/repository.py` | K0-005 repository: offline fixtures by default, runtime only via the K0 switch. | 536 |
| `src/jarvis/retention.py` | K2-008 Deletion & Retention DRAFT; NOT_FROZEN / NOT_APPROVED. | 252 |
| `src/jarvis/retrieval.py` | K2-006 retrieval DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 299 |
| `src/jarvis/rollback.py` | K4-010 Rollback DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 302 |
| `src/jarvis/scheduler.py` | K3-005 DRAFT; NOT_FROZEN, NOT_APPROVED, runtime_enabled=False. | 389 |
| `src/jarvis/semantic_memory.py` | K2-004 Semantic Memory DRAFT; NOT_FROZEN / NOT_APPROVED. | 208 |
| `src/jarvis/skill_manifest.py` | K4-001 DRAFT; NOT_FROZEN, NOT_APPROVED, runtime_enabled=False. | 215 |
| `src/jarvis/skill_registry.py` | K4-002 Skill Registry DRAFT; NOT_FROZEN / NOT_APPROVED. | 309 |
| `src/jarvis/snapshot.py` | K0-010 input snapshot DRAFT; NOT_FROZEN / NOT_APPROVED, runtime disabled. | 358 |
| `src/jarvis/spine/__init__.py` | K3.1 event/run control plane. | 39 |
| `src/jarvis/spine/decide.py` | Pure decision kernel for K3.1. | 707 |
| `src/jarvis/spine/model.py` | K3.1 control-plane data model. | 185 |
| `src/jarvis/spine/store.py` | SQLite fact store and in-memory projection for the K3.1 control plane. | 174 |
| `src/jarvis/structured_planner.py` | K1-005 structured planner DRAFT; NOT_FROZEN / NOT_APPROVED. | 249 |
| `src/jarvis/test_runner.py` | K4-006 DRAFT; NOT_FROZEN / NOT_APPROVED, runtime_enabled=False. | 376 |
| `src/jarvis/version_manager.py` | K4-003 Version Manager DRAFT; NOT_FROZEN / NOT_APPROVED. | 463 |
| `src/jarvis/worker.py` | K0-007 Worker: offline fixtures by default, runtime only via the K0 switch. | 179 |
| `src/jarvis/working_memory.py` | K2-002 working-memory DRAFT; NOT_APPROVED / NOT_FROZEN. | 146 |

## 客户端

| 位置 | 说明 |
|---|---|
| `apps/web/` | 本机 Web 面板（仅 loopback） |

语音子系统：`voice/` 下 17 个模块、35 个测试文件（独立运行：`PYTHONPATH=voice:packaging pytest voice/tests -q`）。
运行时模块合计：`packaging/` 下 816 个 .py（含测试）。
