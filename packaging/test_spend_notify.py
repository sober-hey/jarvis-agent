"""Tests for spend_notify: card text, URL escaping, and the ledger hook.

The transport is injected everywhere, so nothing here reaches the network.
"""

import unittest
import urllib.parse

import spend_notify as notify


INSTRUCTION = {
    "mode": "manual_pay",
    "text": "手动支付：向 小*店（alipay）支付 ¥28.50……",
    "amount_cents": 2850,
    "currency": "CNY",
    "payee_display": "小*店",
    "payee_platform": "alipay",
    "purpose": "买水",
    "note_code": "a1b2c3d4",
}


class Stub:
    def __init__(self, response=None):
        self.response = response or {"code": 200, "message": "success"}
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        return self.response


class CardCase(unittest.TestCase):
    def test_title_is_the_approval_prompt(self):
        card = notify.card_from_instruction(INSTRUCTION)
        self.assertEqual(card.title(), "sir，有一笔订单需要您审批")

    def test_body_follows_the_requested_layout(self):
        card = notify.Card(amount_cents=12800, payee_display="拼多多·霸王电池店",
                           payee_platform="pinduoduo", purpose="囤电池",
                           note_code="abc12345", unit_cents=101, quantity=100,
                           items=("霸王5号电池", "霸王7号电池"))
        body = card.body()
        lines = body.split("\n")
        self.assertEqual(lines[0], "总金额：¥128.00")
        self.assertEqual(lines[1], "单项金额：¥1.01 × 100")
        self.assertEqual(lines[2], "购买物品：霸王5号电池、霸王7号电池")
        self.assertEqual(lines[3], "用途：囤电池")
        self.assertEqual(len(lines), 4)

    def test_sir_message_is_shown_by_default(self):
        card = notify.Card(amount_cents=100, payee_display="X", payee_platform="p",
                           purpose="p", note_code="n",
                           sir_message="这次真有必要")
        self.assertIn("对我说的话：这次真有必要", card.body())
        self.assertTrue(card.body().rstrip().endswith("对我说的话：这次真有必要"))

    def test_sir_message_can_be_suppressed(self):
        quiet = notify.Card(amount_cents=100, payee_display="X", payee_platform="p",
                            purpose="p", note_code="n",
                            sir_message="这次真有必要", show_sir_message=False)
        self.assertNotIn("对我说的话", quiet.body())

    def test_instruction_sir_message_reaches_the_card(self):
        instruction = dict(INSTRUCTION)
        instruction["sir_message"] = "电池快用完了"
        card = notify.card_from_instruction(instruction)
        self.assertIn("对我说的话：电池快用完了", card.body())

    def test_body_carries_the_four_fixed_lines(self):
        card = notify.card_from_instruction(INSTRUCTION, month_remaining_cents=47150)
        body = card.body()
        self.assertIn("总金额：¥28.50", body)
        self.assertIn("购买物品：小*店", body)
        self.assertIn("用途：买水", body)
        # 备注码 stays in the ledger; Sir's card layout does not include it.
        self.assertNotIn("a1b2c3d4", body)

    def test_body_never_carries_a_raw_account(self):
        instruction = dict(INSTRUCTION)
        instruction["payee_account_hint"] = "13800001234"
        card = notify.card_from_instruction(instruction)
        self.assertNotIn("13800001234", card.body())

    def test_missing_instruction_field_is_refused(self):
        with self.assertRaises(notify.NotifyError):
            notify.card_from_instruction({"amount_cents": 100})


class SendCase(unittest.TestCase):
    def test_url_escapes_slashes_so_the_server_does_not_404(self):
        stub = Stub()
        notifier = notify.BarkNotifier(key="k" * 22, transport=stub)
        notifier.send(notify.card_from_instruction(INSTRUCTION))
        url = stub.urls[0]
        # Everything after the key must be exactly two path segments.
        path = urllib.parse.urlsplit(url).path
        self.assertEqual(len([p for p in path.split("/") if p]), 3)  # key/title/body
        self.assertNotIn("·", url.split("?")[0])  # already percent-encoded

    def test_sends_group_and_time_sensitive_level(self):
        stub = Stub()
        notify.BarkNotifier(key="k" * 22, transport=stub).send(
            notify.card_from_instruction(INSTRUCTION))
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(stub.urls[0]).query)
        self.assertEqual(query["group"], [notify.GROUP])
        self.assertEqual(query["level"], ["timeSensitive"])

    def test_round_trip_of_chinese_text(self):
        stub = Stub()
        notify.BarkNotifier(key="k" * 22, transport=stub).send(
            notify.card_from_instruction(INSTRUCTION))
        body = urllib.parse.urlsplit(stub.urls[0]).path.split("/")[-1]
        self.assertIn("小*店", urllib.parse.unquote(body))

    def test_server_refusal_is_an_error_not_a_silent_success(self):
        stub = Stub({"code": 400, "message": "failed to get device token"})
        with self.assertRaises(notify.NotifyError):
            notify.BarkNotifier(key="k" * 22, transport=stub).send(
                notify.card_from_instruction(INSTRUCTION))

    def test_accepted_means_only_accepted(self):
        stub = Stub()
        result = notify.BarkNotifier(key="k" * 22, transport=stub).send(
            notify.card_from_instruction(INSTRUCTION))
        # The key names the honest semantic: the server took it, a human may
        # still never see it.
        self.assertEqual(set(result), {"accepted", "server_message"})
        self.assertTrue(result["accepted"])


class HookCase(unittest.TestCase):
    def test_hook_shape_matches_the_ledger_call(self):
        stub = Stub()
        notifier = notify.BarkNotifier(key="k" * 22, transport=stub)
        notifier("spend-1", INSTRUCTION)  # exactly what SpendLedger calls
        self.assertEqual(len(stub.urls), 1)

    def test_hook_with_empty_instruction_raises_notify_error(self):
        notifier = notify.BarkNotifier(key="k" * 22, transport=Stub())
        with self.assertRaises(notify.NotifyError):
            notifier("spend-1", {})


class KeyResolutionTests(unittest.TestCase):
    """设备密钥只从 JARVIS 自己的地方来：环境变量 > etc/jarvis/bark.key；宿主 Hermes 不再参与。"""

    def setUp(self):
        self._saved = notify.os.environ.pop("BARK_KEY", None)

    def tearDown(self):
        notify.os.environ.pop("BARK_KEY", None)
        if self._saved is not None:
            notify.os.environ["BARK_KEY"] = self._saved

    def test_environment_wins(self):
        notify.os.environ["BARK_KEY"] = "from-env"
        try:
            self.assertEqual(notify._bark_key(), "from-env")
        finally:
            notify.os.environ.pop("BARK_KEY", None)

    def test_reads_product_key_file(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "bark.key"
            key_file.write_text("  file-key  \n", encoding="utf-8")
            self.assertEqual(notify._bark_key(key_file), "file-key")

    def test_missing_key_raises_without_leaking(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(notify.NotifyError) as caught:
                notify._bark_key(Path(tmp) / "absent.key")
        self.assertNotIn("absent.key", str(caught.exception))

    def test_host_hermes_env_is_not_a_source(self):
        """回归钉子：宿主 .env 这条路必须彻底消失。"""
        import inspect

        source = inspect.getsource(notify)
        self.assertNotIn("/Volumes/扩展硬盘/hermes", source)


class AmountAndKeyBoundaryTests(unittest.TestCase):
    """红队实证的两类边界：负数金额格式化错、密钥文件可以是符号链接。"""

    def test_negative_amount_is_rejected_when_building_card(self):
        bad = dict(INSTRUCTION, amount_cents=-1)
        with self.assertRaises(notify.NotifyError):
            notify.card_from_instruction(bad)

    def test_negative_amount_formatting_raises(self):
        card = notify.card_from_instruction(INSTRUCTION)
        with self.assertRaises(notify.NotifyError):
            card._yuan(-1)

    def test_key_file_symlink_is_refused(self):
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "elsewhere.key"
            real.write_text("device-key\n", encoding="utf-8")
            link = Path(tmp) / "bark.key"
            link.symlink_to(real)
            saved = notify.os.environ.pop("BARK_KEY", None)  # 环境变量优先，测试里先摘掉
            try:
                with self.assertRaises(notify.NotifyError):
                    notify._bark_key(link)
            finally:
                if saved is not None:
                    notify.os.environ["BARK_KEY"] = saved

    def test_key_dir_is_the_product_key_dir(self):
        self.assertEqual(notify.KEY_DIR, notify.PRODUCT_BASE / "etc" / "jarvis")


class AmountTypeTests(unittest.TestCase):
    """负数/小数/布尔金额都不能被静默转成 0 或 1（int(-0.5)==0、int(True)==1）。"""

    def test_negative_float_is_rejected(self):
        with self.assertRaises(notify.NotifyError):
            notify.card_from_instruction(dict(INSTRUCTION, amount_cents=-0.5))

    def test_fractional_amount_is_rejected(self):
        with self.assertRaises(notify.NotifyError):
            notify.card_from_instruction(dict(INSTRUCTION, amount_cents=28.5))

    def test_bool_amount_is_rejected(self):
        with self.assertRaises(notify.NotifyError):
            notify.card_from_instruction(dict(INSTRUCTION, amount_cents=True))

    def test_digit_string_still_works(self):
        card = notify.card_from_instruction(dict(INSTRUCTION, amount_cents="2850"))
        self.assertEqual(card.amount_cents, 2850)


class KeyDirChainTests(unittest.TestCase):
    def test_symlinked_etc_ancestor_is_rejected(self):
        import tempfile
        from pathlib import Path
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "product"
            base.mkdir()
            outside = Path(tmp) / "outside-etc"
            (outside / "jarvis").mkdir(parents=True)
            (outside / "jarvis" / "bark.key").write_text("foreign-key\n", encoding="utf-8")
            (base / "etc").symlink_to(outside)
            with mock.patch.object(notify, "PRODUCT_BASE", base), \
                    mock.patch.object(notify, "KEY_DIR", base / "etc" / "jarvis"):
                saved = notify.os.environ.pop("BARK_KEY", None)
                try:
                    with self.assertRaises(notify.NotifyError):
                        notify._bark_key()
                finally:
                    if saved is not None:
                        notify.os.environ["BARK_KEY"] = saved


    def test_float_even_integral_is_rejected(self):
        """1.0 / -0.0 也是浮点：金额只接受整数分或纯数字字符串。"""
        for bad in (1.0, -0.0, 2850.0):
            with self.assertRaises(notify.NotifyError):
                notify.card_from_instruction(dict(INSTRUCTION, amount_cents=bad))


class KeyFileKindTests(unittest.TestCase):
    def test_fifo_is_rejected_without_hanging(self):
        """没有写端的命名管道会让阻塞式 open 永久挂住；O_NONBLOCK + fstat 必须当场拒掉。"""
        import os
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            fifo = Path(tmp) / "bark.key"
            os.mkfifo(fifo)
            saved = notify.os.environ.pop("BARK_KEY", None)
            try:
                with self.assertRaises(notify.NotifyError):
                    notify._bark_key(fifo)
            finally:
                if saved is not None:
                    notify.os.environ["BARK_KEY"] = saved


if __name__ == "__main__":
    unittest.main()
