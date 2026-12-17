# Orange Intel Hub — 覆写式上下文快照 (Context Snapshot)

> **Last Overwritten**: `2026-12-17 10:01 UTC` | **Remote Sync**: `fetched` | **Mode**: 覆写式单文件（严禁追加历史日志，新对话 Turn 1 直读本文件即可零噪音接续）

## 1. 当前焦点与待办 (Active Focus)
- **当前阶段**: PR #34 已合入 staging 验证：修复生产首次 v5 全量预生成暴露的降级缓存污染与英文/导航碎片混入问题（禁止降级 heuristic 落盘并自动自愈历史脏缓存、过滤快照头与网页导航并禁止外语混入中文要点、批处理降为双并发限流 + 滑动窗口严格执行 budget_seconds 保障 analysis_bundle_30d.json 稳定落盘）
- **下一步**: 在 Staging 环境验证 PR #34 部署与 pregenerate-analysis 执行结果，确认后再将 staging 合入 main 发布生产并在生产自动治愈 Djoliba 等历史降级卡片
- **下一步**: 后续独立规划并实现全站样式与配色主题功能模块

### Staging 领先 Main 的核心待发布变更
- PR #34：研判预生成稳健性修复（降级缓存拦截与自愈、快照头/导航与英文隔离、2并发限流 + 有界预算截断与汇总包稳健落盘，待 Staging 验证后经确认再合入 main）

## 2. 分支与发布拓扑 (Live Git & Runtime State)
- **本地当前分支**: `dev`（工作区: `1 uncommitted file(s)`）
- **发布同步状态**: `origin/staging` 领先 `origin/main` 4 个提交（待验收发布）
- **`dev`**: `e429b1d fix(analysis): block degraded heuristic cache, strip nav/English leakage, throttle & bound pregen budget`
- **`origin/staging`**: `3750699 Merge pull request #34 from Chaoding1215/dev`
- **`origin/main`**: `1336103 Merge pull request #33 from Chaoding1215/staging`
- **测试与语法**: Backend `37 collected (tests/test_backend_core.py)` | Frontend JS `OK (node --check, 2 script block)`
- **Production Cloud Run**: `PR #33 merged to main (1336103, 2026-12-16; includes PR #32 dual-tab pregen bundle & compact dashboard cards)` | Models: `fast=gemini-4-hydrogen / deep=gemini-4-neon`
- **Search Stack**: `tavily+brave+serpapi (serpapi_enabled=true, monthly_budget=240)`
- **Production Drive Health**: 52 active cards (48 active_14d + 4 cooling_30d), 0 errors, last daily run 2026-12-16T07:47:19Z

### `origin/staging` 领先 `origin/main` 的提交
- `3750699 Merge pull request #34 from Chaoding1215/dev`
- `e429b1d fix(analysis): block degraded heuristic cache, strip nav/English leakage, throttle & bound pregen budget`
- `b7708c2 chore(context): update snapshot after releasing PR #33 to main [skip ci]`
- `5d3e2fe chore(context): update snapshot after merging PR #32 to staging [skip ci]`

## 3. 最近 PR 记录 (Recent PRs)
- #34 [`MERGED` → `staging`] fix(analysis): 禁止降级缓存污染与自动自愈、清理英文/导航碎片、批处理限流与严格预算截断
- #33 [`MERGED` → `main`] release: 每日批处理双 Tab 全量预生成汇总包、展开研判 0ms 直出及主看板卡片紧凑化（PR #32）
- #32 [`MERGED` → `staging`] feat(analysis,ui): 每日批处理双 Tab 全量预生成汇总包、展开研判 0ms 直出及主看板卡片紧凑化
- #31 [`MERGED` → `main`] release(v4): 展开研判 v4（内容自适应篇幅/官方观点引句/对照标签/纯净版卡片与一键高清截图分享）
- #30 [`MERGED` → `staging`] feat(analysis): 纯净版卡片分享弹窗新增「📸 截图分享」一键生成高清内存剪贴板截图
- #29 [`MERGED` → `staging`] feat(analysis): 展开研判 v4（内容自适应篇幅/官方观点引句/对照标签/纯净版卡片分享弹窗）
- #28 [`MERGED` → `main`] release: 定时刷新按日置顶、5大功能独立页、同Tab秒回与展开研判 v3 生产发布
- #27 [`MERGED` → `staging`] feat(analysis,nav): 同 Tab 跳转、看板秒回与展开研判 v3（关键词战略研判/阈值图谱/定时预生成）

## 4. 环境隔离与不可违背红线 (Hard Guardrails)
- **分支工作流（强制）**：开发保持在 `dev`；改动通过 PR 合入 `staging` 验证（三层稳定拓扑：`dev` → `staging` → `main`）；**未经用户明确确认严禁合入/直推 `main`**；不得删除 `dev` 或 `staging`。无应用代码变更合并到 `staging`/`main` 时，在提交与 PR 合并提交标题/正文加入 `[skip ci]` 以跳过 GCP Cloud Build。
- **Google Drive 隔离（强制）**：
  - **Staging Drive（默认安全目录）**: `orange-intel-hub-data-staging` (`1j535_FIqoE1I0unCu1wdT-aV7AVD1pu4`)
  - **Production Drive（只读红线，未经授权禁写）**: `orange-intel-hub-data` (`1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF`)
- **零数据库双轨架构**：严禁引入 PostgreSQL/MySQL/SQLite；100% 真实信源 URL 透传（严禁 LLM 伪造 URL）；原子写盘（`.tmp` + `os.replace`）。
- **核心代码定位**：后端 API [`backend/app.py`](../backend/app.py)、归档引擎 [`backend/archive_engine.py`](../backend/archive_engine.py)、云端存储与锁 [`backend/storage_backend.py`](../backend/storage_backend.py)、采集引擎 [`backend/collector.py`](../backend/collector.py)、检索聚类 [`backend/retrieval_cluster.py`](../backend/retrieval_cluster.py)、单页前端 [`frontend/index.html`](../frontend/index.html)、单测 [`tests/test_backend_core.py`](../tests/test_backend_core.py)。

## 5. 秒级恢复与刷新命令 (Quick Commands)
```bash
# 1) 幂等重建/校验运行环境（<0.3s 当依赖未变）
bash scripts/setup_dev_env.sh
# 2) 运行全量后端单测
python3 -m pytest -q tests/test_backend_core.py
# 3) 阶段收尾/PR合并后原子覆写本上下文快照（自动 fetch main/staging/dev）
python3 scripts/update_context_snapshot.py
```
