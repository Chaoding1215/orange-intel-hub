---
name: handoff-learn
description: "仅在 orange-intel-hub 单个重构 Phase 验收通过、完成 git commit 且准备切换新会话前触发，用于提炼运行暗礁至 docs/LESSONS.md、清理已自动化条目并调用 scripts/update_context_snapshot.py 覆写上下文快照。不要用于日常普通编码。"
---

# Handoff Learn (Phase 收尾沉淀、快照刷新与上下文瘦身)

1. **提炼真实运行暗礁**：回顾本 Phase 发生的 Cloud Run 拓扑、Google Drive API 限流/锁竞争、多引擎搜索或跨平台差异问题；过滤普通语法错误，仅提炼 1–3 条硬教训（单条 <= 2 行，“现象 -> 规避做法”）。
2. **机械化下沉与热文档剪枝**：凡已固化为 `ruff`/`pyright`/`StorageContractTest`/架构单测的规则，不再写入 `docs/LESSONS.md`，并顺手删去已被自动化覆盖的旧条目（保持全文 <= 50 行）。
3. **同步覆写项目快照**：更新 `.agents/context_focus.json` 当前里程碑与下一待办 Phase，执行 `python3 scripts/update_context_snapshot.py --no-fetch` 原子刷新 `.agents/CONTEXT_SNAPSHOT.md`（严禁写入任何密钥或 Token）。
4. **提交并强制切断会话**：提交文档快照更新，明确提醒用户：**当前 Phase 已闭环，请新开干净会话执行下一 Phase 以节省 Token 并保持上下文纯净**（每连续完成 2 个 Phase 提示可按需先跑一次 `arch-check`）。
