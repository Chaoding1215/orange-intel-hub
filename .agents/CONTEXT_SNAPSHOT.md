# Orange Intel Hub — 覆写式上下文快照 (Context Snapshot)

> **Last Overwritten**: `2026-12-21 16:38 UTC` | **Remote Sync**: `fetched` | **Mode**: 覆写式单文件（严禁追加历史日志，新对话 Turn 1 直读本文件即可零噪音接续）

## 1. 当前焦点与待办 (Active Focus)
- **当前阶段**: PR #44 已合入 main 触发生产构建（674583e；PR #43 已以 [skip ci] 同步至 staging 7e3957d，dev 4d390e4）：优化「展开研判 → 对照」Tab「相同点 · 多信源归一共识」排版，将条目改为纵向堆叠（正文全宽显示不被挤压）并在下方提供轻量可折叠印证信源栏（超过 4 源默认展示前 3 源 + 「+N 源 ▾」原位展开/收起，超长信源名省略号截断与悬停预览）
- **下一步**: 确认生产 Cloud Build 自动构建（main 674583e）与 Cloud Run Service 更新成功，并在生产环境验证多信源归一共识排版与折叠交互
- **下一步**: 观察下一轮每日定时批处理日志中的 optimization_stats（噪音过滤数、陈旧/重复拦截数、实际费用降幅）
- **下一步**: 后续独立规划并实现全站样式与配色主题功能模块

## 2. 分支与发布拓扑 (Live Git & Runtime State)
- **本地当前分支**: `dev`（工作区: `1 uncommitted file(s)`）
- **发布同步状态**: `origin/staging` 已全部合入 `origin/main`（0 个未发布提交）
- **`dev`**: `4d390e4 fix(ui): 优化展开研判对照tab多信源归一共识排版与折叠显示`
- **`origin/staging`**: `7e3957d Merge pull request #43 from Chaoding1215/dev [skip ci]`
- **`origin/main`**: `674583e Merge pull request #44 from Chaoding1215/staging`
- **测试与语法**: Backend `45 collected (tests/test_backend_core.py)` | Frontend JS `OK (node --check, 2 script block)`
- **Production Cloud Run**: `PR #44 merged to main (674583e, 2026-12-21; analysis compare tab consensus vertical layout & collapsible confirming-source bar on top of PR #42)` | Models: `fast=gemini-4-hydrogen / deep=gemini-4-neon`
- **Search Stack**: `tavily+brave+serpapi (serpapi_enabled=true, monthly_budget=240)`
- **Production Drive Health**: 52 active cards (48 active_14d + 4 cooling_30d), 0 errors, last daily run 2026-12-16T07:47:19Z

## 3. 最近 PR 记录 (Recent PRs)
- #44 [`MERGED` → `main`] release: 优化展开研判对照tab多信源归一共识排版与折叠显示（PR #43）
- #43 [`MERGED` → `staging`] fix(ui): 优化展开研判对照tab多信源归一共识排版与折叠显示 [skip ci]
- #42 [`MERGED` → `main`] release: 历史归档混合回调严格过滤修复与排序翻页功能（PR #41）
- #41 [`MERGED` → `staging`] fix(archive): 严格修复历史归档混合回调过滤并新增排序与翻页功能 [skip ci]
- #40 [`MERGED` → `main`] fix(ci): 修复 Cloud Build step 1 无 node 环境下单测失败并重新触发生产构建（PR #39）
- #39 [`MERGED` → `staging`] fix(ci): guard optional node probe in backend tests for Cloud Build [skip ci]
- #38 [`MERGED` → `main`] release: 定时任务降本与余弦噪音过滤、合并防膨胀及首屏焦点与日期跨度优化（PR #37）
- #37 [`MERGED` → `staging`] feat(daily,ui): 定时任务降本与余弦噪音过滤、合并防膨胀及首屏焦点优化 [skip ci]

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
