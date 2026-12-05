# Antigravity 2.0 端到端部署提示词手册

在 Antigravity 2.0 中打开本 `orange-intel-hub` 文件夹后，请严格按 **Prompt 1 -> Prompt 2 -> Prompt 3** 的顺序依次执行。

---

## Prompt 1：构建后端引擎、双轨文件归档、DuckDB 回调与二次聚类

```text
请先读取 `.agents/skills/orange-intel-ops/SKILL.md` 以及 `config/` 下的所有配置文件（`orange_taxonomy.json`、`dimensions.json`、`watchlist.json`），严格按照技能规范，一次性构建整个本地零数据库后端系统（Python 3.11+）。

请完成以下 6 个核心模块，确保全部为真实可运行代码（严禁写占位符或假逻辑）：

1. `backend/llm_search_client.py`：
   - 基于 `google-genai` SDK 封装 LLM 结构化 JSON 输出（使用 `.env` 中的 `GEMINI_MODEL_FAST` / `GEMINI_MODEL_DEEP`）。
   - 封装实时联网检索能力：若 `.env` 配置了 `TAVILY_API_KEY` 则优先用 Tavily 获取原始 URL+正文片段；若未配置，则自动使用 Gemini 原生 `google_search` Grounding 工具提取真实带来源链接的检索结果（严格返回 grounding metadata 中的原始 URL，禁止模型手写链接）。
   - 封装 Embedding 生成：支持 `EMBEDDING_PROVIDER=gemini`（`text-embedding-004`）和 `ollama`（`bge-m3`）一键切换，返回标准化 `np.ndarray`。

2. `backend/archive_engine.py`：
   - 实现双轨文件归档与冷热滑动窗口：
     - 写入事件时同步：(a) 追加至 `data/archive/YYYY/YYYY-MM/events.jsonl`；(b) 追加向量至 `data/archive/YYYY/YYYY-MM/embeddings.parquet`；(c) 生成带完整 YAML Frontmatter 的 Markdown 文件至 `data/archive/YYYY/YYYY-MM/<BU>/<YYYY-MM-DD>_<slug>.md`；(d) 将原始网页正文清洗后存入 `data/snapshots/YYYY-MM/<hash>_<source>.md`。
     - 实现两级去重：URL 规范化哈希精确去重（读写 `data/feed/url_dedup_index.json`）+ 近 30 天向量余弦相似度（> `DEDUP_SIMILARITY_THRESHOLD`）同事件合并（将新信源追加进原事件 `sources` 并重写对应记录）。
     - 实现 `rebuild_active_feed()`：扫描最近两个月 `events.jsonl`，筛出 30 天内事件，按 0-14 天打标 `ACTIVE`、15-30 天打标 `COOLING`，原子写入 `data/feed/active_30d.json` 与 `data/feed/embeddings_30d.npy`。

3. `backend/collector.py`：
   - 支持命令行运行 `python backend/collector.py --mode daily [--bu ALL]`。
   - 断电/休眠漏跑自愈：读取 `data/feed/state.json` 的 `last_run_at`，自动计算漏跑窗口（最长回溯 72 小时）。
   - 热点优先执行流程：
     - Step 1：优先针对 `config/watchlist.json` 中所有 `status != ARCHIVED` 的热点执行定向联网检索。若发现新进展，写入事件并标记 `watchlist_id`、更新该热点 `last_updated_date` 与 `observation_due_date = today + 7d`、置为 `ACTIVE`；若无更新，检查 `today > observation_due_date`，超期则置为 `EXPIRED_PENDING_ARCHIVE`（绝不自动归档）。
     - Step 2：抓取 `orange_taxonomy.json` 中 5 大板块的 RSS 种子与多语种联网增量搜索，使用 `trafilatura` 提取正文并存快照，调用 LLM 完成术语归一化、中文 3 要点摘要、5 维度+自定义维度打标、重要度 1-5 星评分与原文引句提取。
     - Step 3：全部单线程安全落盘并刷新 `active_30d.json` 与 `state.json`。

4. `backend/retrieval_cluster.py`：
   - 混合回调：使用嵌入式 `duckdb` 直接查询 `data/archive/*/*/events.jsonl`（支持按 BU、维度、信源渠道、起止日期、关键词过滤），当提供语义查询词时结合对应月份 `embeddings.parquet` 计算余弦相似度进行重排，并返回执行的 DuckDB SQL 语句供前端展示。
   - 二次聚类：支持命令行 `python backend/retrieval_cluster.py --mode monthly --months 3` 及 API 调用。合并指定月份 `embeddings.parquet`，当样本数 >= 8 时执行 `UMAP(n_components=2)` 降维 + `HDBSCAN` 聚类（样本不足时自动回退为 KMeans/余弦分组避免报错），调用 LLM 为每个专题簇生成名称、跨板块演进洞察与下月跟踪指标，结果落盘至 `data/analytics/clusters_latest.json` 及 `data/analytics/reports/<YYYY-MM>_evolution_report.md`。

5. `backend/app.py` 与 `run.py`：
   - FastAPI 托管 `frontend/index.html` 在根路径 `/`，并暴露完整 REST API：
     - `GET /api/dashboard`（返回 active_30d、dimensions、watchlist、state、最新聚类摘要）
     - `POST /api/refresh`（触发增量刷新并返回本次热点命中明细与新增事件数）
     - `GET /api/events/{event_id}/markdown`（返回对应归档 MD 源码与快照文本）
     - `POST /api/watchlist` / `PATCH /api/watchlist/{id}/extend`（观察期延后 7 天并召回首屏）/ `POST /api/watchlist/{id}/archive`（仅手动确认归档）/ `POST /api/watchlist/{id}/reactivate`
     - `POST /api/dimensions/analyze`（真实结合 `dimensions.json` 与近 30 天事件样本调用 Embedding + LLM 计算交叉重叠率、重叠样本及边界改写建议）& `POST /api/dimensions`
     - `POST /api/private-source/inspect`（接收上传的 `.txt/.md/.json` 或粘贴文本，拆分条目并串行执行：本地库查重 + 联网检索复核 + 冲突点并列对比）& `POST /api/private-source/commit`（按用户逐条裁决结果入库 `PRIVATE_LOCAL`）
     - `POST /api/archive/query`（DuckDB + 语义混合回调）& `POST /api/archive/export-brief`（将勾选的事件合成 Markdown 专题简报）
     - `POST /api/analytics/cluster`（触发二次聚类并返回最新气泡图坐标与专题洞察）
   - `run.py` 启动 Uvicorn 并在 1.5 秒后自动打开默认浏览器访问 `http://127.0.0.1:8765`。

完成后，请在终端自动执行一次语法检查与 `pytest` 核心单元测试（验证双轨落盘、原子写入、Watchlist 延期/沉底状态机、DuckDB 回调和聚类回退逻辑）。
```

---

## Prompt 2：生成全功能单文件静态前端并完成内置浏览器端到端联调

```text
请创建 `frontend/index.html`（单文件、零构建、清爽专业的情报指挥台深色顶栏 + 高密度白底卡片风格，不依赖繁重构建链，SVG/原生 JS 绘制 UMAP 交互气泡图与热力矩阵），完整对接 `backend/app.py` 的所有真实接口，并严格满足以下交互细节：

1. 顶部指挥栏：
   - 展示系统最后刷新时间、4 张可点击快捷筛选的 KPI 卡、高优预警跑马灯。
   - 操作按钮：`🔄 刷新看板 & 重点检索`（实时展示进度状态）、`+ 设置关注热点`、`+ 自定义维度`、`📤 上传私有信源`。

2. 持续关注热点专区（水平滑动窗口）：
   - 严格物理划分为左侧 `首屏监控区（min-width: 100%）` 和右侧橙色虚线隔离的 `末端到期沉底区`；已超过 7 天到期且未延期的热点严禁在首屏呈现，顶部用徽章提示「末端到期沉底: N 项 →」，点击或左右滚动可查看。
   - 热点卡片支持 `🔄 继续保持关注 (+7天)`（调用 `PATCH /api/watchlist/{id}/extend`，到期热点延期一周后立刻召回首屏并绿色高亮脉冲）以及 `✅ 手动确认归档`（必须弹出二次确认框后才调用归档接口）。
   - 实时情报流中任意卡片支持一键 `📌 设为持续关注`。

3. 自定义内容维度弹窗：
   - 输入维度名称、代码、说明与关键词，点击「提交前分析主题交叉重叠率」调用 `/api/dimensions/analyze`；展示重叠率仪表、各既有维度重叠明细、历史样本和边界改写建议；支持「一键采纳建议并重测」和确认保存，保存后实时更新左侧筛选栏与聚类热力矩阵。

4. 本地私有信息上传审查台弹窗：
   - 支持拖拽/选择本地 `.txt/.md/.json` 文件或直接粘贴文本，点击「执行入库前全面检查」调用 `/api/private-source/inspect`；三步状态指示（本地去重 -> 联网复核 -> 冲突研判）；对每条结果清晰标出「重复建议剔除」「存在明显冲突（左右并排展示本地表述 vs 联网权威信源及真实链接）」「验证通过/独家信息」，让用户逐条选择放行、标为内部待核实或放弃后提交入库。

5. 三大主视图无缝切换：
   - `实时情报看板`（6大板块 Tab + 左侧多维筛选 + 卡片流 + 右侧信源审计与 YAML/Markdown 快照抽屉）。
   - `历史归档回调`（DuckDB 条件筛选 + 语义搜索 + 实时回显 SQL + 时间轴/表格切换 + 已归档热点恢复 + 勾选多条一键导出 Markdown 简报）。
   - `二次聚类分析`（点击「重新运行二次聚类」调用 `/api/analytics/cluster`，渲染 UMAP 交互气泡图、点击联动右侧演进时间轴、板块×维度热力矩阵与高频实体排行）。

构建完成后，请运行 `python run.py`（若未填 `.env` 请先用 mock seed 数据或提示我填写 `.env`），使用内置浏览器打开 `http://127.0.0.1:8765`，逐一点击测试热点滑动窗口、自定义维度测算、私有信源检查、归档回调与聚类视图，修复控制台所有报错直到零错误运行。
```

---

## Prompt 3：配置 Antigravity 2.0 Automations 定时任务

在 Antigravity 2.0 左侧打开 **Automations** 面板，新建以下 2 个定时任务：

### 定时任务 1：每日早间刷新与热点巡检（Cron: `30 7 * * *`）
```text
在项目根目录执行终端命令：`python backend/collector.py --mode daily`。
执行完成后，读取 `data/feed/state.json` 和 `config/watchlist.json`，输出一份极简早间巡检简报（不超过 15 行）：
1. 本次新增情报总数及各板块增量分布；
2. 持续关注热点（Watchlist）中有新续报的条目（附标题与真实信源链接）；
3. 已超过 7 天到期并沉底至末端、等待我手动确认归档或延期的热点清单；
4. 若存在重要度 >= 4 星的集团级高优事件，用 1 句话高亮提示。
```

### 定时任务 2：每月归档二次聚类与专题复盘（Cron: `0 9 1 * *`）
```text
在项目根目录执行终端命令：`python backend/retrieval_cluster.py --mode monthly --months 3`。
执行完成后，读取新生成的 `data/analytics/reports/` 最新月度报告，提炼前 5 个核心演进专题簇及下月重点观察指标（含出现频次最高的前 3 位高管与前 3 家供应商/伙伴），并提示我可在本地看板 `http://127.0.0.1:8765` 的「二次聚类分析」页查看最新交互图谱。
```
