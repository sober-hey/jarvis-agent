# 服务器改动任务书：S2 录音跨设备号接管（同 recording_id + 同 manifest）

仓库：`/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local`（git 分支 feature/k3.1-control-plane，**工作树已有 187 个未提交改动，属于另一条线，别碰、别 commit、别 reset、别 checkout**）。
改前快照已存在 `/Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local/.agent-20261125/before/`（我做的），你只允许改任务书点名的文件。
Python：`/Volumes/扩展硬盘/软件开发/JARVIS/.venv/bin/python`（3.12，pytest 9.1）。测试命令：
```bash
cd /Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local
/Volumes/扩展硬盘/软件开发/JARVIS/.venv/bin/python -m pytest <你的测试文件> -q --no-header -p no:cacheprovider > /Volumes/扩展硬盘/软件开发/JARVIS/work/mac-local/.agent-20261125/logs/<name>.log 2>&1 &
```
（**必须后台跑**：这些测试文件单个要跑几分钟，前台会超时。跑完读 log 末尾。）

## 铁律
1. 只改点名文件；不改引擎 `web_server.py`（除非点名）；不 commit；不动 `data*/`、`etc/`、`bin/`。
2. 新增对外行为必须：① 有测试（新测试写在点名的测试文件里，风格照抄同文件既有用例）；② 只在能力开关/鉴权下暴露；③ 错误用**中文人话**（这个项目的既有风格）；④ 向后兼容（老客户端不受影响）。
3. 不要放宽既有校验来"跑通"；不要吞异常。
4. 结束时报告：改了哪些文件（行号）、新增/修改的对外契约、测试原始输出末 20 行、遗留风险。

## 背景
`packages/recording_upload.py`：录音按 `(device, recording_id)` 建行。手机一天换三次设备号（登录会吊销旧设备），
换号后旧行成孤儿：新设备号再传同一个 `recording_id` 会被当成"同 id 不同 manifest"回 409，
客户端只能重传全部 1 MiB 分片。生产上已有一场 15.6 分钟录音卡在"上传中"，只有 6/47 片。

## 要做
1. 在 `recording_create` 的处理路径里（找到调用 `create(...)` 的地方）加**接管**逻辑：
   同一 owner（同一账号/同一令牌主体）名下，若已存在**同 `recording_id`、同 `total_sha256`（若请求里带）或同 `total_bytes` + 分片数**的行，
   则把旧行的分片目录/清单**接管**到新设备号这一行：不复制音频、只把所有权与状态迁过来（旧行标记 `superseded_by`），
   返回 `200`（或该模块既有的 201）且带上 `adopted: true`、`resumed_from_index: <已有片数>`。
   若 manifest 不一致 → 仍按既有 409 语义拒绝（不要放宽）。
2. 迁移必须是原子的：先写新行 + 指向同一存储目录，再把旧行标 `superseded_by`；中途失败要能回滚（旧行仍可用）。
3. 测试（写进 `packages/test_recording_upload.py`）：
   - 设备 A 传 6 片 → 换设备 B 用同 `recording_id` + 同 manifest `create` → 拿到 `adopted: true`、`resumed_from_index: 6`，**不需要重传前 6 片**；
   - 设备 B 用同 id 但**不同** manifest → 依旧 409，且旧行完好；
   - 设备 B **不同 owner** 用同 id → 409/404（不许跨 owner 接管）；
   - 接管后 `complete` 能成功，状态机与既有测试一致。
