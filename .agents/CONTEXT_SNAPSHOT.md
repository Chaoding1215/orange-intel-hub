# Orange Intel Hub — 覆写式上下文快照 (Context Snapshot)

> **Last Overwritten**: `2026-12-10 19:35 UTC` | **Remote Sync**: `fetched` | **Mode**: 覆写式单文件（严禁追加历史日志，新对话 Turn 1 直读本文件即可零噪音接续）

## 1. 当前焦点与待办 (Active Focus)
- **当前阶段**: PR #27 已合入 staging（同 Tab 跳转、全 5 个独立子页 BFCache/sessionStorage 秒回看板、展开研判 v3 关键词短语战略研判/阈值图谱模式/去除超集翻译/详细页隐藏战略研判、每日定时任务新闻要点预生成）；待在 Staging Cloud Run 验证后由用户确认再合入 main
- **下一步**: 在 Staging 环境验证 PR #26 + PR #27（同 Tab 跳转与看板秒回、新闻关键词短语战略研判、详细页 1/2-3/>=4 源三档对照与图谱、定时任务 news_pregen 缓存命中）
- **下一步**: 确认 DETAIL_GRAPH_MIN_SOURCES 默认阈值 4 是否符合预期（如需严格 >5 可设为 6）
- **下一步**: 验证通过并获用户明确确认后，将 staging 合入 main 发布生产
- **下一步**: 后续独立规划并实现全站样式与配色主题功能模块

### Staging 领先 Main 的核心待发布变更
- PR #26：定时刷新置顶按日保持（次日已读替换、无新刷新保持不变、未读仅在当日刷新不足6张时补位）+ 5 大核心功能迁至独立 HTML 页面与统一标准配色
- PR #27：全 5 个独立子页统一同 Tab 跳转、消除展开研判「未找到情报」闪现、BFCache + sessionStorage 看板秒回与原位状态恢复
- PR #27：展开研判 v3（新闻页底部战略研判改为关键词短语胶囊；详细页放弃超集翻译且隐藏战略研判，按信源数自动切换 >=4 源图谱 / 2-3 源精简对照 / 1 源事实拆解，支持 DETAIL_GRAPH_MIN_SOURCES 配置；每日定时任务 STEP 3.8 与 --task pregenerate-news 预生成新闻要点缓存）

## 2. 分支与发布拓扑 (Live Git & Runtime State)
- **本地当前分支**: `dev`（工作区: `1 uncommitted file(s)`）
- **发布同步状态**: `origin/staging` 领先 `origin/main` 5 个提交（待验收发布）
- **`dev`**: `c8feb5e feat(analysis,nav): same-tab navigation, instant dashboard return, v3 analysis & daily news pre-generation`
- **`origin/staging`**: `84ba5a3 Merge pull request #27 from Chaoding1215/dev`
- **`origin/main`**: `6d8d253 Merge pull request #25 from Chaoding1215/staging [skip ci]`
- **测试与语法**: Backend `36 collected (tests/test_backend_core.py)` | Frontend JS `OK (node --check, 2 script block)`
- **Production Cloud Run**: `PR #21 merged to main (adfb6ab, 2026-12-08 15:30 UTC; prev: orange-intel-hub-00006-rjt)` | Models: `fast=gemini-4-hydrogen / deep=gemini-4-neon`
- **Search Stack**: `tavily+brave+serpapi (serpapi_enabled=true, monthly_budget=240)`
- **Production Drive Health**: 50 active cards, 102 unique active URLs, (50, 3072) aligned embeddings, 0 lingering locks (last synced 2026-12-08)

### `origin/staging` 领先 `origin/main` 的提交
- `84ba5a3 Merge pull request #27 from Chaoding1215/dev`
- `c8feb5e feat(analysis,nav): same-tab navigation, instant dashboard return, v3 analysis & daily news pre-generation`
- `3c430cc chore(context): update context snapshot after merging PR #26 into staging [skip ci]`
- `cf769a0 Merge pull request #26 from Chaoding1215/dev`
- `ad93e41 feat(frontend,backend): day-scoped daily refresh pinning, standalone feature pages & adaptive analysis view`

## 3. 最近 PR 记录 (Recent PRs)
- #27 [`MERGED` → `staging`] feat(analysis,nav): 同 Tab 跳转、看板秒回与展开研判 v3（关键词战略研判/阈值图谱/定时预生成）
- #26 [`MERGED` → `staging`] feat(ui,api): 定时刷新次日轮换与未读补位、5大功能独立页解耦及展开研判双模式重构
- #25 [`MERGED` → `main`] chore(workflow): 同步 dev 分支规范、AGENTS.md 与环境/快照脚本到 main [skip ci]
- #24 [`MERGED` → `staging`] chore(workflow): 切换长期开发分支至 dev 并同步 AGENTS.md 与环境/快照脚本 [skip ci]
- #23 [`MERGED` → `main`] chore(context): 同步上下文快照与远端分支拉取加固到 main [skip ci]
- #22 [`MERGED` → `staging`] chore(context): 同步 PR #21 后上下文快照并加固远端分支拉取 [skip ci]
- #21 [`MERGED` → `main`] release: promote verified staging to main (UX latency P0-P2, async jobs & env/context snapshot)
- #20 [`MERGED` → `staging`] chore(env,context): 仓库级幂等环境重建脚本与覆写式上下文快照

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
