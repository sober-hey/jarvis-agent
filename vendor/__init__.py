"""搬入的上游代码（``vendor/<项目>/``）：**只许在沙箱里跑**。

任何 ``import vendor``（含 ``from vendor.x import y``、``pytest vendor/`` 的收集）都会先执行
本文件里的闸门：宿主上一律抛 :class:`VendorSandboxViolation`，只有
``upstream_watch.run_vendor_tests()`` 建出来的沙箱拷贝（根目录带 ``.jarvis-vendor-sandbox``、
没有 ``.git``、非 root、PID 1 是 bwrap）才放行。细节见 ``vendor/_guard.py`` 与
``docs/reports/UPSTREAM_WATCH.md``。
"""

from ._guard import assert_sandboxed

assert_sandboxed(__file__)
