# Orange Intel Hub — 覆写式上下文快照 (Context Snapshot)

> **Last Overwritten**: `2026-12-31 16:24 UTC` | **Remote Sync**: `local-only` | **Mode**: 覆写式单文件（严禁追加历史日志，新对话 Turn 1 直读本文件即可零噪音接续）

## 1. 当前焦点与待办 (Active Focus)
- **当前阶段**: v2 架构收敛重构（Phase 1–4 + Top 3 高杠杆收敛 + 架构验收后收尾加固 c9462de）已通过 PR #50（dev->staging [skip ci]）与 PR #51（staging->main b503cce）合入主线，仅在 main 触发生产 Cloud Build（46f471b3）
- **下一步**: 跟踪 main 生产 Cloud Build（46f471b3 / GitHub Check Run 164099798210）全绿部署并确认 /health 200
- **下一步**: 线上抽检生产看板核心页面（实时看板/展开研判/钻取/二次聚类/维度回填/深色主题）与 Cloud Run Jobs 任务信封落盘

## 2. 分支与发布拓扑 (Live Git & Runtime State)
- **本地当前分支**: `dev`（工作区: `1 uncommitted file(s)`）
- **发布同步状态**: `origin/staging` 已全部合入 `origin/main`（0 个未发布提交）
- **`dev`**: `0e313ed chore(context): update snapshot prior to staging and main release [skip ci]`
- **`origin/staging`**: `43a8078 Merge pull request #50 from Chaoding1215/dev [skip ci]`
- **`origin/main`**: `b503cce Merge pull request #51 from Chaoding1215/staging`
- **代码模块拓扑**: backend `98` `.py` | frontend `6` `.html` + `6` `.css` + `25` `.js` | tests `7` `test_*.py`
- **测试与语法**: Backend `available across 7 modules (tests/test_*.py)` | Frontend JS `OK (node --check, 25 ES modules)`
- **Production Cloud Run**: `PR #51 merged to main (b503cce, 2026-12-31; v2 architecture convergence Phase 1-4 + Top 3 hardening + post-acceptance hardening; Cloud Build 46f471b3 triggered)` | Models: `fast=gemini-4-hydrogen / deep=gemini-4-neon`
- **Search Stack**: `tavily+brave+serpapi (serpapi_enabled=true, monthly_budget=240; daily_grounding=false, interactive_grounding=true)`
- **Production Drive Health**: 66 active cards (36 active_14d + 30 cooling_30d), 268 sources, 0 errors, remediated 2026-12-24 dates/merges/historical archives (analysis_bundle_30d ready=59/66)

## 3. 最近 PR 记录 (Recent PRs)
- #51 [`MERGED` → `main`] release(v2): 四阶段架构收敛、Top 3 高杠杆收敛与收尾加固（PR #47–#50）
- #50 [`MERGED` → `staging`] fix(hardening): remove outer cloud_job locks, align reclassify toast keys and unify local config path [skip ci]
- #49 [`MERGED` → `staging`] fix(test): make runtime budget guardrail test deterministic across CI CPUs
- #48 [`MERGED` → `staging`] fix(ci): use /tmp caches and pyright[nodejs] for non-root Cloud Build test step
- #47 [`MERGED` → `staging`] feat(v2): Phase 1-4 architecture convergence and Top 3 hardening
- #46 [`MERGED` → `main`] release: 定时任务时效硬拦截与 Gemini Grounding 可配置开关（PR #45）
- #45 [`MERGED` → `staging`] fix(collector,search): 强化定时任务时效硬拦截并将 Gemini Grounding 改为可配置开关 [skip ci]
- #44 [`MERGED` → `main`] release: 优化展开研判对照tab多信源归一共识排版与折叠显示（PR #43）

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
