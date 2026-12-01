#!/usr/bin/env python3
"""百度网盘客户端（纯标准库，无第三方依赖）。

协议参数取自 alist 的 baidu_netdisk 驱动（实战验证过的实现），不是照文档猜的。
关键点：
- access_token 30 天，refresh_token 10 年但**一次性**——每次刷新都会返回新的，
  必须原子落盘；刷新失败一次旧的就作废，需重新授权。
- 所有请求把 access_token 放在 query 上，且必须带 User-Agent: pan.baidu.com。
- errno ∈ {111, -6, 20016} 表示 token 失效 → 自动刷新后重试一次。
- 分片固定 4MB（非会员），block_list 是各分片 MD5，content-md5 是整文件 MD5，
  slice-md5 是前 256KB 的 MD5（用于秒传）。
- 文件必须放在 /apps/<产品名>/ 下；不允许空文件。

用法:
  python3 baidu_client.py auth-url          # 生成授权链接（人工点一次）
  python3 baidu_client.py exchange <code>   # 用授权码换 token
  python3 baidu_client.py whoami            # 验证 token 有效性 + 会员类型
  python3 baidu_client.py ls [/apps/...]
  python3 baidu_client.py put <本地文件> [远端目录]
  python3 baidu_client.py get <远端路径> <本地文件>
  python3 baidu_client.py rm <远端路径>
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERMES = Path(os.environ.get("HERMES_HOME", "/Volumes/扩展硬盘/hermes/.hermes"))
ENV = HERMES / ".env"
TOKENS = HERMES / "baidu_tokens.json"
UA = "pan.baidu.com"
API = "https://pan.baidu.com/rest/2.0"
UPLOAD_FALLBACK = "https://d.pcs.baidu.com"
SLICE = 4 * 1024 * 1024
TOKEN_ERRNOS = {111, -6, 20016}
NET_ATTEMPTS = 4  # 单次请求遇到网络抖动（Broken pipe/reset/timeout）的重试上限


def env_load() -> dict:
    out = {}
    for raw in ENV.read_text(errors="ignore").splitlines():
        raw = raw.strip()
        if raw and not raw.startswith("#") and "=" in raw:
            k, v = raw.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    return out


class Baidu:
    def __init__(self, cfg: dict | None = None, token_file: Path = TOKENS):
        c = cfg or env_load()
        self.app_key = c.get("BAIDU_APP_KEY", "")
        self.secret = c.get("BAIDU_SECRET_KEY", "")
        self.tf = token_file
        self.tok = json.loads(self.tf.read_text()) if self.tf.exists() else {}
        if not self.app_key or not self.secret:
            raise RuntimeError("BAIDU_APP_KEY / BAIDU_SECRET_KEY 缺失")

    # ── OAuth ───────────────────────────────────────────────
    def auth_url(self, redirect: str = "oob") -> str:
        return "https://openapi.baidu.com/oauth/2.0/authorize?" + urllib.parse.urlencode(
            {
                "response_type": "code",
                "client_id": self.app_key,
                "redirect_uri": redirect,
                "scope": "basic,netdisk",
                "display": "page",
            }
        )

    def _save_tokens(self, d: dict) -> None:
        """原子写：token 是单次使用的，写坏一次就要重新人工授权。"""
        tmp = self.tf.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=2))
        os.chmod(tmp, 0o600)
        tmp.replace(self.tf)

    def exchange_code(self, code: str, redirect: str = "oob") -> dict:
        q = urllib.parse.urlencode(
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": self.app_key,
                "client_secret": self.secret,
                "redirect_uri": redirect,
            }
        )
        d = json.loads(self._plain(f"https://openapi.baidu.com/oauth/2.0/token?{q}"))
        if "error" in d:
            raise RuntimeError(f"{d.get('error')}: {d.get('error_description')}")
        self._save_tokens(
            {
                "access_token": d["access_token"],
                "refresh_token": d["refresh_token"],
                "expires_at": time.time() + int(d.get("expires_in", 2592000)),
                "scope": d.get("scope", ""),
            }
        )
        self.tok = json.loads(self.tf.read_text())
        return self.tok

    def refresh(self) -> None:
        q = urllib.parse.urlencode(
            {
                "grant_type": "refresh_token",
                "refresh_token": self.tok.get("refresh_token", ""),
                "client_id": self.app_key,
                "client_secret": self.secret,
            }
        )
        d = json.loads(self._plain(f"https://openapi.baidu.com/oauth/2.0/token?{q}"))
        if "error" in d or not d.get("refresh_token"):
            raise RuntimeError(f"刷新失败（需重新授权）: {d.get('error', d)}")
        self._save_tokens(
            {
                "access_token": d["access_token"],
                "refresh_token": d["refresh_token"],
                "expires_at": time.time() + int(d.get("expires_in", 2592000)),
                "scope": d.get("scope", self.tok.get("scope", "")),
            }
        )
        self.tok = json.loads(self.tf.read_text())

    def _plain(self, url: str) -> bytes:
        """OAuth 端点出错时返回的是 HTTP 400 + JSON 错误体，必须把错误体读出来，
        否则参数错/授权码过期会变成不可读的 traceback。"""
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            return e.read()

    # ── 通用请求 ────────────────────────────────────────────
    def _post(
        self,
        path: str,
        query: dict,
        form: dict | None = None,
        body: bytes | None = None,
        ctype: str | None = None,
        base: str = API,
        absolute: str | None = None,
    ) -> dict:
        url = absolute or (base + path)
        q = dict(query)
        q["access_token"] = self.tok.get("access_token", "")
        url = f"{url}?{urllib.parse.urlencode(q)}"
        data = (
            body
            if body is not None
            else (
                urllib.parse.urlencode(form, quote_via=urllib.parse.quote).encode() if form else b""
            )
        )
        hdr = {"User-Agent": UA}
        if ctype:
            hdr["Content-Type"] = ctype
        req = urllib.request.Request(url, data=data, headers=hdr, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=300) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            raw = e.read()
            try:
                return json.loads(raw)
            except Exception as exc:
                raise RuntimeError(f"HTTP {e.code}: {raw[:200]!r}") from exc

    def call(
        self,
        path: str,
        query: dict,
        form: dict | None = None,
        absolute: str | None = None,
        ctype: str | None = None,
        body: bytes | None = None,
        retry: bool = True,
    ) -> dict:
        # 2026-10-11 修：分片上传（4MB/片，900MB 级 = 200+ 片）此前**任何一片网络抖动
        # 都作废整次上传** —— 实测周份上传连续两跳死在单片 Broken pipe。现在网络异常按
        # 指数退避重试 NET_ATTEMPTS 次；token 失效仍走刷新后重试一次的老路。
        last: Exception | None = None
        for attempt in range(1, NET_ATTEMPTS + 1):
            try:
                d = self._post(path, query, form, body, ctype, absolute=absolute)
            except Exception as exc:
                last = exc
                if attempt >= NET_ATTEMPTS:
                    raise
                time.sleep(min(2**attempt, 20))
                continue
            if d.get("errno") in TOKEN_ERRNOS and retry:
                self.refresh()
                d = self._post(path, query, form, body, ctype, absolute=absolute)
            return d
        raise last  # pragma: no cover  （循环要么 return 要么 raise）

    def get(self, path: str, params: dict, retry: bool = True) -> dict:
        q = dict(params)
        q["access_token"] = self.tok.get("access_token", "")
        url = f"{API}{path}?{urllib.parse.urlencode(q)}"
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                d = json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            try:
                d = json.loads(e.read() or b"{}")
            except Exception:
                d = {"errno": -999, "raw": f"HTTP {e.code}"}
        if d.get("errno") in TOKEN_ERRNOS and retry:
            self.refresh()
            return self.get(path, params, retry=False)
        return d

    # ── 网盘操作 ────────────────────────────────────────────
    def uinfo(self) -> dict:
        d = self.get("/xpan/nas", {"method": "uinfo"})
        if d.get("errno"):
            raise RuntimeError(f"uinfo 失败 errno={d['errno']}")
        return d

    def ls(self, d: str = "/") -> list[dict]:
        out, start = [], 0
        while True:
            r = self.get(
                "/xpan/file",
                {"method": "list", "dir": d, "web": "web", "start": start, "limit": 200},
            )
            if r.get("errno"):
                raise RuntimeError(f"list 失败 errno={r['errno']} ({d})")
            items = r.get("list", [])
            out += items
            if len(items) < 200:
                return out
            start += 200

    def mkdir(self, path: str) -> dict:
        return self.call(
            "/xpan/file",
            {"method": "create"},
            {"path": path, "size": "0", "isdir": "1", "rtype": "3"},
        )

    def rm(self, paths: list[str]) -> dict:
        return self.call(
            "/xpan/file",
            {"method": "filemanager", "opera": "delete"},
            {"async": "0", "filelist": json.dumps(paths), "ondup": "fail"},
        )

    def _filemetas(self, fsid: int) -> dict:
        r = self.get(
            "/xpan/multimedia", {"method": "filemetas", "fsids": f"[{fsid}]", "dlink": "1"}
        )
        if r.get("errno"):
            raise RuntimeError(f"filemetas 失败 errno={r['errno']}")
        return r["list"][0]

    def download(self, remote: str, local: Path) -> None:
        parent = remote.rsplit("/", 1)[0] or "/"
        name = remote.rsplit("/", 1)[1]
        meta = None
        for it in self.ls(parent):
            if it.get("server_filename") == name:
                meta = it
                break
        if not meta:
            raise RuntimeError(f"远端找不到 {remote}")
        ts = self._filemetas(meta["fs_id"])
        # dlink 需要带 token 并跟随 302；且必须带 UA pan.baidu.com
        req = urllib.request.Request(
            f"{ts['dlink']}&access_token={self.tok['access_token']}", headers={"User-Agent": UA}
        )
        with urllib.request.urlopen(req, timeout=300) as r:
            local.write_bytes(r.read())

    def upload(self, local: Path, remote_dir: str, name: str | None = None) -> dict:
        name = name or local.name
        path = f"{remote_dir.rstrip('/')}/{name}"
        data = local.read_bytes()
        if not data:
            raise RuntimeError("百度网盘不接受空文件")
        content_md5 = hashlib.md5(data).hexdigest()
        slice_md5 = hashlib.md5(data[: 256 * 1024]).hexdigest()
        blocks = [hashlib.md5(data[i : i + SLICE]).hexdigest() for i in range(0, len(data), SLICE)]
        now = int(time.time())

        # 1) 预上传
        pre = self.call(
            "/xpan/file",
            {"method": "precreate"},
            {
                "path": path,
                "size": str(len(data)),
                "isdir": "0",
                "autoinit": "1",
                "rtype": "3",
                "block_list": json.dumps(blocks),
                "content-md5": content_md5,
                "slice-md5": slice_md5,
                "local_ctime": str(now),
                "local_mtime": str(now),
            },
        )
        if pre.get("errno"):
            raise RuntimeError(f"precreate 失败 errno={pre['errno']} ({path})")
        if pre.get("return_type") == 2:
            return {"path": path, "rapid": True, "size": len(data)}
        uploadid, pending = pre["uploadid"], pre.get("block_list", list(range(len(blocks))))

        # 2) 分片上传（4MB/片，非会员固定）
        for partseq in pending:
            if partseq < 0:
                continue
            chunk = data[partseq * SLICE : (partseq + 1) * SLICE]
            bnd = f"----hermes{os.urandom(8).hex()}"
            body = (
                (
                    f'--{bnd}\r\nContent-Disposition: form-data; name="file"; '
                    f'filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n'
                ).encode()
                + chunk
                + f"\r\n--{bnd}--\r\n".encode()
            )
            r = self.call(
                "",
                {
                    "method": "upload",
                    "type": "tmpfile",
                    "path": path,
                    "uploadid": uploadid,
                    "partseq": str(partseq),
                },
                body=body,
                ctype=f"multipart/form-data; boundary={bnd}",
                absolute=f"{UPLOAD_FALLBACK}/rest/2.0/pcs/superfile2",
            )
            if r.get("error_code") or r.get("errno"):
                raise RuntimeError(f"分片 {partseq} 上传失败: {json.dumps(r)[:200]}")

        # 3) 创建文件
        done = self.call(
            "/xpan/file",
            {"method": "create"},
            {
                "path": path,
                "size": str(len(data)),
                "isdir": "0",
                "rtype": "3",
                "uploadid": uploadid,
                "block_list": json.dumps(blocks),
                "local_ctime": str(now),
                "local_mtime": str(now),
            },
        )
        if done.get("errno"):
            raise RuntimeError(f"create 失败 errno={done['errno']} ({path})")
        return {"path": path, "rapid": False, "size": len(data), "fs_id": done.get("fs_id")}


def discover_app_dir(b: Baidu) -> str:
    """文件只能放在 /apps/<产品名>/ 下；产品名就是建应用时填的名称，这里自动发现。"""
    try:
        apps = b.ls("/apps")
    except Exception:
        apps = []
    for it in apps:
        if it.get("isdir") == 1:
            return it["path"]
    return env_load().get("BAIDU_NETDISK_DIR", "/apps/hermes-memory")


if __name__ == "__main__":
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        sys.exit(1)
    cmd = args[0]
    b = Baidu()
    if cmd == "auth-url":
        print("打开这个链接，点同意，把页面上显示的授权码发给我：\n" + b.auth_url())
    elif cmd == "exchange":
        print(json.dumps(b.exchange_code(args[1]), ensure_ascii=False)[:300])
    elif cmd == "refresh":
        b.refresh()
        print("已刷新并原子保存新 token")
    elif cmd == "whoami":
        u = b.uinfo()
        print(
            f"  baidu_name={u.get('baidu_name')}  vip_type={u.get('vip_type')}  "
            f"netdisk_name={u.get('netdisk_name')}"
        )
        print(f"  应用目录候选: {discover_app_dir(b)}")
        for it in b.ls("/apps"):
            print(f"    {it.get('path')}  (isdir={it.get('isdir')})")
    elif cmd == "ls":
        for it in b.ls(args[1] if len(args) > 1 else "/"):
            print(
                f"  {it.get('size', 0):>12,}  {it.get('server_mtime')}  "
                f"{it.get('path')}{'/' if it.get('isdir') else ''}"
            )
    elif cmd == "put":
        print(
            json.dumps(
                b.upload(Path(args[1]), args[2] if len(args) > 2 else discover_app_dir(b)),
                ensure_ascii=False,
            )
        )
    elif cmd == "get":
        b.download(args[1], Path(args[2]))
        print(f"已下载 {args[1]} → {args[2]}（{Path(args[2]).stat().st_size:,} 字节）")
    elif cmd == "rm":
        print(b.rm([args[1]]))
    else:
        print(__doc__)
