"""Tests for alipay_vault.

The interesting property is not "does it call security" but "can a secret leak
when something goes wrong".  Every test that touches a value asserts on the
absence of the value in str(exception), repr(secret), formatted output and the
argv handed to the child process.

A stub `security` is injected through the binary argument, so these run without
touching the real keychain.
"""

import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import alipay_vault as av

STUB = """#!/bin/bash
# minimal security(1) stand-in; state lives in $STUB_STORE/<service>.<account>
op="$1"; shift
svc=""; acct=""; want=0; update=0; wflag=0
while [ $# -gt 0 ]; do
  case "$1" in
    -s) svc="$2"; shift 2;;
    -a) acct="$2"; shift 2;;
    -w) wflag=1; shift;;
    -U) update=1; shift;;
    *) shift;;
  esac
done
f="$STUB_STORE/$svc.$acct"
case "$op" in
  find-generic-password)
    [ -f "$f" ] || exit 44
    if [ "$wflag" = "1" ]; then cat "$f"; fi
    exit 0;;
  add-generic-password)
    if [ -f "$f" ] && [ "$update" != "1" ]; then exit 45; fi
    cat > "$f"      # password arrives on stdin
    exit 0;;
  delete-generic-password)
    [ -f "$f" ] || exit 44
    rm -f "$f"; exit 0;;
esac
exit 1
"""


class VaultCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="vault-test-")
        self.addCleanup(lambda: subprocess.run(["rm", "-rf", self.tmp]))
        self.binary = os.path.join(self.tmp, "security")
        Path(self.binary).write_text(STUB)
        os.chmod(self.binary, os.stat(self.binary).st_mode | stat.S_IEXEC)
        self.store = os.path.join(self.tmp, "store")
        os.makedirs(self.store)
        os.environ["STUB_STORE"] = self.store
        # 先探一次桩进程能不能真跑起来：本机若把子进程执行挡在"程序策略检查"上
        # （宿主 broker 不可用），这一档测的就不是我们的代码，跳过比假红/假绿都对。
        probe = subprocess.run(
            [self.binary, "add-generic-password", "-s", "probe-svc", "-a", "probe-acct", "-w", "probe-value"],
            capture_output=True, text=True,
        )
        wrote = os.path.exists(os.path.join(self.store, "probe-svc.probe-acct"))
        if "Brokered program policy" in (probe.stderr or "") or not wrote:
            self.skipTest(
                "宿主把子进程执行挡在程序策略检查上（broker 不可用）：桩进程回 0 但没真写，"
                "这一档测的已不是本仓代码"
            )
        self.vault = av.KeychainVault(binary=self.binary)

    # -- happy path ----------------------------------------------------

    def test_put_then_get_round_trips(self):
        secret = av.generate_password(20)
        self.vault.put("alipay", "me@example.com", secret)
        self.assertEqual(self.vault.get("alipay", "me@example.com"), secret)

    def test_service_is_namespaced(self):
        self.vault.put("alipay", "me@example.com", av.generate_password())
        items = os.listdir(self.store)
        self.assertEqual(items, ["jarvis.alipay.me@example.com"])

    def test_already_namespaced_service_is_not_doubled(self):
        self.vault.put("jarvis.alipay", "a", av.generate_password())
        self.assertEqual(os.listdir(self.store), ["jarvis.alipay.a"])

    def test_overwrite_replaces_value(self):
        self.vault.put("alipay", "a", av.Secret("first"))
        self.vault.put("alipay", "a", av.Secret("second"), overwrite=True)
        self.assertEqual(self.vault.get("alipay", "a"), av.Secret("second"))

    def test_overwrite_survives_the_update_quirk(self):
        """`-U` with an interactive `-w` cannot update an existing item.

        `security` still takes the create path and fails with "The specified
        item already exists", so put(overwrite=True) must delete first. The
        stub below reproduces the real binary's behaviour: it rejects `-U`
        whenever an item is present.
        """
        real = os.path.join(self.tmp, "security-u-quirk")
        Path(real).write_text(STUB.replace(
            'if [ -f "$f" ] && [ "$update" != "1" ]; then exit 45; fi',
            'if [ -f "$f" ]; then exit 45; fi'))
        os.chmod(real, 0o755)
        vault = av.KeychainVault(binary=real)
        vault.put("alipay", "a", av.Secret("first"))
        vault.put("alipay", "a", av.Secret("second"), overwrite=True)
        self.assertEqual(vault.get("alipay", "a"), av.Secret("second"))

    def test_duplicate_without_overwrite_is_reported(self):
        self.vault.put("alipay", "a", av.Secret("first"))
        with self.assertRaises(av.VaultDuplicate):
            self.vault.put("alipay", "a", av.Secret("second"))

    def test_has_and_delete(self):
        self.assertFalse(self.vault.has("alipay", "a"))
        self.vault.put("alipay", "a", av.Secret("x"))
        self.assertTrue(self.vault.has("alipay", "a"))
        self.assertTrue(self.vault.delete("alipay", "a"))
        self.assertFalse(self.vault.has("alipay", "a"))
        self.assertFalse(self.vault.delete("alipay", "a"))

    def test_missing_item_raises_vault_missing(self):
        with self.assertRaises(av.VaultMissing):
            self.vault.get("alipay", "nobody")

    # -- the leak tests ------------------------------------------------

    def test_secret_never_prints_in_repr_str_or_format(self):
        secret = av.Secret("hunter2-alipay")
        self.assertEqual(repr(secret), "<secret>")
        self.assertEqual(str(secret), "<secret>")
        self.assertEqual(f"{secret}", "<secret>")
        self.assertEqual("{}".format(secret), "<secret>")
        self.assertEqual("%s" % secret, "<secret>")
        self.assertNotIn("hunter2", repr([secret]))
        self.assertNotIn("hunter2", str({"pwd": secret}))

    def test_secret_does_not_compare_to_plain_string(self):
        # `assert secret == "hunter2"` must not work: it would encourage
        # secrets as string literals in tests and shell snippets.
        self.assertFalse(av.Secret("hunter2") == "hunter2")
        self.assertTrue(av.Secret("hunter2") == av.Secret("hunter2"))

    def test_secret_value_not_in_error_messages(self):
        self.vault.put("alipay", "a", av.Secret("hunter2-alipay"))
        # Force a failure path on a *present* item: a locked keychain is
        # simulated by pointing at a binary that always fails.
        broken = os.path.join(self.tmp, "security-broken")
        Path(broken).write_text("#!/bin/bash\necho 'error: hunter2-alipay leaked'\nexit 1\n")
        os.chmod(broken, 0o755)
        vault = av.KeychainVault(binary=broken)
        with self.assertRaises(av.VaultUnavailable) as ctx:
            vault.get("alipay", "a")
        self.assertNotIn("hunter2", str(ctx.exception))

    def test_failure_message_does_not_echo_account(self):
        broken = os.path.join(self.tmp, "security-broken")
        Path(broken).write_text("#!/bin/bash\nexit 1\n")
        os.chmod(broken, 0o755)
        vault = av.KeychainVault(binary=broken)
        with self.assertRaises(av.VaultUnavailable) as ctx:
            vault.get("alipay", "someone@example.com")
        self.assertNotIn("someone@example.com", str(ctx.exception))

    def test_password_is_not_passed_in_argv(self):
        """`ps` shows argv to every local user; the password must go on stdin."""
        recorder = os.path.join(self.tmp, "security-argv")
        argv_dump = os.path.join(self.tmp, "argv.txt")
        Path(recorder).write_text(
            "#!/bin/bash\n"
            f"printf '%s\\n' \"$@\" > {argv_dump}\n"
            'cat > /dev/null\n'
            "exit 0\n")
        os.chmod(recorder, 0o755)
        vault = av.KeychainVault(binary=recorder)
        vault.put("alipay", "a", av.Secret("hunter2-alipay"))
        recorded = Path(argv_dump).read_text()
        self.assertNotIn("hunter2", recorded)

    def test_missing_binary_raises_vault_unavailable(self):
        vault = av.KeychainVault(binary=os.path.join(self.tmp, "no-such-binary"))
        with self.assertRaises(av.VaultUnavailable):
            vault.get("alipay", "a")

    # -- password generation -------------------------------------------

    def test_generated_password_length_and_alphabet(self):
        pw = av.generate_password(24).reveal()
        self.assertEqual(len(pw), 24)
        self.assertTrue(pw.isalnum())

    def test_generated_passwords_differ(self):
        self.assertNotEqual(av.generate_password(24), av.generate_password(24))

    def test_short_password_refused(self):
        with self.assertRaises(ValueError):
            av.generate_password(8)

    # -- context manager -----------------------------------------------

    def test_with_secret_drops_reference(self):
        self.vault.put("alipay", "a", av.Secret("hunter2"))
        with av.with_secret(self.vault, "alipay", "a") as secret:
            self.assertEqual(secret.reveal(), "hunter2")
        with self.assertRaises(av.VaultMissing):
            with av.with_secret(self.vault, "alipay", "nobody"):
                pass


if __name__ == "__main__":
    unittest.main()
