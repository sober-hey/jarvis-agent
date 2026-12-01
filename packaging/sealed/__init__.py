"""封存件：声明式情绪基因组（affect genome），JARVIS 不使用。

保留给将来单独开发的情感陪伴 AI；JARVIS 的定位是管家，生产路径一处都不导入本子包。

放子包而非 `packaging/` 顶层，与 `persona_lab` 同理：`unregistered_modules()` 只扫描
顶层 `*.py`，顶层模块必须带显式 wiring 契约；封存件不是产品组件，因此不能也不该
登记进 integration_registry。本子包无 import 时副作用，导入它也不会启动任何东西。

用法（仅封存件自测）：`import sealed.affect_genome`（工作目录 packaging/）。
"""

__all__: list[str] = []
