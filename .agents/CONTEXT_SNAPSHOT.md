# Orange Intel Hub — 覆写式上下文快照 (Context Snapshot)

> **Last Overwritten**: `2026-12-08 15:09 UTC` | **Mode**: 覆写式单文件（严禁追加历史日志，新对话 Turn 1 直读本文件即可零噪音接续）

## 1. 当前焦点与待办 (Active Focus)
- **当前阶段**: Staging 看板全链路交互提速与长任务非阻塞异步化（PR #17 / #18 / #19）待 Staging 实测验收
- **下一步**: 在 Staging 看板实测验证 PR #17-#19 交互体验（热点新建/保持/取消关注、单卡/批量归档、审计抽屉秒开、非阻塞定向刷新/深度钻取进度条）
- **下一步**: 用户明确确认后再将 staging 合入 main 发布生产版本（禁止未经确认直推 main）

### Staging 领先 Main 的核心待发布变更
- PR #17: 热点区取消关注/保持关注/重新激活提速（乐观更新+局部重绘、Drive写锁保留ID与按路径精准失效+404自愈、/api/dashboard跳过760KB向量下载并并发读、取消关注月度归档异步化）
- PR #18: 设为持续关注与新建热点提速（锁外只读聚类、精准路径失效、历史月度绑定异步化、弹窗主锚点预勾选与局部重绘）
- PR #19: 看板全链路交互提速与长任务非阻塞异步化（单卡/批量手动归档热层快删+后台落盘、审计抽屉两段式秒开+并发读、新增维度局部刷新、多月归档/聚类并发读、左下角非阻塞 Async Job Progress Dock 承接定向刷新/二次聚类/信源深度钻取）

## 2. 分支与发布拓扑 (Live Git & Runtime State)
- **本地当前分支**: `feat/cloud-run-job`（工作区: `5 uncommitted file(s)`）
- **`feat/cloud-run-job`**: `64203e6 perf(ux): fast manual archive, two-stage instant audit drawer, local dimension save & non-blocking async jobs (P0+P1+P2)`
- **`origin/staging`**: `55688e3 Merge pull request #19 from Chaoding1215/feat/cloud-run-job`
- **`origin/main`**: `73a0bde Merge pull request #16 from Chaoding1215/staging`
- **测试与语法**: Backend `32 collected (tests/test_backend_core.py)` | Frontend JS `OK (node --check, 1 script block)`
- **Production Cloud Run**: `orange-intel-hub-00006-rjt (PR #16)` | Models: `fast=gemini-4-hydrogen / deep=gemini-4-neon`
- **Search Stack**: `tavily+brave+serpapi (serpapi_enabled=true, monthly_budget=240)`
- **Production Drive Health**: 50 active cards, 102 unique active URLs, (50, 3072) aligned embeddings, 0 lingering locks (last synced 2026-12-08)

### `origin/staging` 领先 `origin/main` 的提交
- `55688e3 Merge pull request #19 from Chaoding1215/feat/cloud-run-job`
- `64203e6 perf(ux): fast manual archive, two-stage instant audit drawer, local dimension save & non-blocking async jobs (P0+P1+P2)`
- `4aa3211 Merge pull request #18 from Chaoding1215/feat/cloud-run-job`
- `200e9c2 perf(watchlist-create): lock-free auto_cluster, surgical cache invalidation, async monthly linking & local frontend redraw`
- `dd02df1 Merge pull request #17 from Chaoding1215/feat/cloud-run-job`
- `262ae1f perf(watchlist): optimistic UI, surgical Drive cache invalidation, async monthly unlink & parallel dashboard reads`

## 3. 最近 PR 记录 (Recent PRs)
- #19 [`MERGED` → `staging`] perf(ux): 看板全链路交互提速与长任务非阻塞异步化 (P0+P1+P2)
- #18 [`MERGED` → `staging`] perf: 设为持续关注与新建热点卡片响应提速
- #17 [`MERGED` → `staging`] perf: 热点区取消关注及轻交互响应提速 (P0+P1)
- #16 [`MERGED` → `main`] release: promote verified staging build to main (search quality, dedup, drilldown, SerpApi, pagination & tiered archive)
- #15 [`MERGED` → `staging`] chore(prod): auto-bind SERPAPI_API_KEY in cloudbuild.yaml & sync .env.example
- #14 [`MERGED` → `staging`] feat(archive): tiered 7d/30d auto-archive retention (Option B)
- #13 [`MERGED` → `staging`] feat(ui,api): active feed pagination (6/page), daily-refreshed first screen & updated-first filter pinning
- #12 [`MERGED` → `staging`] perf(refresh): scope manual refresh deep re-synthesis to touched events (max 2)

## 4. 环境隔离与不可违背红线 (Hard Guardrails)
- **分支工作流（强制）**：开发保持在 `feat/cloud-run-job`；改动通过 PR 合入 `staging` 验证；**未经用户明确确认严禁合入/直推 `main`**；不得删除 `feat/cloud-run-job` 或 `staging`。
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
# 3) 阶段收尾时原子覆写本上下文快照
python3 scripts/update_context_snapshot.py
```
