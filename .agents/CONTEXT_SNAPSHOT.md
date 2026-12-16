# Orange Intel Hub — 覆写式上下文快照 (Context Snapshot)

> **Last Overwritten**: `2026-12-16 19:25 UTC` | **Remote Sync**: `fetched` | **Mode**: 覆写式单文件（严禁追加历史日志，新对话 Turn 1 直读本文件即可零噪音接续）

## 1. 当前焦点与待办 (Active Focus)
- **当前阶段**: PR #32 已合入 staging 验证：每日批处理全量预生成「新闻 + 对照」双 Tab 与单文件汇总包（analytics/analysis_bundle_30d.json + GET /api/analysis/bundle）、缓存命中零快照 I/O、前端后台静默预取实现双 Tab 0ms 直出、主看板卡片紧凑化（移除卡片内战略意义/未来影响与观点引句框）
- **下一步**: 在 Staging 环境验证 PR #32 部署效果，并运行一次 pregenerate-analysis Job 验证全量双 Tab 汇总包生成与 0ms 秒开体验
- **下一步**: 待用户明确确认后，再将 staging 合入 main 发布生产，并在生产触发一次 pregenerate-analysis 补齐存量活跃卡片汇总包
- **下一步**: 后续独立规划并实现全站样式与配色主题功能模块

### Staging 领先 Main 的核心待发布变更
- PR #32：展开研判 v5 每日批处理双 Tab 全量预生成汇总包 + 0ms 直出 + 主看板卡片紧凑化（待 Staging 验证后经确认再合入 main）

## 2. 分支与发布拓扑 (Live Git & Runtime State)
- **本地当前分支**: `dev`（工作区: `1 uncommitted file(s)`）
- **发布同步状态**: `origin/staging` 领先 `origin/main` 4 个提交（待验收发布）
- **`dev`**: `7bbffd8 feat(analysis,ui): pregenerate dual-tab analysis bundle in daily batch & compact dashboard cards`
- **`origin/staging`**: `f54d476 Merge pull request #32 from Chaoding1215/dev`
- **`origin/main`**: `3529f59 Merge pull request #31 from Chaoding1215/staging`
- **测试与语法**: Backend `36 collected (tests/test_backend_core.py)` | Frontend JS `OK (node --check, 2 script block)`
- **Production Cloud Run**: `Milestone v4 / PR #31 merged to main (3529f59, 2026-12-11; includes PR #26–#30)` | Models: `fast=gemini-4-hydrogen / deep=gemini-4-neon`
- **Search Stack**: `tavily+brave+serpapi (serpapi_enabled=true, monthly_budget=240)`
- **Production Drive Health**: 50 active cards, 102 unique active URLs, (50, 3072) aligned embeddings, 0 lingering locks (last synced 2026-12-08)

### `origin/staging` 领先 `origin/main` 的提交
- `f54d476 Merge pull request #32 from Chaoding1215/dev`
- `7bbffd8 feat(analysis,ui): pregenerate dual-tab analysis bundle in daily batch & compact dashboard cards`
- `6d8ae1f chore(context): update snapshot after releasing milestone v4 (PR #31) to main [skip ci]`
- `6b8a005 chore(context): update snapshot after merging PR #30 to staging [skip ci]`

## 3. 最近 PR 记录 (Recent PRs)
- #32 [`MERGED` → `staging`] feat(analysis,ui): 每日批处理双 Tab 全量预生成汇总包、展开研判 0ms 直出及主看板卡片紧凑化
- #31 [`MERGED` → `main`] release(v4): 展开研判 v4（内容自适应篇幅/官方观点引句/对照标签/纯净版卡片与一键高清截图分享）
- #30 [`MERGED` → `staging`] feat(analysis): 纯净版卡片分享弹窗新增「📸 截图分享」一键生成高清内存剪贴板截图
- #29 [`MERGED` → `staging`] feat(analysis): 展开研判 v4（内容自适应篇幅/官方观点引句/对照标签/纯净版卡片分享弹窗）
- #28 [`MERGED` → `main`] release: 定时刷新按日置顶、5大功能独立页、同Tab秒回与展开研判 v3 生产发布
- #27 [`MERGED` → `staging`] feat(analysis,nav): 同 Tab 跳转、看板秒回与展开研判 v3（关键词战略研判/阈值图谱/定时预生成）
- #26 [`MERGED` → `staging`] feat(ui,api): 定时刷新次日轮换与未读补位、5大功能独立页解耦及展开研判双模式重构
- #25 [`MERGED` → `main`] chore(workflow): 同步 dev 分支规范、AGENTS.md 与环境/快照脚本到 main [skip ci]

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
