# Orange Intel Hub — 覆写式上下文快照 (Context Snapshot)

> **Last Overwritten**: `2026-12-30 20:01 UTC` | **Remote Sync**: `local-only` | **Mode**: 覆写式单文件（严禁追加历史日志，新对话 Turn 1 直读本文件即可零噪音接续）

## 1. 当前焦点与待办 (Active Focus)
- **当前阶段**: v2 架构收敛重构 Phase 1–4 已在 dev 分支全量收官（Phase 4 提交 24eed8d）：完成 /assets/css/tokens.css 语义 Design Token（light/dark 双主题 + .viz-canvas-scope，业务视图零裸 Hex）、6 个页面零构建原生 ES Modules 拆解（frontend/ 下全部 37 个 .html/.css/.js 文件均 <= 549L）、/assets/js/core/ 横切底座（api.js CSRF+409、taxonomy-store.js 零硬编码三轴分类、GlobalJobDock 跨页任务托盘移除 drilldown 重复轮询器、workbench-shell.js 契约 5）、Phase 3 存量维度回填与维度透镜平滑重聚类 UI 接线、/assets/{asset_path:path} 防穿越静态路由与 /favicon.ico、全栈 test_arch_guardrails.py 与 Cloud Build 前后端静态门禁；ruff/pyright/node --check/103 项 pytest 全绿且通过本地 6 页面 + 深色主题 + 三档响应式浏览器冒烟
- **下一步**: 等待用户审阅 Phase 1–4 完整改动并确认推送 dev / 发起 dev -> staging PR 进行 Staging Cloud Run 与 Staging Drive 预发联调
- **下一步**: Staging 预发验收通过并获用户明确确认后，再推进 staging -> main 生产发布

## 2. 分支与发布拓扑 (Live Git & Runtime State)
- **本地当前分支**: `dev`（工作区: `3 uncommitted file(s)`）
- **发布同步状态**: `origin/staging` 已全部合入 `origin/main`（0 个未发布提交）；`dev` 领先 `origin/staging` 12 个提交
- **`dev`**: `24eed8d refactor(phase4): modularize frontend with semantic design tokens, cross-page job dock and full ci gates`
- **`origin/staging`**: `dd769e0 Merge pull request from Chaoding1215/dev [skip ci]`
- **`origin/main`**: `3393ecb Merge pull request from Chaoding1215/staging`
- **代码模块拓扑**: backend `78` `.py` | frontend `6` `.html` + `6` `.css` + `25` `.js` | tests `7` `test_*.py`
- **测试与语法**: Backend `available across 7 modules (tests/test_*.py)` | Frontend JS `OK (node --check, 25 ES modules)`
- **Production Cloud Run**: `PR #46 merged to main (3393ecb, 2026-12-24; daily freshness hard gates, metadata date extraction & configurable Gemini Grounding policy on top of PR #44)` | Models: `fast=gemini-4-hydrogen / deep=gemini-4-neon`
- **Search Stack**: `tavily+brave+serpapi (serpapi_enabled=true, monthly_budget=240; daily_grounding=false, interactive_grounding=true)`
- **Production Drive Health**: 66 active cards (36 active_14d + 30 cooling_30d), 268 sources, 0 errors, remediated 2026-12-24 dates/merges/historical archives (analysis_bundle_30d ready=59/66)

### `dev` 领先 `origin/staging` 的提交
- `24eed8d refactor(phase4): modularize frontend with semantic design tokens, cross-page job dock and full ci gates`
- `1814b16 chore(context): refresh context snapshot after phase 3 [skip ci]`
- `cbada95 docs(handoff): record phase3 lessons and refresh context snapshot [skip ci]`
- `e246760 feat(phase3): add zero-refetch dimension backfilling, incremental smooth re-clustering and split test suites`
- `9d406e4 chore(context): refresh context snapshot after phase 2 [skip ci]`
- `4e5263d docs(handoff): record phase2 lessons and refresh context snapshot [skip ci]`
- `70ef427 refactor(phase2): extract cross-cutting backend kernels, 3-axis taxonomy ssot and modular routers`
- `c17c99e chore(context): refresh context snapshot after phase 1 [skip ci]`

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
