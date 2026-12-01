"""Archive a finished recording to Baidu Netdisk before the local copy dies.

Sir's rule (2026-11-13): once a recording has landed in Lark 妙记, the audio must
be archived to 百度网盘, and only then may the phone delete its local copy. So the
archive is the *last* safety net - if it fails, the local media is kept and the
phone is told nothing, because deleting the only copy of a recording nobody can
re-download is not a recoverable mistake.

Credentials live in the product's own `etc/jarvis/baidu/` (app key/secret in
`.env`, tokens in `baidu_tokens.json`). Nothing here reads the host Hermes tree:
the product is supposed to survive on its own state.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

__all__ = [
    "ArchiveError",
    "ArchiveResult",
    "ArchiveBackend",
    "BaiduNetdiskArchive",
    "build_from_env",
]

USER_AGENT = "pan.baidu.com"
SLICE = 4 * 1024 * 1024          # 4 MiB: the non-VIP fixed slice
PRE_CREATE = "https://pan.baidu.com/rest/2.0/xpan/file"
UPLOAD_HOST = "https://d.pcs.baidu.com/rest/2.0/pcs/superfile2"
TOKEN_URL = "https://openapi.baidu.com/oauth/2.0/token"
# errno values that mean "the access token is no good", worth one refresh.
TOKEN_ERRNOS = {111, -6, 20016}


class ArchiveError(RuntimeError):
    """The archive did not happen; the caller must keep the local media."""

    def __init__(self, message: str, *, uncertain: bool = False) -> None:
        super().__init__(message)
        self.uncertain = uncertain


@dataclass(frozen=True)
class ArchiveResult:
    path: str
    size: int
    rapid: bool


class ArchiveBackend(Protocol):
    def remove(self, paths: list[str]) -> dict[str, Any]:
        """Delete remote files (housekeeping: superseded copies, probes).

        The xpan file manager - NOT `method=delete`, which answers a bare
        `31023 param error` and says nothing about what was wrong.
        """
        form = urllib.parse.urlencode(
            {"async": "0", "filelist": json.dumps(paths)},
            quote_via=urllib.parse.quote).encode()
        return self._call(PRE_CREATE, {"method": "filemanager", "opera": "delete"},
                          body=form,
                          content_type="application/x-www-form-urlencoded")

    def archive(self, local: Path, *, name: str, remote_dir: str) -> ArchiveResult: ...


class BaiduNetdiskArchive:
    """Minimal xpan uploader: precreate -> slices -> create."""

    def __init__(self, *, app_key: str, secret_key: str, token_file: Path,
                 timeout: float = 120.0) -> None:
        self.app_key = app_key
        self.secret_key = secret_key
        self.token_file = Path(token_file)
        self.timeout = timeout
        self._tokens = json.loads(self.token_file.read_text(encoding="utf-8"))

    # -- auth ------------------------------------------------------------

    @property
    def access_token(self) -> str:
        token = self._tokens.get("access_token")
        if not token:
            raise ArchiveError("no_access_token")
        if float(self._tokens.get("expires_at") or 0) - 60 < time.time():
            self._refresh()
            token = self._tokens["access_token"]
        return str(token)

    def _refresh(self) -> None:
        refresh = self._tokens.get("refresh_token")
        if not refresh:
            raise ArchiveError("no_refresh_token")
        query = urllib.parse.urlencode({
            "grant_type": "refresh_token", "refresh_token": refresh,
            "client_id": self.app_key, "client_secret": self.secret_key})
        with urllib.request.urlopen(f"{TOKEN_URL}?{query}",
                                    timeout=self.timeout) as reply:
            payload = json.loads(reply.read())
        if "access_token" not in payload:
            raise ArchiveError("refresh_rejected")
        self._tokens.update({
            "access_token": payload["access_token"],
            "refresh_token": payload.get("refresh_token", refresh),
            "expires_at": time.time() + float(payload.get("expires_in", 2592000)),
        })
        # 0600 write-then-rename: a half-written token file locks us out of the
        # account until someone re-authorises by hand.
        temp = self.token_file.with_suffix(".tmp")
        temp.write_text(json.dumps(self._tokens), encoding="utf-8")
        os.chmod(temp, 0o600)
        os.replace(temp, self.token_file)

    # -- api -------------------------------------------------------------

    def _call(self, base: str, query: dict[str, str], *,
              body: bytes | None = None, content_type: str | None = None,
              retry: bool = True) -> dict[str, Any]:
        # xpan wants POST for every method, with the call name in the query and
        # the parameters in a form body - a GET with the same query answers HTML.
        encoded = urllib.parse.urlencode(
            {**query, "access_token": self.access_token},
            quote_via=urllib.parse.quote)
        request = urllib.request.Request(f"{base}?{encoded}", data=body or b"",
                                         method="POST")
        request.add_header("User-Agent", USER_AGENT)
        if content_type:
            request.add_header("Content-Type", content_type)
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as reply:
                raw = reply.read()
        except urllib.error.HTTPError as exc:  # can still carry a JSON body
            raw = exc.read()
        except (urllib.error.URLError, TimeoutError) as exc:
            raise ArchiveError(f"transport_{type(exc).__name__}", uncertain=True) from None
        try:
            payload = json.loads(raw or b"{}")
        except ValueError:
            raise ArchiveError("unparseable_reply", uncertain=True) from None
        if retry and payload.get("errno") in TOKEN_ERRNOS:
            self._refresh()
            return self._call(base, query, body=body, content_type=content_type,
                              retry=False)
        return payload

    def archive(self, local: Path, *, name: str, remote_dir: str) -> ArchiveResult:
        local = Path(local)
        data = local.read_bytes()
        if not data:
            raise ArchiveError("empty_file")
        path = f"{remote_dir.rstrip('/')}/{name}"
        content_md5 = hashlib.md5(data).hexdigest()
        slice_md5 = hashlib.md5(data[:256 * 1024]).hexdigest()
        blocks = [hashlib.md5(data[i:i + SLICE]).hexdigest()
                  for i in range(0, len(data), SLICE)]
        now = int(time.time())
        pre = self._call(PRE_CREATE, {"method": "precreate"}, body=urllib.parse.urlencode({
            "path": path, "size": str(len(data)), "isdir": "0", "autoinit": "1",
            "rtype": "3", "block_list": json.dumps(blocks), "content-md5": content_md5,
            "slice-md5": slice_md5, "local_ctime": str(now), "local_mtime": str(now),
        }, quote_via=urllib.parse.quote).encode(), content_type="application/x-www-form-urlencoded")
        if pre.get("errno"):
            raise ArchiveError(f"precreate_errno_{pre['errno']}")
        if pre.get("return_type") == 2:
            # Already there, byte-identical: nothing to send.
            return ArchiveResult(path=path, size=len(data), rapid=True)
        upload_id = pre.get("uploadid")
        if not upload_id:
            raise ArchiveError("no_uploadid")
        pending = pre.get("block_list", list(range(len(blocks))))
        for partseq in pending:
            if partseq < 0:
                continue
            chunk = data[partseq * SLICE:(partseq + 1) * SLICE]
            boundary = f"----jarvis{os.urandom(8).hex()}"
            body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\";"
                    f" filename=\"{name}\"\r\nContent-Type: application/octet-stream"
                    f"\r\n\r\n").encode() + chunk + f"\r\n--{boundary}--\r\n".encode()
            part = self._call(UPLOAD_HOST, {
                "method": "upload", "type": "tmpfile", "path": path,
                "uploadid": str(upload_id), "partseq": str(partseq),
            }, body=body, content_type=f"multipart/form-data; boundary={boundary}")
            if part.get("error_code") or part.get("errno"):
                raise ArchiveError(f"slice_{partseq}_failed")
        done = self._call(PRE_CREATE, {"method": "create"}, body=urllib.parse.urlencode({
            "path": path, "size": str(len(data)), "isdir": "0", "rtype": "3",
            "uploadid": str(upload_id), "block_list": json.dumps(blocks),
            "local_ctime": str(now), "local_mtime": str(now),
        }, quote_via=urllib.parse.quote).encode(), content_type="application/x-www-form-urlencoded")
        if done.get("errno"):
            raise ArchiveError(f"create_errno_{done['errno']}")
        return ArchiveResult(path=path, size=len(data), rapid=False)


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    except OSError:
        return {}
    return values


def build_from_env(*, base: Path) -> tuple[ArchiveBackend | None, str]:
    """Return (backend, remote_dir). (None, reason) when archiving is not set up."""
    root = Path(base) / "etc" / "jarvis" / "baidu"
    env_file = root / ".env"
    token_file = root / "baidu_tokens.json"
    values = _read_env_file(env_file)
    app_key = values.get("BAIDU_APP_KEY") or ""
    secret = values.get("BAIDU_SECRET_KEY") or ""
    remote_dir = values.get("BAIDU_NETDISK_DIR") or "/apps/jarvis-recordings"
    if not app_key or not secret:
        return None, "no_app_credentials"
    if not token_file.is_file():
        return None, "no_tokens"
    return BaiduNetdiskArchive(app_key=app_key, secret_key=secret,
                               token_file=token_file), remote_dir

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "archive_baidu",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
