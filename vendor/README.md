# vendor/ — 搬入的上游代码，只许在沙箱里跑

这个目录放的是 CEO 判 `adopt` 后从上游搬进来的代码（`vendor/<项目>/`），保留原署名与 license。
它**不属于** JARVIS 自己的代码，执行规则只有一条：

> 只能在 `upstream_watch.run_vendor_tests()` 建出来的 bubblewrap 沙箱拷贝里运行。

技术拦截（三道，都是代码不是提示）：

| 位置 | 行为 |
| --- | --- |
| `pyproject.toml`（`norecursedirs`）+ 仓库根 `conftest.py` | 宿主 `pytest` 不收集 `vendor/`（`collect_ignore` + `pytest_ignore_collect`） |
| `vendor/__init__.py` + `vendor/conftest.py` → `vendor/_guard.py` | 宿主进程 `import vendor` / 在 `vendor/` 里收集测试时直接抛 `VendorSandboxViolation` |
| `scripts/jarvis_dev_run.sh` | 工作树里有 `vendor/` 改动就拒跑宿主轮次（`--vendor-guard-only` 是它的可测入口） |

放行条件（沙箱拷贝里全满足）：根目录有 `run_vendor_tests()` 现写的 `.jarvis-vendor-sandbox`
随机 token、没有 `.git`、euid 非 0、PID 1 是 `bwrap`。

能力边界：这些拦截挡的是「直接执行」。以 root 在宿主上跑的人可以把源码读走另存改名再跑，
那一步只有上线前的复审能挡——别把这里的闸门当成「代码抄不出去」的保证。
