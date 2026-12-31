---
name: phase-debug
description: "仅在 orange-intel-hub 当前 Phase 连续报错超过 2 轮、单测假绿但 Staging/云盘实跑异常、或出现锁竞争与配额限流时触发，用于打断盲改死循环并执行 4 步根因排错。不要用于首次简单语法报错。"
---

# Phase Debug (止损根因排错 & 纵深防御)

立即停止盲目试错改代码，严格执行以下 4 步：

1. **锁死上下文收集原始证据**：仅读取报错堆栈直接指向的源码文件、关联配置与完整终端输出，严禁全库泛搜或同时改动多个无关模块。
2. **收敛假设 & 质疑假绿**：
   - 用一句话写明“实际现象 vs 预期契约”，列出最多 2 个根因假设（重点排查：分段锁重入/死锁、`_content_cache` 失效遗漏、三轴分类 Schema 默认值、ES Module 导入路径/CORS、Python 镜像无 `node` 环境差异）。
   - **质疑假绿**：若 `LocalStorageBackend` 单测通过但 `gdrive` 异常，优先核查 `test_storage_contract.py` 的 `FakeDriveServer` 是否遗漏了重复同名文件、404 文件 ID 漂移或并发锁竞争模拟。
3. **最小复现与边界纵深修复**：先写出能稳定复现该故障的最小单测（看到红灯），再在横切底座边界（`storage/`、`security.py`、`task_runner.py`）实施根因修复（严禁在业务点位用 `try...except: pass` 吞异常掩盖）。
4. **防复发沉淀**：实跑全量门禁转绿后，若该暗礁无法由类型/契约测试静态拦截，将其压缩为 `<= 2` 行追加至 `docs/LESSONS.md`。
