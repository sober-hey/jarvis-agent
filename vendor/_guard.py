"""导入闸门：搬入的上游代码不许在**宿主**上被 import。

宿主（开发机、生产机、``jarvis-dev-run`` 的轮次）里 ``import vendor``、``pytest vendor/``
必须直接失败。只有 :func:`upstream_watch.run_vendor_tests` 建出来的那份沙箱拷贝才放行。

放行条件（全部满足，缺一条就拒）：

1. 树根（``vendor/`` 的父目录）里有 ``.jarvis-vendor-sandbox``，内容是一串 hex token——
   这个文件只由 ``upstream_watch._vendor_write_marker()`` 写在它自己 ``mkdtemp`` 出来的
   job 目录根部，模型没法用一句「标记变量」解锁；
2. 树根没有 ``.git``：沙箱拷贝跳过 VCS 元数据，仓库工作树一定没有标记；
3. 当前 euid 不是 0：沙箱以专用无特权账号（``jarvisvendor``）跑；
4. 本进程所在 PID 命名空间的 1 号进程是 ``bwrap``（后端 ``--unshare-pid``）；宿主上是 init。

这是**技术拦截**，不是提示：宿主 pytest 收集、宿主 import、``python -m vendor...`` 都会在这里停下。

本文件必须能被**沙箱里那个项目的 python** 导入：服务器上的 ``/usr/bin/python3`` 还是 3.6，
所以这里不用 ``from __future__ import annotations``、不用 ``X | Y`` 注解、不用 dataclass——
闸门自己不能因为语法太新而 import 失败。

能力边界（写清楚，不许吹）：它拦的是「直接跑」。一个以 root 在宿主上跑的人可以把 ``vendor/``
的源码读走、另存一份改名再跑——那是「抄代码」，只有上线前的复审能挡。
"""

import os
import re

MARKER_NAME = ".jarvis-vendor-sandbox"
TOKEN_RE = re.compile(r"\A[0-9a-f]{32,}\Z")
PID1_NAME = "bwrap"


class VendorSandboxViolation(RuntimeError):
    """宿主进程试图 import 搬入的上游代码。"""


def tree_root(origin):
    """``vendor/<项目>/...`` 的树根：``vendor/`` 的父目录（仓库根或沙箱 job 目录）。"""
    return os.path.dirname(os.path.dirname(os.path.abspath(str(origin))))


def _pid1_name():
    try:
        with open("/proc/1/comm", "r") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _read_token(marker):
    try:
        with open(marker, "r") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def sandbox_problem(origin):
    """返回「为什么这不是沙箱」（空串 = 在沙箱里，放行）。"""
    root = tree_root(origin)
    marker = os.path.join(root, MARKER_NAME)
    token = _read_token(marker)
    if not token:
        return "%s is missing: only run_vendor_tests() creates that marker" % marker
    if not TOKEN_RE.match(token):
        return "%s does not hold a run_vendor_tests token" % marker
    if os.path.exists(os.path.join(root, ".git")):
        return "%s is a git worktree; the sandbox copy never carries VCS metadata" % root
    euid = os.geteuid()
    if euid == 0:
        return "running as root (euid %d); the sandbox is always an unprivileged account" % euid
    pid1 = _pid1_name()
    if pid1 != PID1_NAME:
        return "PID 1 of this namespace is %r, not %r" % (pid1 or "unknown", PID1_NAME)
    return ""


def assert_sandboxed(origin):
    """不满足沙箱条件就抛 :class:`VendorSandboxViolation`（fail closed）。"""
    problem = sandbox_problem(origin)
    if problem:
        raise VendorSandboxViolation(
            "refusing to import vendored upstream code on the host: "
            + problem
            + ". Vendored code only runs through upstream_watch.run_vendor_tests() "
            "(bubblewrap sandbox, dedicated account, empty controlled job root); "
            "the host must never import or collect it."
        )
