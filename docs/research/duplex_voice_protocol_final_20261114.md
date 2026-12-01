# 全双工语音协议定稿 v1.1（客户端唯一口径）

版本：`duplex-v1.1` ｜ 日期：2026-11-14 ｜ 适用：iPhone + Watch（Mac 不做）｜ 服务端：MOSS-Live 首发

> 之前交接包 §2 与契约 §3.3 有出入，**以本文件为准**。旧包里的协议表作废，字段名一个不改，只收紧口径。

---

## 0. 变更摘要（v1.0 → v1.1）

1. 下行 `audio` **新增 `chunk_id`**（服务端生成，客户端原样回填 `playback_chunk_played`）。
2. 新增 `duplex_hello`：`call_start` 后服务端先发，带协议版本与能力。
3. `duplex_state` 正式包含 `degraded_pending`；`degraded` 只用于“已切 cascade”提示。
4. 通话建立失败统一用 `error{code}`；**取消 `call_error`**（从未实现）。
5. 下行音频**固定 16 kHz** PCM16（24 kHz 暂不支持）。
6. 控制类消息**不带 generation**；generation 只属于音频与播放回执。
7. `playback_completed` 与旧 `playback_done` 都接受，后者等价“最后一块已播完”。

---

## 1. 连接与鉴权

- URL：`ws://<gateway-host>:8765`（无 path，根路径）
- 鉴权：WebSocket 握手头 `Authorization: Bearer <voice-gateway.token>`
- 令牌：与现有语音网关同一个 `~/.jarvis/voice-gateway.token`（0600，32 字节 hex）；**不是** `JarvisBackend` 的基址/令牌，语音网关是独立进程、独立端口
- 当前开发网关（MacBook Air，Tailscale）：`ws://100.64.0.1:8765`
  - 同 Wi-Fi 可用 `ws://192.168.1.15:8765`
  - 令牌文件：网关机 `~/.jarvis/voice-gateway.token`；已同步到 Mac mini `~/.jarvis/voice-gateway.token`（0600），客户端构建时读取，不要提交仓库
- 健康：网关数据根 `gateway-status.json` 的 `duplex_active` / `duplex_sessions`

## 2. 握手时序

```
客户端 → hello {device_id, device_type, sample_rate:16000, channels:1,
                encoding:"pcm_s16le", stream_pcm:true, state:{...},
                duplex:{supported:true,aec:"apple-voice-processing",
                        speaker_gate:"on-device",max_frame_ms:20}}
服务端 → （无 hello_ack；hello 成功后直接进入待机）
客户端 → call_start
服务端 → duplex_hello {protocol:"duplex-v1.1",provider:"mosslive",
                       audio:{format:"pcm_s16le",sample_rate:16000,channels:1,chunk_id:true},
                       states:[...],features:{...}}
服务端 → duplex_state connecting → listening
```

**注意**：`hello` 必须带 `state:{}`（哪怕是空对象），否则服务端按 invalid_control 拒绝。

---

## 3. 客户端 → 服务端

| type | 字段 | generation | 说明 |
|---|---|---|---|
| `hello` | 见上 | 否 | 必须在 call_start 前 |
| `call_start` | — | 否（带了也忽略） | 进入通话；服务端建 MOSS 会话 |
| `call_end` | — | 否（带了也忽略） | 挂断 |
| `duplex_mute` | `muted:bool` | 否 | 静音按钮 |
| `duplex_decision` | `decision:"cascade"\|"end"` | 否 | 收到 degraded_pending 后 10 秒内回 |
| `other_speaker` | — | 否 | 端侧声纹判为他人；服务端记录，暂不触发让路台词（v1.2 再做） |
| `audio` | `format:"pcm_s16le", sample_rate:16000, channels:1, data:base64` | 否 | 连续上行，20 ms 一帧，静音也发 |
| `playback_chunk_played` | `generation, chunk_id, played_ms` | **是** | 每块真正播完后发 |
| `playback_interrupted` | `generation, played_ms` | **是** | 打断/挂断时发，误差 ≤150 ms |
| `playback_completed` | `generation` | **是** | 整段播完；旧 `playback_done` 等价 |

---

## 4. 服务端 → 客户端

| type | 字段 | 说明 |
|---|---|---|
| `duplex_hello` | `protocol, provider, server_version, audio{format,sample_rate,channels,chunk_id}, states[], features{}` | 版本通告；`server_version` 当前 `voice-2026.11.15-3`（假网关为 `fake-2026.11.15-3`） |
| `duplex_state` | `state`：`connecting` / `listening` / `thinking` / `speaking` / `degraded_pending` / `degraded` / `ended`；可选 `error`、`options`、`mode`、`reason` | 状态唯一来源 |
| `user_transcript` | `text, final` | 字幕 |
| `assistant_transcript` | `text, final` | 字幕 |
| `audio` | `format:"pcm_s16le", sample_rate:16000, channels:1, generation, chunk_id, data:base64` | 下行音频，**必带 chunk_id** |
| `selected` | — | **设备仲裁事件**（网关既有协议）：本设备成为唯一 owner，可采集/播放；duplex 下仅作信息，不改变 `duplex_state` |
| `suppressed` | — | **设备仲裁事件**：另一台设备是 owner，本设备不得采集/播放 |
| `error` | `code`：`duplex_disabled` / `duplex_busy` / `persona_unavailable` / `hello_required` / `invalid_control` / `invalid_audio` / `connect_failed:<HTTP>`；建立失败带 `retryable:true` | 建立/协议错误；启动失败**不**发 `degraded` |

### 4.1 设备仲裁事件（不是 duplex_state）

`selected` / `suppressed` 是语音网关既有的多设备仲裁消息，**不属于** `duplex_state` 状态机：

- `selected`：本设备拿到 owner，可以采集与播放；客户端可忽略，不要把它当作 `listening`。
- `suppressed`：另一台设备是 owner；本设备必须停止采集/播放，等待再次 `selected`。
- 这两条在 `hello` 之后和 owner 变化时出现；`call_start` 后先看到 `selected` 是正常的。

---

## 5. 七个问题的定稿回答

1. **控制消息带 generation 吗？**
   `call_start`、`call_end`、`duplex_mute`、`duplex_decision`、`other_speaker` **都不带**；服务端忽略多余字段。generation 只用于 `audio` 与 `playback_*`。

2. **`duplex_state` 含 `degraded_pending` 吗？**
   **含**。集合：`connecting / listening / thinking / speaking / degraded_pending / degraded / ended`。契约 §3.3 漏了，已由本文件更正。

3. **失败事件是 `error{code}` 还是 `call_error`？**
   **`error{code}`**。运行期失败用 `duplex_state{state:"degraded_pending", error, options:["cascade","end"]}`。`call_error` 取消，不存在。

4. **下行采样率固定 16 k 还是 24 k？**
   **固定 16 kHz**，`pcm_s16le`，单声道。v1.1 不支持 24 k；服务端已把 MOSS 48 k 转 16 k。

5. **下行 `audio` 是否带 `chunk_id`？**
   **带**。服务端生成不透明字符串（当前为 `run_id-seq`），客户端原样回填 `playback_chunk_played.chunk_id`。若某条消息缺 `chunk_id`（旧服务端），客户端用 `run_id + ":" + generation` 兜底，并上报一次 `missing_chunk_id`；v1.1 服务端不会缺。

6. **`decision=end` 的真实下行是什么？**
   `duplex_state {state:"ended", reason:"degraded_end"}`。不是 `call_ended`，也不是 `degraded(mode=end)`。
   选 `cascade` 时：先 `duplex_state ended`，再 `duplex_state {state:"degraded", mode:"cascade"}`。

7. **`playback_completed` 与 `playback_done` 是否兼容？**
   **兼容**。`playback_completed` 优先；`playback_done` 视为“最后一块已播完”，服务端按最后 `chunk_id` 回执。

---

## 6. 版本通告

服务端在每次 `call_start` 后发：

```json
{"type":"duplex_hello","protocol":"duplex-v1.1","provider":"mosslive","server_version":"voice-2026.11.15-3",
 "audio":{"format":"pcm_s16le","sample_rate":16000,"channels":1,"chunk_id":true},
 "states":["connecting","listening","thinking","speaking","degraded_pending","degraded","ended"],
 "features":{"playback_chunk_played":true,"playback_completed":true,"degraded_decision":true}}
```

客户端以 `duplex_hello.protocol` 为准；不等于 `duplex-v1.1` 时按旧口径降级，不猜。`server_version` 仅用于诊断与灰度，不参与协议判定。

## 7. 假网关同步说明（包 v1.1.1）

`tools/duplex_fake_gateway.py` 已同步到 v1.1：
- `hello` 必须带 `state:{}`，否则回 `error{code:"invalid_control"}`；
- `hello` 后发 `selected`；
- `call_start` 后发 `duplex_hello{protocol:"duplex-v1.1", server_version:"fake-2026.11.15-3"}`；
- `duplex_decision=cascade` → `ended(reason:"degraded_cascade")` + `degraded(mode:"cascade")`；
- `duplex_decision=end` → `ended(reason:"degraded_end")`；
- `call_end` → `ended(reason:"hangup")`；
- 开发专用 `{"type":"test_degrade"}` 会发 `degraded_pending`（仅测试降级时序，不属于正式协议）。
- 开发专用 `{"type":"test_start_fail"}` 会发 `{"type":"error","code":"connect_failed:429","retryable":true}`，用于测试启动失败重试。

**降级时序的最终验收以真网关为准**；假网关只做行为演练。

---

## 8. 账号下发网关凭据（v1.1.1 新增）

客户端登录后自动调用，**不允许手填令牌**：

```
GET /watch/v1/voice/gateway
Authorization: Bearer <设备账号 token>
```

200 响应（字段定稿）：

```json
{
  "gateway_url": "wss://sobermacbook-air.tail38c527.ts.net:8443",
  "fallback_urls": ["ws://100.64.0.1:8765", "ws://192.168.1.15:8765"],
  "token": "<与请求同一个设备账号 token>",
  "expires_at": 1826178543,
  "protocol": "duplex-v1.1",
  "auth": "device_token"
}
```

- `gateway_url`：**首选公网 WSS**（Tailscale Funnel `:8443`），iPhone 不需要登录 tailnet、不需要关代理；客户端必须用这个值，不要硬编码。服务端可用 `JARVIS_VOICE_GATEWAY_URL` 改写。
- `fallback_urls`：按序尝试；当前为 Tailscale `ws://100.64.0.1:8765` 与局域网 `ws://192.168.1.15:8765`。**注意**：`192.168.1.15` 是网关所在虚拟机的 NAT 地址，Mac mini/iPhone 直连不可达；该地址仅作兜底，首选公网 WSS 已可用。服务端可用 `JARVIS_VOICE_GATEWAY_FALLBACKS`（逗号分隔）改写。
- `token`：**就是设备账号 token 本身**，语音网关 8765/8443 用同一份设备账本校验；设备撤销/登出后立即失效。
- 语音网关同时保留**共享运维 token**（仅服务器本机/脚本使用）；客户端**不要**使用共享 token。用共享 token 调本路由得到 401 是预期，不是故障。
- `expires_at`：Unix 秒，建议刷新时间（当前按 365 天给出）；真正失效以 401 为准，收到 401 重新调本路由。
- `protocol` / `auth`：可选，客户端可用于断言；不识别时忽略。
- 路由未部署/未开通时返回 **404**，客户端显示“服务端尚未按账号下发语音网关凭据”，不回退手填。

客户端不保存 `gateway_url` 到代码，只存 Keychain 的 token 与运行时 url。
