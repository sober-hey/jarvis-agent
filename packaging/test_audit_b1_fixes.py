"""B1 审计修复的钉子：禁运变量、值比对、驼峰秘密键、长十六进制兜底。"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

import redact_util
import subprocess_env

_spec = importlib.util.spec_from_file_location(
    "subprocess_env_under_test", Path(subprocess_env.__file__)
)
assert _spec and _spec.loader
env_under_test = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(env_under_test)


class CodeLoadingEnvNameTests(unittest.TestCase):
    def test_code_loading_names_are_recognised(self) -> None:
        for name in (
            "LD_PRELOAD",
            "ld_library_path",
            "DYLD_INSERT_LIBRARIES",
            "PYTHONPATH",
            "PYTHONSTARTUP",
            "BASH_ENV",
            "NODE_OPTIONS",
            "GCONV_PATH",
        ):
            self.assertTrue(env_under_test.is_code_loading_env_name(name), name)

    def test_other_runtimes_module_lookup_entries_are_denied(self) -> None:
        for name in ("NODE_PATH", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "_JAVA_OPTIONS",
                     "MAVEN_OPTS", "LUA_PATH", "PERL5LIB", "PHPRC"):
            self.assertTrue(env_under_test.is_code_loading_env_name(name), name)

    def test_proxy_url_password_and_extra_order(self) -> None:
        """r5: 代理 URL 的口令分量仍算秘密；extra 的登记不受遍历顺序影响。"""

        base = {
            "PATH": "/usr/bin",
            "HTTPS_PROXY": "http://user:s3cretpass@proxy.local:3128",
            "JARVIS_TOOL_ENV_PASSTHROUGH": "HTTPS_PROXY",
        }
        out = env_under_test.scrubbed_env({"LANG": "s3cretpass", "MY_TOKEN": "s3cretpass"}, source=base)
        self.assertNotIn("LANG", out, "代理 URL 里的口令被复制到允许变量也要拒")

    def test_proxy_values_are_exempt_by_name_not_by_shape(self) -> None:
        """r4 finding 1: a credential value that looks like a URL is still a credential."""

        base = {
            "PATH": "/usr/bin",
            "API_KEY": "https://example.invalid/credential",
            "LANG": "https://example.invalid/credential",
            "HTTPS_PROXY": "http://proxy.local:3128",
            "JARVIS_TOOL_ENV_PASSTHROUGH": "LANG,HTTPS_PROXY",
        }
        out = env_under_test.scrubbed_env(source=base)
        self.assertNotIn("LANG", out, "凭据值即便长得像 URL 也必须拒")
        self.assertEqual(out.get("HTTPS_PROXY"), "http://proxy.local:3128")

    def test_url_exemption_refuses_userinfo_and_query(self) -> None:
        for value in (
            "https://user:pw@host.example/v1",
            "https://host.example/v1?token=abc",
            "https://host.example/v1#frag",
        ):
            self.assertFalse(env_under_test._is_plain_url(value), value)
        self.assertTrue(env_under_test._is_plain_url("http://proxy.local:3128"))

    def test_ordinary_names_are_not_flagged(self) -> None:
        for name in ("LANG", "PATH", "HOME", "TMPDIR", "HTTPS_PROXY", ""):
            self.assertFalse(env_under_test.is_code_loading_env_name(name), name)
        self.assertFalse(env_under_test.is_code_loading_env_name(None))

    def test_scrubbed_env_drops_code_loading_extras(self) -> None:
        base = {"PATH": "/usr/bin", "LANG": "en_US.UTF-8"}
        extra = {"LD_PRELOAD": "/tmp/evil.dylib", "HOME": "/sandbox", "PYTHONPATH": "/tmp/x"}
        out = env_under_test.scrubbed_env(extra, source=base, trust_extra=True)
        self.assertNotIn("LD_PRELOAD", out)
        self.assertNotIn("PYTHONPATH", out)
        self.assertEqual(out["HOME"], "/sandbox", "普通额外键照旧放行")

    def test_scrubbed_env_drops_a_known_secret_value_in_an_allowed_name(self) -> None:
        base = {"PATH": "/usr/bin", "API_TOKEN": "sk-live-0123456789abcdef"}
        out = env_under_test.scrubbed_env({"LANG": "sk-live-0123456789abcdef"}, source=base)
        self.assertNotIn("LANG", out, "把凭据复制到允许变量也必须拒")


class PassthroughGuardTests(unittest.TestCase):
    def test_passthrough_cannot_smuggle_code_loading_or_secret_values(self) -> None:
        base = {
            "PATH": "/usr/bin",
            "JARVIS_TOOL_ENV_PASSTHROUGH": "LD_PRELOAD,LANG,HTTPS_PROXY",
            "LD_PRELOAD": "/tmp/evil.dylib",
            "LANG": "sk-live-0123456789abcdef",
            "HTTPS_PROXY": "http://proxy.local:3128",
            "API_TOKEN": "sk-live-0123456789abcdef",
        }
        out = env_under_test.scrubbed_env(source=base)
        self.assertNotIn("LD_PRELOAD", out)
        self.assertNotIn("LANG", out)
        self.assertEqual(out.get("HTTPS_PROXY"), "http://proxy.local:3128")


class SecretKeyNameTests(unittest.TestCase):
    def test_camel_and_suffix_forms_are_secret(self) -> None:
        for name in ("accessToken", "clientSecret", "client_secret_backup", "API_KEY_V2", "apiKey", "refresh_token"):
            self.assertTrue(redact_util._is_secret_key(name), name)

    def test_value_like_names_are_not_field_names(self) -> None:
        for name in ("n", "value", "raw", "anotherSecretValue98765", "readings"):
            self.assertFalse(redact_util._is_secret_key(name), name)


class ShortAndChainedSecretTests(unittest.TestCase):
    def test_short_registered_secret_is_skipped_by_design(self) -> None:
        """审计 finding 23 的处置：短值不做字面替换（接受风险，见 ledger）。

        3~7 字符的已登记值在正文里出现得太随机，字面替换会把正常输出打烂；短口令靠
        形态规则与"键名即秘密→整段打掉"兜底。
        """

        from unittest.mock import patch

        with patch.object(redact_util, "known_values", return_value=["abc123"]):
            self.assertEqual(redact_util.scrub("nothing here"), "nothing here")

    def test_known_values_failure_does_not_chain_the_cause(self) -> None:
        """审计 finding 8：异常链会带着底层消息进日志。"""

        from unittest.mock import patch

        import subprocess_env

        def boom(*args, **kwargs):
            raise RuntimeError("secret=/etc/jarvis/api.key")

        with patch.object(subprocess_env, "known_credential_values", boom):
            with self.assertRaises(redact_util.RedactionUnavailable) as caught:
                redact_util.known_values()
        self.assertIsNone(caught.exception.__cause__)
        self.assertNotIn("api.key", str(caught.exception))


class TupleRecursionTests(unittest.TestCase):
    def test_tuple_and_bytes_are_scrubbed(self) -> None:
        """审计 finding 12（tuple 漏递归）—— 现有实现已覆盖，这里钉住。"""

        payload = {"items": ("sk-" + "A1b2" * 8,), "raw": b"sk-" + b"A1b2" * 8}
        out = redact_util.scrub_value(payload)
        self.assertNotIn("sk-", repr(out))


class LongHexFallbackTests(unittest.TestCase):
    def test_long_hex_is_masked_without_engine(self) -> None:
        sample = "0123456789abcdef" * 2
        out = redact_util.scrub(f"x {sample} y")
        self.assertNotIn(sample, out)


class EmbeddedSecretTests(unittest.TestCase):
    def test_allowlisted_value_embedding_a_secret_is_refused(self) -> None:
        """复审 finding 26：前缀/后缀包裹的凭据仍然是凭据。"""

        secret = "sk-" + "Q7w6" * 6
        base = {"PATH": "/usr/bin", "API_KEY": secret, "LANG": "xx" + secret + "yy",
                "JARVIS_TOOL_ENV_PASSTHROUGH": "LANG"}
        out = env_under_test.scrubbed_env(source=base)
        self.assertNotIn("LANG", out)

    def test_passthrough_url_carrying_password_is_refused(self) -> None:
        """复审 finding 28：代理 URL 里挂着口令也不能放行。"""

        base = {"PATH": "/usr/bin",
                "HTTPS_PROXY": "http://user:p4ssw0rdword@proxy.local:3128",
                "JARVIS_TOOL_ENV_PASSTHROUGH": "HTTPS_PROXY"}
        out = env_under_test.scrubbed_env(source=base)
        self.assertNotIn("HTTPS_PROXY", out, "URL 的 userinfo 口令本身就是秘密")


class ReauditFixesTests(unittest.TestCase):
    def test_indexed_secret_key_is_recognised(self) -> None:
        """复审 finding 4：clientSecret2 也要认。"""

        self.assertTrue(redact_util._is_secret_key("clientSecret2"))
        self.assertTrue(redact_util._is_secret_key("apiToken12"))
        self.assertFalse(redact_util._is_secret_key("anotherSecretValue98765"))

    def test_redact_value_handles_containers_without_recursing_forever(self) -> None:
        """复审 finding 29/30：bytes/tuple/set 要脱，自引用要打掉而不是 RecursionError。"""

        import subprocess_env

        secret = "sk-" + "Z9y8" * 6
        payload = {"t": (secret,), "s": {secret}, "b": secret.encode()}
        out = subprocess_env.redact_value(payload, [secret])
        self.assertNotIn(secret, repr(out))
        loop: list = []
        loop.append(loop)
        self.assertIsInstance(subprocess_env.redact_value(loop, [secret]), (list, str))

    def test_passthrough_bans_php_ini_scan_dir(self) -> None:
        """复审 finding 27：PHP_INI_SCAN_DIR 是代码加载入口。"""

        import subprocess_env

        self.assertTrue(subprocess_env.is_code_loading_env_name("PHP_INI_SCAN_DIR"))


class ProductHomeHardeningTests(unittest.TestCase):
    def test_isolated_subdir_is_checked(self) -> None:
        """审计 finding 4：engine-home/inner-home 必须在校验名单里。"""

        import product_home

        self.assertIn("engine-home/inner-home", product_home.ISOLATED_SUBDIRS)
        self.assertIn("engine-home", product_home.NAMES)

    def test_known_product_file_must_not_be_group_readable(self) -> None:
        """审计 finding 3：0644 的配置/库/会话文件也要拒。"""

        import os as _os
        import tempfile

        import product_home

        root = Path(tempfile.mkdtemp(prefix="ph-")).resolve()  # /var 是符号链接
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        for name in product_home.NAMES:
            (root / name).mkdir(mode=0o700, exist_ok=True)
        (root / "engine-home").mkdir(mode=0o700, exist_ok=True)
        config = root / "engine-home" / "config.yaml"
        config.write_text("model: x\n", encoding="utf-8")
        _os.chmod(config, 0o644)
        with self.assertRaises(ValueError):
            product_home.validate_root(root)
        _os.chmod(config, 0o600)
        product_home.validate_root(root)


if __name__ == "__main__":
    unittest.main()
