# A3 边缘服务结果

## 已实现

- `scripts/senses_hub/track_receiver.py`
  - 默认监听 `127.0.0.1:8776`（`TRACK_HOST`/`TRACK_PORT` 可配）。
  - 局域网/Tailscale 只能通过显式 `TRACK_HOST` 暴露；不再默认绑定 `0.0.0.0`。
  - `/api`、`/health` 继续要求令牌路径或 `X-Hermes-Token`；`/healthz` 只作存活探针。
  - 增加静态 `self_evaluate()`，声明 `reads_from=(SENSES_ROOT,SENSES_TOKEN_FILE)`，不打开监听、不读令牌。

- `packaging/watch_gateway.py`
  - 默认 `JARVIS_WATCH_BIND=127.0.0.1:8768`。
  - 监听地址可显式设为具体 LAN/Tailscale IP；拒绝 `0.0.0.0`、`::`、组播和非法端口，避免配置错误变成全网监听。
  - `JARVIS_WATCH_UPSTREAM` 仍限制 loopback。
  - 增加静态 `self_evaluate()`，声明 `reads_from=(jarvis-web,watch-devices.json)`。

- `packaging/edge_availability.py`
  - macOS 上将 `mihomo` 和 `headless_browser` 明确标记 `unavailable`。
  - 其他平台也不宣称可用，只有 `not_verified`；不探测 PATH、代理、浏览器或网络。

- `components/agent_engine/upstream/hermes_cli/doctor_live.py`
  - macOS 的 Browser live probe 明确返回 `skip (unavailable on macOS: managed headless runtime absent)`，不调用 agent-browser/Playwright。

## nginx 端口、路径、auth 替代

仓内只读发现：

- `deploy/nginx/watch-gateway-8443.conf.inc`：公开入口由上层 server 提供 TLS；`/watch/v1/pair`、`/watch/v1/asr`、`/watch/v1/` 反代到本机 8768。配置了 `limit_req`、`limit_conn`、body 上限、超时、清空 `X-Watch-Pair-Via`。
- `deploy/nginx/watch-gateway-8899.conf.inc`：`/watch-pair/` 使用 `auth_request /__sir_auth` 后，经 `/run/jarvis-watch/gateway.sock` 访问 `/internal/pair-code`；网关在 Linux 用 `SO_PEERCRED` 校验 nginx worker UID。
- nginx 片段未声明证书文件、域名或真实凭据；TLS/域名/安装状态未验。没有发现 senses receiver 的仓内 nginx 片段或 systemd unit，不能给手机/手表发布地址。
- 认证替代：保留 watch device bearer token（网关 ledger 失败返回 `503 gateway_unavailable`）；公网/局域网入口必须由 TLS 反代承载，并保留 `/watch/v1/` 的设备令牌认证。senses receiver 保留令牌路径/header；不以来源 IP 代替鉴权。

## 父分支需登记

- `watch_gateway`: `reads_from=(jarvis-web, watch-devices.json)`；`self_evaluate` 已实现；测试 `packaging/test_watch_gateway.py`。
- `track_receiver`: `reads_from=(SENSES_ROOT, SENSES_TOKEN_FILE)`；`self_evaluate` 已实现；尚无专门 receiver 测试文件，需父分支登记运行入口/补测试。
- `edge_availability`: `reads_from=(platform.system,)`；`self_evaluate` 已实现；登记为边缘能力守卫，不能把 `not_verified` 升格为 available。

## 验证与限制

- `py_compile`：通过（4 个改动/新增 Python 文件及 watch 测试）。
- `watch_gateway` 新增绑定测试：单测通过；完整 48 条中 47 通过、2 跳过、1 个既有超时/拒绝映射失败（`test_11...` 在当前 macOS Python 3.9 环境返回 502 而断言 504），该失败不由本改动触发。
- `edge_availability`：Darwin/Linux 判定断言通过；track receiver 默认监听断言通过。
- 当前机器没有 `systemctl`、`nginx`、`mihomo`、`bwrap`、`journalctl`、`systemd-run`；未执行生产服务、未访问服务器、未读任何凭据值。
- `deploy/systemd/jarvis-watch-gateway.service`：默认仍是回环；systemd 的 `IPAddressAllow` 已列出显式私网/Tailscale 网段，应用层仍拒绝 wildcard。
