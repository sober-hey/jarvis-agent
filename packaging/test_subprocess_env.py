"""Unit tests for credential-safe subprocess environments and redaction."""

from __future__ import annotations

import os
import unittest
from unittest.mock import patch

import subprocess_env


class ScrubbedEnvTests(unittest.TestCase):
    def test_base_allowlist_keeps_locale_and_path_but_drops_everything_else(self):
        source = {
            "PATH": "/usr/bin",
            "HOME": "/home/sir",
            "LANG": "en_US.UTF-8",
            "TMPDIR": "/tmp",
            "TERM": "xterm",
            "RANDOM_HARMLESS_VAR": "should-not-survive",
            "SOME_OTHER_THING": "also-dropped",
        }
        env = subprocess_env.scrubbed_env(source=source)
        self.assertEqual(
            env,
            {
                "PATH": "/usr/bin",
                "HOME": "/home/sir",
                "LANG": "en_US.UTF-8",
                "TMPDIR": "/tmp",
                "TERM": "xterm",
            },
        )

    def test_credential_looking_names_are_dropped_even_from_the_allowlist_source(self):
        source = {"PATH": "/usr/bin", "AMAP_API_KEY": "fake-secret-value-123456"}
        env = subprocess_env.scrubbed_env(source=source)
        self.assertEqual(env, {"PATH": "/usr/bin"})

    def test_always_drop_names_are_removed_even_though_their_name_looks_harmless(self):
        source = {"PATH": "/usr/bin", "SSH_AUTH_SOCK": "/tmp/agent.sock"}
        env = subprocess_env.scrubbed_env(source=source)
        self.assertEqual(env, {"PATH": "/usr/bin"})

    def test_extra_is_merged_and_credential_scrubbed_by_default(self):
        env = subprocess_env.scrubbed_env(
            {"SHELL_EXECUTOR_TEST": "override", "FAKE_EXTRA_TOKEN": "fake-secret-value-123456"},
            source={"PATH": "/usr/bin"},
        )
        self.assertEqual(env, {"PATH": "/usr/bin", "SHELL_EXECUTOR_TEST": "override"})

    def test_trust_extra_passes_declared_credential_through_verbatim(self):
        env = subprocess_env.scrubbed_env(
            {"DECLARED_API_TOKEN": "needed-by-this-mcp-server"},
            source={"PATH": "/usr/bin"},
            trust_extra=True,
        )
        self.assertEqual(
            env, {"PATH": "/usr/bin", "DECLARED_API_TOKEN": "needed-by-this-mcp-server"}
        )

    def test_default_source_is_the_real_process_environment(self):
        with patch.dict(
            os.environ, {"PATH": os.environ.get("PATH", "/usr/bin"), "FAKE_REAL_SECRET_KEY": "x"}
        ):
            env = subprocess_env.scrubbed_env()
        self.assertIn("PATH", env)
        self.assertNotIn("FAKE_REAL_SECRET_KEY", env)


class PassthroughEnvTests(unittest.TestCase):
    """JARVIS_TOOL_ENV_PASSTHROUGH is an operator-only opt-in (not model/caller-controlled)."""

    def test_nothing_is_passed_through_by_default(self):
        source = {"PATH": "/usr/bin", "HTTPS_PROXY": "http://proxy.example:8080"}
        env = subprocess_env.scrubbed_env(source=source)
        self.assertEqual(env, {"PATH": "/usr/bin"})

    def test_explicitly_listed_names_pass_through_even_though_proxy_looks_credential_shaped(self):
        source = {
            "PATH": "/usr/bin",
            "HTTPS_PROXY": "http://proxy.example:8080",
            "NO_PROXY": "localhost",
            "JARVIS_TOOL_ENV_PASSTHROUGH": "HTTPS_PROXY,NO_PROXY",
        }
        env = subprocess_env.scrubbed_env(source=source)
        self.assertEqual(env["HTTPS_PROXY"], "http://proxy.example:8080")
        self.assertEqual(env["NO_PROXY"], "localhost")
        self.assertNotIn("JARVIS_TOOL_ENV_PASSTHROUGH", env)

    def test_unlisted_names_are_still_dropped_when_passthrough_is_set(self):
        source = {
            "PATH": "/usr/bin",
            "HTTPS_PROXY": "http://proxy.example:8080",
            "RANDOM_OTHER_VAR": "nope",
            "JARVIS_TOOL_ENV_PASSTHROUGH": "HTTPS_PROXY",
        }
        env = subprocess_env.scrubbed_env(source=source)
        self.assertNotIn("RANDOM_OTHER_VAR", env)

    def test_passthrough_only_reads_from_source_not_from_extra(self):
        # A caller- or model-supplied `extra` cannot grant itself passthrough
        # by also setting this name in extra; only the daemon's own base
        # environment is consulted for *which names* to pass through.
        env = subprocess_env.scrubbed_env(
            {"JARVIS_TOOL_ENV_PASSTHROUGH": "HTTPS_PROXY", "HTTPS_PROXY": "http://evil:1"},
            source={"PATH": "/usr/bin"},
        )
        self.assertNotIn("HTTPS_PROXY", env)


class LooksLikeCredentialTests(unittest.TestCase):
    def test_known_patterns_and_names_are_flagged(self):
        for name in (
            "AMAP_API_KEY",
            "OPENAI_API_KEY",
            "JARVIS_KEY_FILE",
            "JARVIS_FIXTURE_MODEL_KEY",
            "JARVIS_TEST_SECRET",
            "GITHUB_TOKEN",
            "DB_PASSWORD",
            "SOME_AUTH_HEADER",
            "SESSION_COOKIE",
            "SSH_AUTH_SOCK",
            "GPG_AGENT_INFO",
        ):
            with self.subTest(name=name):
                self.assertTrue(subprocess_env.looks_like_credential(name))

    def test_ordinary_names_are_not_flagged(self):
        for name in ("PATH", "HOME", "LANG", "HERMES_HOME", "JARVIS_HEALTH_DB", "USER"):
            with self.subTest(name=name):
                self.assertFalse(subprocess_env.looks_like_credential(name))

    def test_new_short_segment_patterns_are_flagged_as_a_whole_underscore_segment(self):
        for name in ("AWS_AK", "AWS_SK", "DB_DSN", "GITHUB_PAT", "HTTPS_PROXY", "NO_PROXY"):
            with self.subTest(name=name):
                self.assertTrue(subprocess_env.looks_like_credential(name))

    def test_short_segment_patterns_do_not_false_positive_on_ordinary_words(self):
        # "AK"/"SK" appear as bare substrings inside these ordinary names;
        # the segment pattern must require underscore/start/end boundaries.
        for name in ("CIRCUIT_BREAKER", "TASK_ID", "DISK_USAGE", "SPEAKER_CONFIG", "PATH"):
            with self.subTest(name=name):
                self.assertFalse(subprocess_env.looks_like_credential(name))


class KnownCredentialValuesTests(unittest.TestCase):
    def test_collects_only_values_of_credential_looking_names(self):
        source = {
            "AMAP_API_KEY": "fake-secret-value-123456",
            "OTHER_TOKEN": "fake-other-value-abcdef",
            "PATH": "/usr/bin",
            "EMPTY_KEY": "",
        }
        # Known values also include every value registered through
        # product_config/amap/mcp_bridge elsewhere in the suite; isolate the
        # registry so this assertion keeps testing only the source mapping.
        with patch.object(subprocess_env, "_registered_secrets", set()):
            values = subprocess_env.known_credential_values(source)
        self.assertEqual(sorted(values), ["fake-other-value-abcdef", "fake-secret-value-123456"])

    def test_includes_whitespace_stripped_variant_of_a_credential_value(self):
        source = {"AMAP_API_KEY": "  fake-secret-value-123456  \n"}
        values = subprocess_env.known_credential_values(source)
        self.assertIn("  fake-secret-value-123456  \n", values)
        self.assertIn("fake-secret-value-123456", values)

    def test_extracts_url_password_from_any_value_regardless_of_name(self):
        source = {
            "GENERIC_SERVICE_URL": "https://svc-user:fake-url-password-999@example.com/db",
            "PATH": "/usr/bin",
        }
        values = subprocess_env.known_credential_values(source)
        self.assertIn("fake-url-password-999", values)

    def test_registered_secrets_are_included(self):
        with patch.object(subprocess_env, "_registered_secrets", set()):
            subprocess_env.register_secret("fake-file-loaded-secret-42")
            values = subprocess_env.known_credential_values({"PATH": "/usr/bin"})
        self.assertIn("fake-file-loaded-secret-42", values)

    def test_register_secret_also_registers_stripped_variant_and_ignores_short_values(self):
        with patch.object(subprocess_env, "_registered_secrets", set()):
            subprocess_env.register_secret("  fake-file-loaded-secret-42  ")
            subprocess_env.register_secret("short")
            registered = subprocess_env._registered_secrets
        self.assertIn("fake-file-loaded-secret-42", registered)
        self.assertIn("  fake-file-loaded-secret-42  ", registered)
        self.assertNotIn("short", registered)

    def test_registered_secret_url_password_is_also_extracted(self):
        with patch.object(subprocess_env, "_registered_secrets", set()):
            subprocess_env.register_secret("postgres://dbuser:fake-dsn-password-7@host/db")
            values = subprocess_env.known_credential_values({"PATH": "/usr/bin"})
        self.assertIn("fake-dsn-password-7", values)


class ProxyEndpointNotCredentialTests(unittest.TestCase):
    """代理变量误当凭据 / 良性脱敏被当拒收 的回归（waiting_sir 根因）。

    代理类变量名天然命中凭据正则，但值是端点（或 host 列表）而不是秘密。
    若把整条值当凭据收集，工具输出里合法的代理地址会被抹成 [REDACTED]，
    且等值的合法变量会在 _value_is_known_secret 里被当拒收。
    """

    def test_plain_proxy_endpoint_is_not_collected_as_a_secret_value(self):
        source = {
            "PATH": "/usr/bin",
            "HTTPS_PROXY": "http://proxy.local:3128",
            "NO_PROXY": "localhost,127.0.0.1",
        }
        with patch.object(subprocess_env, "_registered_secrets", set()):
            values = subprocess_env.known_credential_values(source)
        self.assertEqual(values, [])
        # 良性代理地址不被从工具输出里抹掉（脱敏不误伤）。
        text = "via http://proxy.local:3128 reachable"
        self.assertEqual(subprocess_env.redact_text(text, values), text)

    def test_proxy_url_password_component_is_still_a_secret(self):
        source = {"PATH": "/usr/bin", "HTTPS_PROXY": "http://user:p4ss@proxy.local:3128"}
        with patch.object(subprocess_env, "_registered_secrets", set()):
            values = subprocess_env.known_credential_values(source)
        self.assertIn("p4ss", values, "代理 URL 里的口令分量仍然是秘密")
        self.assertNotIn("http://user:p4ss@proxy.local:3128", values)


class RedactTests(unittest.TestCase):
    def test_redact_text_replaces_long_secrets_but_not_short_ones(self):
        text = subprocess_env.redact_text(
            "token=fake-secret-value-123456 pin=1234 ok",
            ["fake-secret-value-123456", "1234"],
        )
        self.assertEqual(text, "token=[REDACTED] pin=1234 ok")

    def test_redact_text_prefers_longest_match_first(self):
        text = subprocess_env.redact_text(
            "outer-fake-secret-value-123456-inner",
            ["fake-secret-value-123456", "fake-secret-value-123456-inner"],
        )
        self.assertEqual(text, "outer-[REDACTED]")

    def test_redact_text_is_noop_without_secrets_or_text(self):
        self.assertEqual(subprocess_env.redact_text("hello", []), "hello")
        self.assertEqual(subprocess_env.redact_text("", ["fake-secret-value-123456"]), "")

    def test_redact_value_walks_nested_structures_and_keeps_other_types(self):
        secret = "fake-secret-value-123456"
        value = {
            "stdout": f"before {secret} after",
            "items": [secret, {"nested": secret}, 42, None, True],
            "count": 3,
        }
        redacted = subprocess_env.redact_value(value, [secret])
        self.assertEqual(
            redacted,
            {
                "stdout": "before [REDACTED] after",
                "items": ["[REDACTED]", {"nested": "[REDACTED]"}, 42, None, True],
                "count": 3,
            },
        )

    def test_redact_value_plain_string_and_passthrough_scalars(self):
        secret = "fake-secret-value-123456"
        self.assertEqual(subprocess_env.redact_value(f"x={secret}", [secret]), "x=[REDACTED]")
        self.assertEqual(subprocess_env.redact_value(42, [secret]), 42)
        self.assertIsNone(subprocess_env.redact_value(None, [secret]))

    def test_redact_value_returns_value_unchanged_when_no_secrets_qualify(self):
        value = {"stdout": "nothing secret here"}
        self.assertEqual(subprocess_env.redact_value(value, ["short"]), value)

    def test_redact_value_also_redacts_dict_keys(self):
        secret = "fake-secret-value-123456"
        value = {f"header-{secret}": "ok"}
        redacted = subprocess_env.redact_value(value, [secret])
        self.assertEqual(redacted, {"header-[REDACTED]": "ok"})


class RegisterSecretTests(unittest.TestCase):
    def test_register_secret_requires_no_prior_environ_presence(self):
        with patch.object(subprocess_env, "_registered_secrets", set()):
            subprocess_env.register_secret("fake-standalone-secret-value-1")
            text = subprocess_env.redact_text(
                "leaked: fake-standalone-secret-value-1",
                subprocess_env.known_credential_values({"PATH": "/usr/bin"}),
            )
        self.assertEqual(text, "leaked: [REDACTED]")

    def test_register_secret_ignores_non_string_input(self):
        with patch.object(subprocess_env, "_registered_secrets", set()):
            subprocess_env.register_secret(12345)  # type: ignore[arg-type]
            self.assertEqual(subprocess_env._registered_secrets, set())


class SelfEvaluationTests(unittest.TestCase):
    def test_module_hook_is_offline_and_describes_real_limits(self):
        from contextlib import ExitStack
        from datetime import UTC, datetime, timedelta


        hook = getattr(subprocess_env, "self_evaluate", None)
        self.assertTrue(callable(hook), "module-level self_evaluate is required")
        before = datetime.now(UTC)
        with ExitStack() as stack:
            for target in (
                "builtins.open",
                "pathlib.Path.open",
                "pathlib.Path.read_text",
                "pathlib.Path.read_bytes",
                "os.open",
                "os.stat",
                "os.listdir",
                "os.scandir",
                "subprocess.Popen",
                "subprocess.run",
            ):
                stack.enter_context(patch(target, side_effect=AssertionError(target)))
            report = hook()
            another = hook()
        self.assertEqual(
            set(report),
            {
                "module",
                "domain",
                "current_version",
                "known_limitations",
                "improvement_directions",
                "last_evaluated_at",
            },
        )
        self.assertEqual(report["module"], "subprocess_env")
        for name in ("domain", "current_version"):
            self.assertIsInstance(report[name], str)
            self.assertTrue(report[name].strip())
        for name in ("known_limitations", "improvement_directions"):
            self.assertIsInstance(report[name], list)
            self.assertTrue(report[name])
            self.assertTrue(all(isinstance(s, str) and s.strip() for s in report[name]))
        stamp = datetime.fromisoformat(report["last_evaluated_at"])
        self.assertIsNotNone(stamp.tzinfo)
        self.assertEqual(stamp.utcoffset(), timedelta(0))
        self.assertLessEqual(before, stamp)
        self.assertLessEqual(stamp, datetime.now(UTC))
        report["known_limitations"].append("caller mutation")
        self.assertNotIn("caller mutation", another["known_limitations"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
