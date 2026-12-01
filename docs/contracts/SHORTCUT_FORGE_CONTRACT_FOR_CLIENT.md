# 快捷指令 Forge 客户端契约（Watch gateway r10）

本契约对应基于 baa7171fa213915530264708c10560bd90aaf51d 的 watch-api-r10-forge 候选。实现模型为 gpt-6.1-sol（custom:77api-sol），线上意图规划沿用 deepseek-chat。功能只改 Watch 快捷指令服务，不涉及 apps/。

POST `/v1/shortcuts/generate` 保留 `name`、`file`、`summary`、`actions: string[]`。`file` 是可匿名下载的随机能力 URL；不要把它记录到公开日志。新增：

```json
{
  "actions_detail": [
    {"identifier":"is.workflow.actions.date","params":{"UUID":"...","WFDateActionMode":"Current Date"}}
  ],
  "triggers": [
    {"identifier":"com.apple.shortcuts.WFTimeOfDayTrigger.at_time_on_recurring_day",
     "params":{"WFTimeComponents":{"hour":8,"minute":0}},
     "workflow":{"WFTriggerIdentifier":"WFTimeOfDayTrigger","WFTriggerUUID":"...",
                 "WFTriggerSerializedParameters":{"WFTime":"2001-01-01T00:00:00"}}}
  ],
  "unsupported_capabilities": [{"code":"dingtalk_fast_checkin_required","message":"需在钉钉开启『极速打卡』（一次性），快捷指令无法代按打卡按钮"}],
  "import_questions": [{"Category":"Parameter","ActionIndex":31,"ParameterKey":"WFTextActionText","Text":"公司完整地址（含城市、街道及门牌）？","DefaultValue":""}],
  "planner":"llm"
}
```

上面 ActionIndex 只是样例。必须按响应数组解释，不能硬编码：它是 `actions_detail` / `WFWorkflowActions` 的零起始下标，ParameterKey 是对应动作的导入时替换参数。地址与半径通过苹果原生导入问题提问，不通过我们的聊天或后端收集；导入后的文件会含个人配置，请勿公开分享。定位授权由系统首次运行管理。

`triggers[].identifier/params` 是本机 ToolKit 的作者模型；`workflow` 是实际写入 plist 的系统导出载体。两种名字不同：`WFTimeComponents` 在导出载体里为 `WFTime` NSDate。JSON 的日期是 plist UTC 日期表示，不是显示时区；界面显示时间取 `params.WFTimeComponents`。生成服务按宿主本地时区序列化，当前宿主 Asia/Shanghai；跨时区导入、旅行和夏令时需要真机验收，未验证前不可宣称跨时区正确。

summary 仅描述动作实际行为，不含自动化页、手动添加或编辑指导。客户端应将 unsupported_capabilities 单独展示，不能用“自动打卡成功”等文案替换实际通知。

固定用例采用时间表加位置确认：08:00、08:15、08:30、08:45；12:00、12:15、12:30、12:45；18:00、18:15、18:30、18:45。半开时段 [08:00,09:00)、[12:00,13:00)、[18:00,19:00)。位置触发器的私人地点无法可靠从动作导入问题绑定，因此不生成缺地点的围栏。每次运行先判断周日和时段，再读取公司地址、半径及当前位置，比较直线公里距离，范围内打开公开钉钉考勤 URL 并通知，范围外只通知。不在规定时段或周日直接停止；每15分钟可能重复打开，不承诺到达瞬间触发或去重。

unsupported_capabilities 枚举：

| code | message |
|---|---|
| dingtalk_fast_checkin_required | 需在钉钉开启『极速打卡』（一次性），快捷指令无法代按打卡按钮 |
| ios_trigger_confirmation_unverified | iOS 导入触发器是否运行前询问、锁屏运行及定位授权后的执行行为仍需真机确认 |
| dingtalk_app_intent_unverified | 本机未安装钉钉，无法核实其 App Intent；使用公开 URL scheme 打开钉钉考勤页 |
| location_polling_schedule | 位置触发器无法通过动作导入问题可靠填写，改为每个时段内每15分钟检查当前位置；未承诺连续地理围栏或恰好到达时触发 |
| automation_not_compiled | 该触发条件尚无法完整表达；当前文件仅包含所列动作 |
| intent_not_supported | 请求无法表达时 HTTP 422，error 与此条 message 提供原因 |

单个非法动作、参数或意图导致整批丢弃，规则回退从原句重建；规则也不合法就返回错误，无部分签名交付。LLM 仅输出意图；兼容历史简单动作 JSON 输入仍经过旧严格白名单，复杂 plist 参数不能由 LLM 指定。ToolKit 数据库不可用时失败关闭。

必须由客户端真机确认（iOS 27+）：

- 匿名下载后点“添加快捷指令”，系统显示全部真实动作，无任何“未知操作”。
- 导入过程只提问公司完整地址、半径；填完无需进入编辑器修改即可运行。
- 12个触发器显示 08/12/18 时段的正确本地时间；无需另建自动化；重复规则、触发启用和“运行前询问”状态明确。macOS 导入预览会显示“配置此自动化”，不能据此承诺 iPhone 静默自动启用。
- 周日停止，周一至周六范围内打开考勤，范围外只通知；时段外手动运行停止。
- 地址解析、米/公里换算与半径边界正确；定位拒绝时不打开钉钉。
- 实际钉钉版本接受 URL，极速打卡已开启时确实完成打卡；服务端不声称已完成。
- 锁屏、后台、首次授权、未安装钉钉、跨时区、时段边界、连续触发去重表现。

本机验证边界：Apple `shortcuts sign -m anyone` 与 AEA1/LZFSE/Apple Archive 读回证明字段保留；ActionKit 原生实例化证明动作已知，不能证明 iPhone 后台执行或钉钉真实打卡。发布状态以 HANDOFF/验收回执为准。
