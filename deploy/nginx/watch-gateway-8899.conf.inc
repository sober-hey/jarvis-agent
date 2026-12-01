# JARVIS Watch 配对取码页（8899，需浏览器登录）
#
# 放进 sir-apps.conf 的 8899 server。auth_request 保护，未登录不进服务。
#
# rwg1 high #2：取码页不再走 TCP 网关、不再靠 X-Watch-Pair-Via 这种可伪造的
# 头，而是转发到网关的本地 Unix socket，由网关用 SO_PEERCRED 校验对端进程
# 凭据（即 nginx worker 的 uid）。
# rwg2 medium #5：socket 移到 /run/jarvis-watch/gateway.sock（RuntimeDirectory）。

location = /watch-pair/ {
    auth_request /__sir_auth;
    proxy_pass http://unix:/run/jarvis-watch/gateway.sock:/internal/pair-code;
    proxy_set_header Host localhost;
    proxy_cache off;
}
