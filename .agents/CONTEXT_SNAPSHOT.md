# Orange Intel Hub — 覆写式上下文快照 (Context Snapshot)

> **Last Overwritten**: `2026-12-11 10:50 UTC` | **Remote Sync**: `fetched` | **Mode**: 覆写式单文件（严禁追加历史日志，新对话 Turn 1 直读本文件即可零噪音接续）

## 1. 当前焦点与待办 (Active Focus)
- **当前阶段**: PR #29 + PR #30 已合入 staging（展开研判 v4：新闻取消一屏与要点数量上限、Title 下改为官方/媒体原语种一句话观点引用、详细更名对照、导出简报改造为纯净版卡片分享弹窗并支持原生 2× Canvas 内存剪贴板一键截图分享）；待在 Staging Cloud Run 验证后由用户确认再合入 main
- **下一步**: 在 Staging 环境验证 PR #29 + PR #30（展开研判新闻自由篇幅、标题下观点引句、对照标签、纯净版卡片分享弹窗与 📸 截图分享直接粘贴效果）
- **下一步**: 验证通过并获用户明确确认后，将 staging 合入 main 发布生产
- **下一步**: 后续独立规划并实现全站样式与配色主题功能模块

### Staging 领先 Main 的核心待发布变更
- PR #29：展开研判 v4 — 新闻选项按实际内容动态决定长度与要点数量（移除一屏 520 字和 4-7 条限制），保持短语结论 + 展开描述结构
- PR #29：Title 下方英文描述改为官方/媒体原始观点一句话引用（<Quote> – <Source>）
- PR #29：「详细」选项更名为「对照」；「导出简报」改造为「卡片分享」纯净版弹窗（隐藏按钮/Tag/系统注释，底部附发布时间、出处与主源链接）
- PR #30：卡片分享弹窗新增「📸 截图分享」按钮，基于原生 Canvas 2D 2× Retina 渲染并直接通过 ClipboardItem 写入系统内存剪贴板（支持 Chrome/Edge/Safari，无权限时自动降级下载 PNG）

## 2. 分支与发布拓扑 (Live Git & Runtime State)
- **本地当前分支**: `dev`（工作区: `1 uncommitted file(s)`）
- **发布同步状态**: `origin/staging` 领先 `origin/main` 7 个提交（待验收发布）
- **`dev`**: `89b5531 feat(analysis): add native 2x Retina Canvas screenshot-to-clipboard button in pure share card modal`
- **`origin/staging`**: `7bd2cdd Merge pull request #30 from Chaoding1215/dev`
- **`origin/main`**: `4718167 Merge pull request #28 from Chaoding1215/staging`
- **测试与语法**: Backend `36 collected (tests/test_backend_core.py)` | Frontend JS `OK (node --check, 2 script block)`
- **Production Cloud Run**: `PR #28 merged to main (4718167, 2026-12-10; includes PR #26 + PR #27)` | Models: `fast=gemini-4-hydrogen / deep=gemini-4-neon`
- **Search Stack**: `tavily+brave+serpapi (serpapi_enabled=true, monthly_budget=240)`
- **Production Drive Health**: 50 active cards, 102 unique active URLs, (50, 3072) aligned embeddings, 0 lingering locks (last synced 2026-12-08)

### `origin/staging` 领先 `origin/main` 的提交
- `7bd2cdd Merge pull request #30 from Chaoding1215/dev`
- `89b5531 feat(analysis): add native 2x Retina Canvas screenshot-to-clipboard button in pure share card modal`
- `d29064a chore(context): update snapshot after merging PR #29 to staging [skip ci]`
- `cc24e1a Merge pull request #29 from Chaoding1215/dev`
- `ea10af7 feat(analysis): content-driven news length, attributed source quote, 对照 tab & pure share card modal`
- `e7552e2 chore(context): update snapshot after releasing PR #28 to main [skip ci]`
- `10a611b chore(context): update snapshot after merging PR #27 to staging [skip ci]`

## 3. 最近 PR 记录 (Recent PRs)
- #30 [`MERGED` → `staging`] feat(analysis): 纯净版卡片分享弹窗新增「📸 截图分享」一键生成高清内存剪贴板截图
- #29 [`MERGED` → `staging`] feat(analysis): 展开研判 v4（内容自适应篇幅/官方观点引句/对照标签/纯净版卡片分享弹窗）
- #28 [`MERGED` → `main`] release: 定时刷新按日置顶、5大功能独立页、同Tab秒回与展开研判 v3 生产发布
- #27 [`MERGED` → `staging`] feat(analysis,nav): 同 Tab 跳转、看板秒回与展开研判 v3（关键词战略研判/阈值图谱/定时预生成）
- #26 [`MERGED` → `staging`] feat(ui,api): 定时刷新次日轮换与未读补位、5大功能独立页解耦及展开研判双模式重构
- #25 [`MERGED` → `main`] chore(workflow): 同步 dev 分支规范、AGENTS.md 与环境/快照脚本到 main [skip ci]
- #24 [`MERGED` → `staging`] chore(workflow): 切换长期开发分支至 dev 并同步 AGENTS.md 与环境/快照脚本 [skip ci]
- #23 [`MERGED` → `main`] chore(context): 同步上下文快照与远端分支拉取加固到 main [skip ci]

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
