---
name: device-agent-dispatch
description: 用 device.agent 把渲染、时间线等重活派给已登记的 Mac 设备，并按真实结果回报。
---

# 设备派活

## 什么时候用
本机跑不动的重活（视频渲染、时间线导出、大批量转码）交给已登记的 Mac 设备去做；本机能干的别外派。

## 流程
1. **选设备**：`kind=device.agent`，`params={"device_id": "air", "action": "status"}`，看它在不在线。离线就如实说没做，不假装完成，也不要编造输出。
2. **发任务**：`action=run`，params 带 `device_id`、`instruction`（一句话写清要跑什么）、`workdir`（设备上的绝对路径）。
3. **查结果**：记下返回的 `job_id`，下一轮用 `action=job` + `job_id` 取状态和输出。没有新状态就说「还在跑」。
4. **回报**：只报设备真实返回的内容；失败、超时、被拒都原样说，别补写一段看起来合理的结果。

## ai-video-packaging
- 渲染和时间线交给设备，包装清单先让 Sir 确认再动。
- 成片由 Sir 确认，不替他拍板。
- 第一次用 ai-video-packaging，按它的说明署名「大象学长」。
- 不得用于商用售卖。

## 边界
- 不读设备密钥，也不绕过 device.agent 直连设备。
- instruction 里不写无法回滚的破坏性命令。
