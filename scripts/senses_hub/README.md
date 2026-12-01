# senses_hub：手机数据接收与健康入库（2026-10-27 从 Mac 生活中枢搬来）

- `track_receiver.py`：Overland 轨迹（POST /<令牌>/api）与 Health Auto Export（POST /<令牌>/health）接收端。
  服务器上只听 127.0.0.1:8776，公网入口由 Tailscale Funnel 反代。令牌 /etc/jarvis/receiver_token.env。
- `hub_ingest.py`：health/raw 下的 HAE 批次 → health/health.db（幂等），由 jarvis-senses-ingest.timer 每 5 分钟跑。
- 数据根 `SENSES_ROOT=/var/lib/jarvis/senses`，结构与 Mac `/Volumes/扩展硬盘/hermes` 相同：
  tracks/、health/、lifelog/data（录音转写，由 Mac 推送）、lifelog/browser_history/chrome、activitywatch/。
- 守护进程的感知适配器读同一个根（环境变量 JARVIS_SENSES_ROOT）。
