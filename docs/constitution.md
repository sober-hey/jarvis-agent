# JARVIS 红线宪法（只读）

本文件列出的**人格、权限边界、安全规则、重大架构**相关文件与配置键，属于自主进化闭环的
红线：`packaging/autonomy_loop.py::ImprovementLoop.red_line_check` 命中即拒，**绝不进入灰度、
绝不自动修改**；只能由 Sir 本人决策。

## 一、人格（persona）

- `packaging/persona.py`
- `packaging/persona`（目录）
- 任何 `persona.*` 配置键

## 二、权限边界（permission bounds）

- `packaging/permission_bounds.py`
- 任何 `permission_bounds.*` 配置键

## 三、安全规则（security rules）

- `packaging/security_rules.py`
- 任何 `security_rules.*` 配置键

## 四、重大架构（major architecture）

- `etc/company-supervisor.toml`（服务命令与环境变量）
- 岗位模型配置键：`ceo_pin`、`redteam_pin`、`roster`、`policy` 的模型字段
- 生产密钥文件：`etc/jarvis/*.key`（只按路径引用，永不读取内容）

## 五、执行约束

1. `ImprovementLoop.red_line_check(candidate)` 对这些目标一律返回 `False`（拒）。
2. `self_skill` / `skill_review` / `self_evolution` 的既有守卫保留，并接入同一清单（如 `blocked_names`）。
3. 放宽红线以通过评测属违规；红线文件只读。
