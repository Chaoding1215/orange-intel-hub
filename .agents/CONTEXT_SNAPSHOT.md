# Orange Intel Hub — 覆写式上下文快照 (Context Snapshot)

> **Last Overwritten**: `2026-12-08 17:25 UTC` | **Remote Sync**: `fetched` | **Mode**: 覆写式单文件（严禁追加历史日志，新对话 Turn 1 直读本文件即可零噪音接续）

## 1. 当前焦点与待办 (Active Focus)
- **当前阶段**: PR #21 已将 staging（PR #17–#20：看板全链路交互提速、非阻塞异步任务进度条与环境/快照体系）正式合入 main 发布；当前 main 与 staging 已同步，待开展下一阶段需求
- **下一步**: 确认生产环境 Cloud Run 最新部署（PR #21 / adfb6ab）运行正常
- **下一步**: 保持开发分支在 dev（dev → staging → main），等待下一阶段功能开发或优化任务

## 2. 分支与发布拓扑 (Live Git & Runtime State)
- **本地当前分支**: `dev`（工作区: `4 uncommitted file(s)`）
- **发布同步状态**: `origin/staging` 已全部合入 `origin/main`（0 个未发布提交）；`dev` 领先 `origin/staging` 2 个提交
- **`dev`**: `8f0e557 chore(rules): add always-on AGENTS.md for automatic Turn-1 context alignment [skip ci]`
- **`origin/staging`**: `14b354a Merge pull request #22 from Chaoding1215/feat/cloud-run-job [skip ci]`
- **`origin/main`**: `048a2c2 Merge pull request #23 from Chaoding1215/staging [skip ci]`
- **测试与语法**: Backend `32 collected (tests/test_backend_core.py)` | Frontend JS `OK (node --check, 1 script block)`
- **Production Cloud Run**: `PR #21 merged to main (adfb6ab, 2026-12-08 15:30 UTC; prev: orange-intel-hub-00006-rjt)` | Models: `fast=gemini-4-hydrogen / deep=gemini-4-neon`
- **Search Stack**: `tavily+brave+serpapi (serpapi_enabled=true, monthly_budget=240)`
- **Production Drive Health**: 50 active cards, 102 unique active URLs, (50, 3072) aligned embeddings, 0 lingering locks (last synced 2026-12-08)

### `dev` 领先 `origin/staging` 的提交
- `8f0e557 chore(rules): add always-on AGENTS.md for automatic Turn-1 context alignment [skip ci]`
- `1a20ddb chore(env,context): hydrate remote branch refs in setup_dev_env & refresh snapshot [skip ci]`

## 3. 最近 PR 记录 (Recent PRs)
- #23 [`MERGED` → `main`] chore(context): 同步上下文快照与远端分支拉取加固到 main [skip ci]
- #22 [`MERGED` → `staging`] chore(context): 同步 PR #21 后上下文快照并加固远端分支拉取 [skip ci]
- #21 [`MERGED` → `main`] release: promote verified staging to main (UX latency P0-P2, async jobs & env/context snapshot)
- #20 [`MERGED` → `staging`] chore(env,context): 仓库级幂等环境重建脚本与覆写式上下文快照
- #19 [`MERGED` → `staging`] perf(ux): 看板全链路交互提速与长任务非阻塞异步化 (P0+P1+P2)
- #18 [`MERGED` → `staging`] perf: 设为持续关注与新建热点卡片响应提速
- #17 [`MERGED` → `staging`] perf: 热点区取消关注及轻交互响应提速 (P0+P1)
- #16 [`MERGED` → `main`] release: promote verified staging build to main (search quality, dedup, drilldown, SerpApi, pagination & tiered archive)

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
