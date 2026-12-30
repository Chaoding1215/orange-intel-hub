# Orange Intel Hub — 覆写式上下文快照 (Context Snapshot)

> **Last Overwritten**: `2026-12-30 18:58 UTC` | **Remote Sync**: `local-only` | **Mode**: 覆写式单文件（严禁追加历史日志，新对话 Turn 1 直读本文件即可零噪音接续）

## 1. 当前焦点与待办 (Active Focus)
- **当前阶段**: v2 架构收敛重构 Phase 3 已在 dev 分支验收提交（e246760）：完成零重抓两阶段存量维度回填（backend/archive/dimension_retagger.py + POST /api/dimensions/reclassify 与 /async TaskRunner + ArchiveBatchWriter 单次原子写回 events.jsonl & active_30d.json + event_analysis 排序 dimensions 指纹联动）、平滑增量重聚类（backend/archive/clustering.py + cluster_helpers.py + 瘦身 retrieval_cluster.py 224L：锁外计算、analytics_budget 短锁、稳态簇 Jaccard>=0.90 零 LLM 复用与防降级覆写、内存 dimension_lens_alpha 融合且原始 embeddings.parquet SHA256 不变）、预算样本数统一接入 EventContextLoader 与 dimension_reclassify 精算门控，并将 6,144L tests/test_backend_core.py 按域拆分为 tests/conftest.py + 7 个清晰测试模块（含 test_arch_guardrails.py 机械守卫）；所有新建/重构后端模块 <=533L，ruff/pyright/node --check/pytest 全量 98/98 全绿
- **下一步**: 在新会话的 dev 分支执行 Phase 4 前端工程收官（/assets/css/tokens.css 语义 Design Token 清零硬编码 Hex、/assets/js/core/ WorkbenchShell & GlobalJobDock 跨页任务托盘、巨型 HTML 拆解为原生 ES Modules、自定义维度回填与维度透镜重聚类 UI 开关、以及 Cloud Build 全套前后端静态门禁）
- **下一步**: Phase 4 验收提交后可按需执行一次只读 arch-check 全站体检，随后经 dev -> staging 预发验证，获用户明确确认再合入 main

## 2. 分支与发布拓扑 (Live Git & Runtime State)
- **本地当前分支**: `dev`（工作区: `2 uncommitted file(s)`）
- **发布同步状态**: `origin/staging` 已全部合入 `origin/main`（0 个未发布提交）；`dev` 领先 `origin/staging` 9 个提交
- **`dev`**: `e246760 feat(phase3): add zero-refetch dimension backfilling, incremental smooth re-clustering and split test suites`
- **`origin/staging`**: `dd769e0 Merge pull request from Chaoding1215/dev [skip ci]`
- **`origin/main`**: `3393ecb Merge pull request from Chaoding1215/staging`
- **测试与语法**: Backend `collection unavailable` | Frontend JS `OK (node --check, 2 script block)`
- **Production Cloud Run**: `PR #46 merged to main (3393ecb, 2026-12-24; daily freshness hard gates, metadata date extraction & configurable Gemini Grounding policy on top of PR #44)` | Models: `fast=gemini-4-hydrogen / deep=gemini-4-neon`
- **Search Stack**: `tavily+brave+serpapi (serpapi_enabled=true, monthly_budget=240; daily_grounding=false, interactive_grounding=true)`
- **Production Drive Health**: 66 active cards (36 active_14d + 30 cooling_30d), 268 sources, 0 errors, remediated 2026-12-24 dates/merges/historical archives (analysis_bundle_30d ready=59/66)

### `dev` 领先 `origin/staging` 的提交
- `e246760 feat(phase3): add zero-refetch dimension backfilling, incremental smooth re-clustering and split test suites`
- `9d406e4 chore(context): refresh context snapshot after phase 2 [skip ci]`
- `4e5263d docs(handoff): record phase2 lessons and refresh context snapshot [skip ci]`
- `70ef427 refactor(phase2): extract cross-cutting backend kernels, 3-axis taxonomy ssot and modular routers`
- `c17c99e chore(context): refresh context snapshot after phase 1 [skip ci]`
- `2727fc8 chore(phase1): update lessons and context snapshot [skip ci]`
- `276e901 refactor(phase1): harden storage segmented locks, batch writer, security guards and static gates`
- `bdc42da chore: bootstrap v2 refactor blueprint and plan b+ guardrails [skip ci]`

## 3. 最近 PR 记录 (Recent PRs)
- #46 [`MERGED` → `main`] release: 定时任务时效硬拦截与 Gemini Grounding 可配置开关（PR #45）
- #45 [`MERGED` → `staging`] fix(collector,search): 强化定时任务时效硬拦截并将 Gemini Grounding 改为可配置开关 [skip ci]
- #44 [`MERGED` → `main`] release: 优化展开研判对照tab多信源归一共识排版与折叠显示（PR #43）
- #43 [`MERGED` → `staging`] fix(ui): 优化展开研判对照tab多信源归一共识排版与折叠显示 [skip ci]
- #42 [`MERGED` → `main`] release: 历史归档混合回调严格过滤修复与排序翻页功能（PR #41）
- #41 [`MERGED` → `staging`] fix(archive): 严格修复历史归档混合回调过滤并新增排序与翻页功能 [skip ci]
- #40 [`MERGED` → `main`] fix(ci): 修复 Cloud Build step 1 无 node 环境下单测失败并重新触发生产构建（PR #39）
- #39 [`MERGED` → `staging`] fix(ci): guard optional node probe in backend tests for Cloud Build [skip ci]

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
