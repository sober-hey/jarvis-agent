"""Push a payment card to Sir's phone when an approval is waiting.

Bark is the telephone, not the approval desk: it says "come and look", the
client app is where the decision is actually made and signed. That split is
deliberate - a notification can be spoofed by anyone who learns the device key,
so nothing that matters may live in it.

Two lessons from getting this wrong earlier are baked in here:

  * Bark answers 200 whenever it *accepted* the request. A dead device token
    looks exactly like a delivered message, so `send()` returning is never used
    as evidence that a human saw anything.
  * The title and body travel in the URL *path*, so a "/" in a card (a card is
    full of them) turns into extra path segments and the server answers 404.

Transport is injected, so tests never touch the network and production can swap
the sender without touching the formatting.
"""

from __future__ import annotations

import json
import os
import re
import stat
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

# 设备密钥只在 JARVIS 自己的密钥目录里（Sir 2026-11-13 令：架构不得使用电脑上的 Hermes，
# 因此不再读宿主 Hermes 的 .env）。BARK_KEY 环境变量仍优先，便于临时排障。
BARK_KEY_ENV = "BARK_KEY"
BARK_KEY_FILE = "bark.key"
# 产品根目录由本文件位置确定推出：生产 <BASE>/work/mac-local/packaging/，worktree <BASE>/worktrees/<名>/packaging/，
# 不做“往上遍历找第一个 etc/jarvis”——那样产品目录缺失时会回退到产品之外的祖先，等于又读别人的密钥。
PRODUCT_BASE = Path(__file__).resolve().parents[3]
KEY_DIR = PRODUCT_BASE / "etc" / "jarvis"


def _anchor_at_import() -> tuple[tuple[int, int], ...] | None:
    """导入时锚定「产品根 / etc / jarvis」三级的 (dev, ino)。读密钥时逐级用真正打开的 fd 核对。"""
    pairs = []
    for path in (PRODUCT_BASE, PRODUCT_BASE / "etc", KEY_DIR):
        try:
            info = path.stat()
        except OSError:
            return None
        pairs.append((info.st_dev, info.st_ino))
    return tuple(pairs)
DEFAULT_BARK_URL = "https://api.day.app"
GROUP = "jarvis-spend"


class NotifyError(Exception):
    """The push could not be handed to the server."""



_CENTS_TEXT = re.compile(r"-?\d+")


def _cents(value: Any) -> int:
    """把金额安全地转成分。

    不能直接 ``int(...)``：``int(-0.5) == 0``，负的小数金额会被静默截成 0（卡片显示 ¥0.00）；
    ``True`` 也会变成 1。所以先按类型判定，再判负。
    """
    if isinstance(value, bool):
        raise NotifyError("金额非法")
    if isinstance(value, int):
        cents = value
    elif isinstance(value, float):
        # 浮点一律拒：1.0 看着像整数也是浮点（-0.0 同理），金额只接受整数分或纯数字字符串。
        raise NotifyError("金额非法")
    elif isinstance(value, str):
        text = value.strip()
        if not _CENTS_TEXT.fullmatch(text):
            raise NotifyError("金额非法")
        cents = int(text)
    else:
        raise NotifyError("金额非法")
    if cents < 0:
        raise NotifyError("金额不能为负")
    return cents

@dataclass(frozen=True)
class Card:
    """What an approval card says, in Sir's layout.

    Fixed lines, in his order: 总金额 / 单项金额 / 购买物品 / 用途. Everything is
    data so the wording is never baked in: the same card describes a Pinduoduo
    order, a Didi ride or a transfer.

    `sir_message` is JARVIS's own note about *this* approval. Sir asked for the
    field, and separately said it should not be shown to him - so whether it is
    rendered is the caller's decision, not a hardcoded rule.
    """

    amount_cents: int
    payee_display: str
    payee_platform: str
    purpose: str
    note_code: str
    month_remaining_cents: int | None = None
    # Structured extras; all optional so an old caller keeps working.
    items: tuple[str, ...] = ()
    unit_cents: int | None = None
    quantity: int | None = None
    sir_message: str = ""
    show_sir_message: bool = True

    def title(self) -> str:
        return "sir，有一笔订单需要您审批"

    def _yuan(self, cents: int) -> str:
        # divmod(-1, 100) == (-1, 99)，直接格式化会显示 ¥-1.99；负数/小数金额一律在 _cents 里拒掉。
        return "¥%d.%02d" % divmod(_cents(cents), 100)

    def body(self) -> str:
        # The title already carries the prompt, so the body starts at 总金额 -
        # otherwise the same sentence appears twice in the notification.
        lines = ["总金额：" + self._yuan(self.amount_cents)]
        if self.unit_cents is not None:
            unit = self._yuan(self.unit_cents)
            if self.quantity:
                unit = "%s × %d" % (unit, self.quantity)
            lines.append("单项金额：" + unit)
        if self.items:
            lines.append("购买物品：" + "、".join(self.items))
        else:
            lines.append("购买物品：" + self.payee_display)
        lines.append("用途：" + self.purpose)
        if self.show_sir_message and self.sir_message:
            lines.append("对我说的话：" + self.sir_message)
        return "\n".join(lines)


def card_from_instruction(instruction: dict[str, Any],
                          month_remaining_cents: int | None = None,
                          sir_message: str = "",
                          show_sir_message: bool = True) -> Card:
    """Build a Card from the ledger's `instruction` block."""
    try:
        amount = _cents(instruction["amount_cents"])
        display = str(instruction["payee_display"])
        platform = str(instruction["payee_platform"])
        purpose = str(instruction["purpose"])
        note_code = str(instruction["note_code"])
    except (KeyError, TypeError, ValueError):
        raise NotifyError("instruction block is missing fields") from None
    return Card(amount_cents=amount, payee_display=display,
                payee_platform=platform, purpose=purpose,
                note_code=note_code,
                month_remaining_cents=month_remaining_cents,
                items=tuple(instruction.get("items") or ()),
                unit_cents=instruction.get("unit_cents"),
                quantity=instruction.get("quantity"),
                sir_message=sir_message or str(instruction.get("sir_message") or ""),
                show_sir_message=show_sir_message)


_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


#: 导入时锚定产品根与密钥目录的 (dev, ino)：父目录被换成符号链接会改变 inode，读密钥前核对一次。
_ANCHOR: tuple[tuple[int, int], ...] | None = _anchor_at_import()


def _open_in_product() -> int:
    """从 ``PRODUCT_BASE`` 起**逐级 openat**，每级 O_DIRECTORY|O_NOFOLLOW。

    不能 lstat 完整路径再 read：检查与使用之间把中间目录换成符号链接，就会读到产品外的文件。
    逐级用 dir_fd 走，路径解析的每一步都绑在已经核实过的父目录 fd 上。
    """
    anchors = _ANCHOR
    try:
        # 起点也必须 O_NOFOLLOW：PRODUCT_BASE 在导入后被换成符号链接的话，后面逐级 openat
        # 只会在错误的根上安全地走下去，密钥还是来自产品外。
        fd = os.open(str(PRODUCT_BASE), os.O_RDONLY | _DIRECTORY | _NOFOLLOW)
    except OSError:
        raise NotifyError("BARK_KEY not configured") from None
    try:
        # 逐级核对**实际打开的 fd**（不是路径 stat）：锚点核对与使用之间不再有窗口。
        if anchors is not None:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) != anchors[0]:
                raise NotifyError("BARK_KEY not configured")
        for index, part in enumerate(("etc", "jarvis"), start=1):
            nxt = os.open(part, os.O_RDONLY | _DIRECTORY | _NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = nxt
            if anchors is not None:
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino) != anchors[index]:
                    raise NotifyError("BARK_KEY not configured")
    except OSError:
        os.close(fd)
        raise NotifyError("BARK_KEY not configured") from None
    except NotifyError:
        os.close(fd)
        raise
    return fd


def _bark_key(key_file: Path | None = None) -> str:
    """读设备密钥：环境变量优先，其次产品自己的 ``etc/jarvis/bark.key``。

    只认这两处：宿主 Hermes 的 .env 不再参与（否则等于「JARVIS 用了电脑上的 hermes」）。
    密钥内容不外泄：出错只报「未配置」，不回显路径内容。
    """
    key = os.environ.get(BARK_KEY_ENV, "").strip()
    if key:
        return key
    # 打开方式：产品目录内逐级 openat（无竞态）；测试可传显式路径，仍用 O_NOFOLLOW。
    # O_NONBLOCK 是为了 FIFO：没有写端的命名管道会让阻塞式 open 永久挂住，fstat 的拒绝根本走不到。
    try:
        if key_file is None:
            dir_fd = _open_in_product()  # 逐级 fd 与导入期锚点比对
            try:
                fd = os.open(BARK_KEY_FILE, os.O_RDONLY | _NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
            finally:
                os.close(dir_fd)
        else:
            fd = os.open(str(key_file), os.O_RDONLY | _NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        raise NotifyError("BARK_KEY not configured") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise NotifyError("BARK_KEY not configured")  # FIFO/设备/符号链接一律拒
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1  # 交给 with 关闭
            for line in handle:
                if line.strip():
                    return line.strip()
    except OSError:
        raise NotifyError("BARK_KEY not configured") from None
    finally:
        if fd >= 0:
            os.close(fd)
    raise NotifyError("BARK_KEY not configured")


def _post(url: str, timeout: float = 20.0) -> dict[str, Any]:
    # 有意绕过代理直连：这条链不依赖本机代理的可用性（少一层依赖）。此处不断言任何联网结果——
    # 联网实测与逐 URL 回执放在验收侧 run/acceptance/pyramid-20261111/own-cron/。
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(url, timeout=timeout) as response:
        raw = response.read().decode("utf-8", "replace")
    try:
        return json.loads(raw)
    except ValueError:
        raise NotifyError("unexpected response from push server") from None


def send_text(title: str, body: str, group: str = GROUP,
              key: str | None = None,
              transport: Callable[[str], dict[str, Any]] | None = None) -> dict[str, Any]:
    """Push a plain message (no card). Used for session/health alerts."""
    notifier = BarkNotifier(key=key, transport=transport, group=group)
    return notifier.send(_RawCard(title, body))


@dataclass(frozen=True)
class _RawCard:
    _title: str
    _body: str

    def title(self) -> str:
        return self._title

    def body(self) -> str:
        return self._body


class BarkNotifier:
    """Formats a Card and hands it to Bark.

    `accepted` in the return value means "the server took it", nothing more.
    """

    def __init__(self, key: str | None = None, base: str = DEFAULT_BARK_URL,
                 transport: Callable[[str], dict[str, Any]] | None = None,
                 group: str = GROUP):
        self._key = key
        self._base = base.rstrip("/")
        self._transport = transport or _post
        self._group = group

    def send(self, card: Card) -> dict[str, Any]:
        key = self._key or _bark_key()
        # safe="" so the "/" and "?" inside a card stay inside one path segment;
        # without it the server 404s on the first slash it meets.
        title = urllib.parse.quote(card.title(), safe="")
        body = urllib.parse.quote(card.body(), safe="")
        query = urllib.parse.urlencode({"group": self._group,
                                        "level": "timeSensitive",
                                        "sound": "alarm"})
        url = f"{self._base}/{key}/{title}/{body}?{query}"
        response = self._transport(url)
        if str(response.get("code")) != "200":
            raise NotifyError("push server refused: " + str(response.get("message")))
        return {"accepted": True, "server_message": response.get("message")}

    def __call__(self, spend_id: str, instruction: dict[str, Any]) -> None:
        """Ledger hook shape: called with (spend_id, instruction)."""
        self.send(card_from_instruction(instruction))

def self_evaluate() -> dict[str, object]:
    """静态自评（A-R3-§4-3 补登记要求）：不读库、不联网、不读环境变量。"""
    return {
        "module": "spend_notify",
        "domain": "external_module",
        "current_version": "1.0",
        "known_limitations": [
            "自评为静态元数据：只说明模块存在与边界，不证明运行期行为正确",
            "该模块在本轮返工前未登记进 integration_registry，接线与验收证据以其测试文件为准",
        ],
    }
