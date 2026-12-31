# Orange Intel Hub — 覆写式上下文快照 (Context Snapshot)

> **Last Overwritten**: `2026-12-31 16:05 UTC` | **Remote Sync**: `local-only` | **Mode**: 覆写式单文件（严禁追加历史日志，新对话 Turn 1 直读本文件即可零噪音接续）

## 1. 当前焦点与待办 (Active Focus)
- **当前阶段**: v2 架构收敛重构 Phase 1–4 已通过架构验收（94/100）并完成 dev 分支收尾加固（c9462de：卸除 cloud_job 残余外层长锁并接入 TaskRunner 任务信封、对齐存量维度回填提示字段并补齐 daily_search_enabled 勾选、归一化 config_io 本地配置单轨、升级 node --input-type=module --check 与 HybridArchiveRecall 默认 12 个月裁剪）；全量门禁全绿（ruff 0 / pyright 0 errors 0 warnings / 107/107 pytest）且全库源码 <= 549L
- **下一步**: 将 dev 收尾加固提交（c9462de）通过 PR 合入 staging 并验证 Staging Cloud Build 全绿部署
- **下一步**: 在 Staging Cloud Run（orange-intel-hub-staging + Staging Drive）开展最终人工页面与核心业务流预发验收（看板/展开研判/钻取/二次聚类/维度回填/深色主题/三档响应式）
- **下一步**: Staging 预发验收通过并获用户明确确认后，发起 staging -> main PR 推进生产发布（严禁未经确认直接合入 main 或触碰生产云盘）

### Staging 领先 Main 的核心待发布变更
- PR #47/#48/#49（Staging 09ecc34c，Cloud Build success）：Phase 1–4 v2 架构收敛（分段写锁/批量写入、三轴分类 SSOT、存量维度无损回填与平滑重聚类、零构建 ES Modules + Design Tokens + 跨页 GlobalJobDock）
- Top 3 高杠杆收敛（Pyright 严格 0 警告门禁、清除 4 处路由 BackgroundTasks 请求后写锁、拆解 4 个历史后端巨石并移除全部行数豁免）与非 root Cloud Build 缓存/测试确定性加固
- dev 待合入 staging 收尾加固（c9462de）：cloud_job 卸除 900s–1800s 外层长锁 + TaskRunner 同步信封、维度回填提示字段对齐 + daily_search_enabled 勾选、config_io 本地单轨归一化、Node 18/20/22 模块校验与归档默认近 12 月裁剪

## 2. 分支与发布拓扑 (Live Git & Runtime State)
- **本地当前分支**: `dev`（工作区: `2 uncommitted file(s)`）
- **发布同步状态**: `origin/staging` 领先 `origin/main` 23 个提交（待验收发布）；`dev` 领先 `origin/staging` 2 个提交
- **`dev`**: `c9462de fix(hardening): remove outer cloud_job locks, align reclassify toast keys and unify local config path`
- **`origin/staging`**: `09ecc34 Merge pull request from Chaoding1215/dev`
- **`origin/main`**: `3393ecb Merge pull request from Chaoding1215/staging`
- **代码模块拓扑**: backend `98` `.py` | frontend `6` `.html` + `6` `.css` + `25` `.js` | tests `7` `test_*.py`
- **测试与语法**: Backend `available across 7 modules (tests/test_*.py)` | Frontend JS `OK (node --check, 25 ES modules)`
- **Production Cloud Run**: `PR #46 merged to main (3393ecb, 2026-12-24; daily freshness hard gates, metadata date extraction & configurable Gemini Grounding policy on top of PR #44)` | Models: `fast=gemini-4-hydrogen / deep=gemini-4-neon`
- **Search Stack**: `tavily+brave+serpapi (serpapi_enabled=true, monthly_budget=240; daily_grounding=false, interactive_grounding=true)`
- **Production Drive Health**: 66 active cards (36 active_14d + 30 cooling_30d), 268 sources, 0 errors, remediated 2026-12-24 dates/merges/historical archives (analysis_bundle_30d ready=59/66)

### `origin/staging` 领先 `origin/main` 的提交
- `09ecc34 Merge pull request from Chaoding1215/dev`
- `0cc4733 fix(test): patch prepare_candidate_for_ingest in both daily lanes for deterministic budget guardrail test`
- `82c4957 Merge pull request from Chaoding1215/dev`
- `92b3560 fix(ci): disable ruff workspace cache and use pyright[nodejs] for non-root Cloud Build container`
- `20f4d9d Merge pull request #47 from Chaoding1215/dev`
- `9134f4c chore(context): update snapshot prior to dev->staging merge [skip ci]`
- `b93f09a docs(handoff): refresh context snapshot after top3 arch convergence [skip ci]`
- `e90d5b0 refactor(convergence): split legacy backend monoliths into <=550L modules and remove guardrail exemptions`

### `dev` 领先 `origin/staging` 的提交
- `c9462de fix(hardening): remove outer cloud_job locks, align reclassify toast keys and unify local config path`
- `41c90bd chore(context): record verified staging build success after PR #49 [skip ci]`

## 3. 最近 PR 记录 (Recent PRs)
- #49 [`MERGED` → `staging`] fix(test): make runtime budget guardrail test deterministic across CI CPUs
- #48 [`MERGED` → `staging`] fix(ci): use /tmp caches and pyright[nodejs] for non-root Cloud Build test step
- #47 [`MERGED` → `staging`] feat(v2): Phase 1-4 architecture convergence and Top 3 hardening
- #46 [`MERGED` → `main`] release: 定时任务时效硬拦截与 Gemini Grounding 可配置开关（PR #45）
- #45 [`MERGED` → `staging`] fix(collector,search): 强化定时任务时效硬拦截并将 Gemini Grounding 改为可配置开关 [skip ci]
- #44 [`MERGED` → `main`] release: 优化展开研判对照tab多信源归一共识排版与折叠显示（PR #43）
- #43 [`MERGED` → `staging`] fix(ui): 优化展开研判对照tab多信源归一共识排版与折叠显示 [skip ci]
- #42 [`MERGED` → `main`] release: 历史归档混合回调严格过滤修复与排序翻页功能（PR #41）

## 4. 环境隔离与不可违背红线 (Hard Guardrails)
- **分支工作流（强制）**：开发保持在 `dev`；改动通过 PR 合入 `staging` 验证（三层稳定拓扑：`dev` → `staging` → `main`）；**未经用户明确确认严禁合入/直推 `main`**；不得删除 `dev` 或 `staging`。无应用代码变更合并到 `staging`/`main` 时，在提交与 PR 合并提交标题/正文加入 `[skip ci]` 以跳过 GCP Cloud Build。
- **Google Drive 隔离（强制）**：
  - **Staging Drive（默认安全目录）**: `orange-intel-hub-data-staging` (`1j535_FIqoE1I0unCu1wdT-aV7AVD1pu4`)
  - **Production Drive（只读红线，未经授权禁写）**: `orange-intel-hub-data` (`1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF`)
- **零数据库双轨架构**：严禁引入 PostgreSQL/MySQL/SQLite；100% 真实信源 URL 透传（严禁 LLM 伪造 URL）；原子写盘（`.tmp` + `os.replace`）。
- **核心代码定位**：后端入口 [`backend/app.py`](../backend/app.py) + 路由 `backend/routers/*.py` + 横切内核 `backend/core/*.py` + 存储引擎 `backend/storage/*.py` + 服务 `backend/services/*.py`；前端 Design Tokens [`frontend/css/tokens.css`](../frontend/css/tokens.css) + 原生 ES Modules `frontend/js/{core,dashboard,subpages}/*.js`；全栈分域测试 `tests/test_*.py`。

## 5. 秒级恢复与刷新命令 (Quick Commands)
```bash
# 1) 幂等重建/校验运行环境（<0.3s 当依赖未变）
bash scripts/setup_dev_env.sh
# 2) 运行全套静态门禁与分域单测
.venv/bin/ruff check backend tests scripts && .venv/bin/pyright && .venv/bin/pytest -q tests/
# 3) 阶段收尾/PR合并后原子覆写本上下文快照（自动 fetch main/staging/dev）
python3 scripts/update_context_snapshot.py
```
