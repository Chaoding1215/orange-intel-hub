---
name: arch-check
description: "仅在 orange-intel-hub 每完成 2 个重构/功能 Phase 后，或准备新增独立业务工作台/新分类模块前由用户显式触发，执行严格只读的架构健康度与底座复用体检。严禁日常自动触发或未经确认直接改码。"
---

# Arch Check (只读架构收敛与底座复用体检)

以**严格只读模式**扫描 `backend/`、`frontend/`、`config/` 与 `tests/`（跳过 `.gitignore` 目录），输出 1 屏精炼诊断：

1. **模块体量扫描**：列出前后端行数 Top 10 文件，标出任何突破 `550` 行软红线或职责再度混杂的模块及拆分切缝。
2. **五大横切底座逃逸检测**：检查是否有路由或新功能绕过 `TaskRunner`（私自建线程池/裸写预算计费）、绕过 `EventContextLoader`（私自串行扫月份读快照）、绕过 `RecallPipeline`（裸发未校验 `httpx` 请求）或绕过 `ArchiveBatchWriter`（循环内直写云盘索引）。
3. **三轴分类 SSOT 与语义 Token 漏网扫描**：扫描前后端是否重新出现硬编码 `BU` / `source_channel` / `STRATEGY_TECH` 字面量分支，以及 `frontend/` 是否混入脱离 `tokens.css` 的硬编码 Hex 颜色。
4. **热文档瘦身检查**：检查 `docs/LESSONS.md`（`<= 50` 行）与 `docs/REFACTOR_BLUEPRINT.md` 是否存在可下沉至 CI 门禁或归档的历史内容。

**输出约束**：仅输出 **Top 3 最高杠杆收敛建议**（痛点定位 / 收口方案 / 预估改动文件数），等待用户确认后再纳入施工。
