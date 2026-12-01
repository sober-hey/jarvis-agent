"""跳过必须精确计数：Linux 专用用例的跳过集合被钉死，多一条少一条都红。

`test_k0_tasks_sandbox_exec` 里那 15 条证明的是 **bwrap/prlimit 后端**（Linux 专有）。
macOS 是唯一部署平台，生产走 seatbelt（packaging/seatbelt_sandbox.py），所以这 15 条在
macOS 上必然无法运行——但「无法运行」不等于「可以随便 skip」：

* 少一条 → 有人删了用例，这里红；
* 多一条 → 有人为了变绿偷偷加 skip，这里红。

Linux 上 ISOLATION_READY 为真，装饰器不生效，这 15 条照跑照证明。
"""

from __future__ import annotations

import importlib
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

#: 钉死清单：只有这 15 条允许因「Linux 后端不可用」被跳过。
PINNED = {
    "test_cancel_mid_run_ends_canceled",
    "test_command_runs_and_captures_streams",
    "test_cwd_inside_workspace_and_job_dir_writable",
    "test_declared_network_shares_net_namespace",
    "test_oversized_output_is_capped_and_flagged",
    "test_process_ceiling_kills_the_tree",
    "test_repeated_job_id_is_idempotent_and_conflicts_are_refused",
    "test_root_execution_must_prefix_setpriv_without_capabilities",
    "test_run_as_uid_really_runs_as_that_uid_and_is_recorded",
    "test_run_refuses_an_identity_that_bypassed_validate",
    "test_stdin_is_delivered",
    "test_symlinked_cwd_is_refused",
    "test_undeclared_network_is_isolated",
    "test_wall_clock_ceiling_kills_process_group",
    "test_write_outside_job_dir_is_refused_by_kernel",
}


class SkipInventoryTests(unittest.TestCase):
    def test_only_the_pinned_linux_only_cases_may_be_skipped(self) -> None:
        module = importlib.import_module("test_k0_tasks_sandbox_exec")
        suite = module.SandboxExecTest
        skipped = {
            name
            for name in dir(suite)
            if name.startswith("test_")
            and getattr(getattr(suite, name), "__unittest_skip__", False)
        }
        if not module.ISOLATION_READY:
            self.assertEqual(
                skipped,
                PINNED,
                f"跳过集合与钉死清单不一致：多了 {sorted(skipped - PINNED)} / 少了 {sorted(PINNED - skipped)}",
            )
        else:
            self.assertEqual(
                skipped,
                set(),
                "这台机器上 bwrap/prlimit 可用，就不许有任何一条被跳过",
            )

    def test_every_pinned_case_still_exists(self) -> None:
        module = importlib.import_module("test_k0_tasks_sandbox_exec")
        present = {n for n in dir(module.SandboxExecTest) if n.startswith("test_")}
        missing = PINNED - present
        self.assertEqual(missing, set(), f"钉死清单里的用例已被删除：{sorted(missing)}")


if __name__ == "__main__":
    unittest.main()
