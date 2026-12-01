# JARVIS Watch 设备网关（8443 公开入口）
#
# 放进 jarvis-wss.conf 的 8443 server，必须排在 `location /` 之前。
# 由 Hermes 审阅后安装；DS 不改服务器。
#
# 设计要点：
#   * 只有 /watch/v1/ 下发到 127.0.0.1:8768，其余路径维持原行为；
#   * 透传的 X-Watch-Pair-Via 一律清空，配对取码页只能走 8899 的登录保护；
#   * 6m 上限对应 ASR 的 5 MiB 音频 + 少量开销；
#   * chat 上游超时 300 秒，nginx 读到 320 秒。
#
# rwg1 整改：
#   * 上游关掉 keep-alive（Connection: close）。网关在认证失败等提前返回路径
#     本来就会关连接，这里显式关闭避免 nginx 复用，堵死请求走私；
#   * 公开入口按 IP 限流 + 限并发。zone 需在 http 块定义：
#       limit_req_zone  $binary_remote_addr  zone=watch_api:10m   rate=5r/s;
#       limit_conn_zone $binary_remote_addr  zone=watch_conn:10m;

location = /watch/v1/pair {
    limit_req zone=watch_api burst=8 nodelay;
    limit_req_status 429;
    limit_conn watch_conn 10;
    client_max_body_size 1k;
    proxy_pass http://127.0.0.1:8768/v1/pair;
    proxy_http_version 1.1;
    proxy_set_header Host 127.0.0.1:8768;
    proxy_set_header Connection "close";
    proxy_set_header X-Real-IP $remote_addr;
    # rwg1 low: the exact-match pair location must also clear the header.
    proxy_set_header X-Watch-Pair-Via "";
}

# rwg4 low: ASR is the only route with a large body (5 MiB audio); give it 6m.
location = /watch/v1/asr {
    limit_req zone=watch_api burst=8 nodelay;
    limit_req_status 429;
    limit_conn watch_conn 10;
    client_max_body_size 6m;
    proxy_pass http://127.0.0.1:8768/v1/asr;
    proxy_http_version 1.1;
    proxy_set_header Host 127.0.0.1:8768;
    proxy_set_header Connection "close";
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Watch-Pair-Via "";
    # rwg5 medium #4: the gateway's ASR timeout is 90s; don't let nginx's 60s
    # default cut it off first.
    proxy_read_timeout 120s;
    proxy_send_timeout 120s;
}

location ^~ /watch/v1/ {
    limit_req zone=watch_api burst=8 nodelay;
    limit_req_status 429;
    limit_conn watch_conn 10;
    proxy_pass http://127.0.0.1:8768/v1/;
    proxy_http_version 1.1;
    proxy_set_header Host 127.0.0.1:8768;
    proxy_set_header Connection "close";
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Watch-Pair-Via "";
    # rwg4 low: everything else is at most chat's 64 KiB.
    client_max_body_size 64k;
    proxy_read_timeout 320s;
    proxy_send_timeout 320s;
    access_log /var/log/nginx/jarvis-watch.log;
}
