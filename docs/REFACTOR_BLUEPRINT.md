# REFACTOR BLUEPRINT: Orange Intel Hub (v2 Architecture Convergence)

## 1. 审阅结论与重建判定
- **源仓库基线**：`Chaoding1215/orange-intel-hub`（PR #44 `674583e` / `dev` 分支，共 44,935 行，现有 45 组后端单测）
- **目标架构选择**：**选项 C（混合定制升级）**
  - 严守 **Google Drive 零数据库（Zero-DB）双轨文件架构**（禁引 PostgreSQL/MySQL/SQLite）、**100% 真实信源 URL 硬编码透传** 以及 **`dev → staging → main` + Staging/Prod Drive 物理隔离** 三大铁律；
  - 抽离 **五大前后端共享横切底座**，消除 6 类界面交互功能与 5 类定时批处理任务间的重复造轮子，使后续新增独立分析功能可直接拼装底座；
  - 将 **业务板块（`BU`）、信源渠道（`source_channel`）、内容维度（`dimensions`）三轴分类全面收口为配置文件单一真源（SSOT）驱动**，并落地 **零网页重抓存量向量回填（Re-tag）+ 稳态簇缓存/维度透镜平滑重聚类**；
  - 保持前端 **零构建链原生浏览器直跑（Native ES Modules）**，按 `<= 550` 行软红线拆解前后端巨型 God Files，建立单一真源 `/assets/css/tokens.css` 语义 Design Token，为下一里程碑“全站样式与配色主题”扫清硬编码障碍。
- **60% 重写阈值判定**：
  - 预估代码重组与重写比例：**~32%**（低于 60% 重写止损红线，核心检索、两级去重、DuckDB 过滤、UMAP/HDBSCAN 回退与 EUR 预算精算算法成熟可复用）
  - 施工模式：**独立分支原地增量重构**（从 `dev` 切出 `refactor/v2-arch-convergence`，逐 Phase 验收提交；合入 `staging` 预发验证通过并获用户明确确认前，严禁触碰 `main` 与生产云盘 `1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF`）
- **Cloud Run 与 Google Drive 隔离契约**：
  - **单实例一致性收敛**：生产与预发 Cloud Run Service 统一锁定 `--max-instances=1` + `--min-instances=0`（零闲置成本，彻底根除多实例内存态任务 `404` 与确认令牌失效）；重型长任务不在 HTTP 响应返回后裸跑无保护线程长持云端锁，任务信封轻量持久化至 `feed/jobs/<job_id>.json`。
  - **云盘凭据边界**：默认显式要求 `GDRIVE_ROOT_FOLDER_ID`（开发环境默认 Staging `1j535_FIqoE1I0unCu1wdT-aV7AVD1pu4`），禁用隐式自动读取本机 `~/.gemini/antigravity/plugin_data/gdrive/token.json`（仅当显式设置 `ALLOW_LOCAL_PLUGIN_GDRIVE_TOKEN=true` 时允许本机回退），支持平滑切换至最小权限 `drive.file` OAuth Token。

---

## 2. 资产去留清单 (Keep / Rewrite / Drop)

| 目录或文件 | 处置策略 | 原因与重构边界说明 |
| :--- | :--- | :--- |
| `PROMPTS_FOR_ANTIGRAVITY.md` | **Drop** | 早期一次性脚手架生成提示词，与当前多页/云盘架构严重脱节，直接物理删除避免误导 Agent |
| `backend/config_utils.py` 中本地 `load_state` / `save_state` (`L533-551`) | **Drop** | 直写本地 `data/feed/state.json` 破坏 `gdrive` 零本地文件契约；全仓统一走 `ArchiveEngine.load_state/save_state` |
| `backend/budget_manager.py` 中 `archive.load_recent_months` 幽灵调用 (`L1166, 1192`) | **Drop** | 原方法不存在且被 `except Exception` 静默吞没；改为调用 `EventContextLoader.count_recent_events()` |
| `backend/event_analysis.py` 中 `pregenerate_news_analyses` 旧别名 (`L2011-2034`) | **Drop** | 历史过渡兼容包装，统一收口为 `pregenerate_event_analyses` |
| `scripts/setup_dev_env.sh` 中 `sed -i ~/.bashrc` 段落 (`L18-22, 48-65`) | **Drop** | 严禁篡改宿主机全局 `~/.bashrc`；改为生成本地隔离 `.venv` 环境并在脚本内校验，不污染系统全局 Shell |
| `.agents/CONTEXT_SNAPSHOT.md`、`context_focus.json`、`scripts/update_context_snapshot.py` | **Keep** | 成熟的覆写式零噪音快照机制；仅扩展 `update_context_snapshot.py` 使其递归扫描 `frontend/js/**/*.js` 与 `tests/test_*.py` |
| `.agents/skills/orange-intel-context/`、`orange-intel-ops/` | **Keep** | 保留领域业务规范，与新增的 4 个 Plan B+ 工程护栏技能协同生效 |
| `Dockerfile`、`cloudbuild.yaml`、`cloudbuild.staging.yaml`、`deploy/*` | **Keep & Harden** | 保留双通道 CI/CD 与双云盘硬防线；将 `deploy_cloud_run.sh`/`.ps1` 的 `--max-instances=2` 改为 `1`，并在 Cloud Build `test` 步骤加入 `ruff` + `pyright` + 契约单测 + 前端静态检查 |
| `backend/pdf_extractor.py`、`backend/migrate_to_gdrive.py`、`run.py` | **Keep** | 模块职责清晰；`pdf_extractor` 增加最大字节与异常页防御 |
| `config/orange_taxonomy.json`、`config/dimensions.json` | **Rewrite (Schema Upgrade)** | 升级为 **三轴分类单一真源 (SSOT)**：集中声明 `business_units`、`source_channels`（含域名归属规则、印证优先级、UI 徽章语义色 token）与 `dimensions`（含 `is_default_fallback`、`daily_search_enabled`、`daily_query_templates`、`theme_token`），保持向后兼容 |
| `backend/storage_backend.py` (1,406L) | **Rewrite (Split Package)** | 拆分为 `backend/storage/`（`base.py`、`local.py`、`gdrive.py`、`segmented_lock.py`、`batch_writer.py`）：落地 3 域分段锁、批量写事务、独立线程安全 OAuth 刷新、移除 1800s 读缓存全局污染、禁止吞读取异常回退空值 |
| `backend/app.py` (3,008L) | **Rewrite (Split Routers)** | 移除模块导入期直接执行 `create_app()` 的重副作用（保留 ASGI 懒加载入口）；拆分为 `backend/schemas/`、`backend/core/{security,task_runner,taxonomy_registry}.py` 与 `backend/routers/*.py`（单文件 `<= 500L`） |
| `backend/collector.py` (4,611L) | **Rewrite (Split Package)** | 拆分为 `backend/collector/`（`pipeline.py`、`recall.py`、`extractor.py`、`quality_gate.py`、`enrichment.py`、`watchlist_fsm.py`）；所有外部抓取与 LLM 提取移出 `write_lock`，前置余弦过滤升级为 `BU ∪ 活跃维度` 多锚点门控 |
| `backend/archive_engine.py` (2,194L) & `backend/retrieval_cluster.py` (1,206L) | **Rewrite (Modularize)** | 拆出 `EventContextLoader`；归档查询增加按 `date_from`/`date_to` 月份分区剪枝；新增**零重抓两级存量维度回填**与**稳态簇洞察缓存 + 维度透镜平滑重聚类** |
| `backend/event_analysis.py` (2,034L) & `backend/source_drilldown.py` (1,702L) | **Rewrite (Plug into Kernel)** | 统一接入 `EventContextLoader`（共享去导航清洗与溯源绑定）与 `TaskRunner`（钻取启发式降级同样禁入永久缓存；研判指纹纳入 `dimensions`） |
| `backend/budget_manager.py` (1,988L) & `backend/llm_search_client.py` (1,306L) | **Rewrite (Harden)** | 账本 `record_session` 与 `save_policy` 接入分段写锁并禁吞读异常覆写；告警 Webhook 与抓取统一走 `validate_safe_outbound_url()` 防 SSRF |
| `frontend/index.html` (7,571L)、`analysis.html` (2,526L)、`common.js` (1,581L)、`common.css` (547L) 及各子页 | **Rewrite (Zero-Build ES Modules)** | 保持原生浏览器直跑零构建；抽离唯一 `/assets/css/tokens.css`（清零 ~700 处硬编码 Hex）、`/assets/js/workbench-shell.js`（跨页常驻 `GlobalJobDock` + 动态三轴元数据渲染），将巨型内联脚本拆为 `/assets/js/<domain>/*.js`（单文件 `<= 550L`） |
| `tests/test_backend_core.py` (6,144L) | **Rewrite (Split Suite)** | 100% 保留既有 45 个核心测试断言，按域拆分为 `test_storage_contract.py`、`test_security_ssrf.py`、`test_taxonomy_recluster.py`、`test_task_runner_budget.py`、`test_collector_archive.py`、`test_api_e2e.py` |

---

## 3. 新架构、五大横切底座与三轴动态分类契约

### 3.1 目标目录树
```text
orange-intel-hub/
├── AGENTS.md                           # 项目级硬边界规则 (<=35 行)
├── .agents/
│   ├── CONTEXT_SNAPSHOT.md             # 覆写式实时状态快照 (保留既有机制)
│   ├── context_focus.json
│   └── skills/
│       ├── orange-intel-context/SKILL.md
│       ├── orange-intel-ops/SKILL.md
│       ├── handoff-learn/SKILL.md      # Phase 收尾暗礁沉淀 + 快照刷新
│       ├── spec-review/SKILL.md        # 双轴 7 项交卷自查 + 实跑门禁
│       ├── phase-debug/SKILL.md        # 4 步根因排错 + 质疑假绿
│       └── arch-check/SKILL.md         # 周期性只读架构与底座复用体检
├── docs/
│   ├── REFACTOR_BLUEPRINT.md           # 本拆迁蓝图 (架构与 Phase 唯一真源)
│   └── LESSONS.md                      # 无法自动化的跨环境运行暗礁 (<=50 行)
├── config/
│   ├── orange_taxonomy.json            # SSOT: business_units + source_channels + quality_policy + terminology_map
│   ├── dimensions.json                 # SSOT: 内容维度定义 (含动态检索模板、锚点词与默认回退标记)
│   ├── watchlist.json
│   └── budget_policy.json
├── backend/
│   ├── app.py                          # 轻量 FastAPI 工厂与路由装配 (无导入期线程池副作用)
│   ├── cloud_job.py                    # Cloud Run Jobs 统一入口 (复用 TaskRunner)
│   ├── config_utils.py                 # Settings (严校验未知键) + 原子本地 I/O + 术语/URL 规范化
│   ├── core/
│   │   ├── security.py                 # SSRF IP/DNS 守卫、流式抓取/上传字节上限、CORS 与 Basic Auth CSRF 守卫
│   │   ├── taxonomy_registry.py        # BU / source_channel / dimensions 三轴动态注册表、校验与域名归类
│   │   ├── context_loader.py           # 横切底座 1: 按月批量事件/快照装载、导航噪音清洗、100% 真实引用绑定
│   │   └── task_runner.py              # 横切底座 2: 指纹缓存、防降级毒化、预算门控/自动降级、持久化异步任务信封
│   ├── storage/
│   │   ├── base.py                     # StorageBackend 抽象与 StorageReadError / StorageWriteLockError
│   │   ├── local.py                    # 本地原子文件系统实现
│   │   ├── gdrive.py                   # Drive API v3 SDK 实现 (细粒度缓存锁 + 线程安全凭据刷新)
│   │   ├── segmented_lock.py           # 横切底座 3a: feed_archive / config / analytics_budget 三域分段锁
│   │   └── batch_writer.py             # 横切底座 3b: ArchiveBatchWriter 单批次内存合并与单次写索引/Parquet
│   ├── collector/
│   │   ├── recall.py                   # 横切底座 4a: 公开网多通道安全召回与流式正文/PDF 提取
│   │   ├── quality_gate.py             # 密度评分与 BU ∪ 活跃维度 Max-Pooling 多锚点余弦去噪
│   │   ├── extractor.py                # LLM 结构化提取与配额耗尽确定性规则回退 (无硬编码维度)
│   │   ├── enrichment.py               # 中文化、战略深度补齐与 M:N 多源交叉重合成
│   │   ├── watchlist_fsm.py            # 热点状态机 (延期召回/沉底/手动归档)
│   │   └── pipeline.py                 # 每日早报与定向刷新编排 (锁外重计算 -> BatchWriter 短锁提交)
│   ├── archive/
│   │   ├── engine.py                   # 冷热 30d 窗口、两级去重、M:N 信源注册表、分级自动归档
│   │   ├── hybrid_recall.py            # 横切底座 4b: 月份分区剪枝 + DuckDB 结构化查询 + Parquet 语义重排
│   │   ├── dimension_retagger.py       # 零重抓存量向量初筛 + 小批 LLM 维度回填引擎
│   │   └── clustering.py               # UMAP/HDBSCAN 聚类 + 稳态簇洞察缓存 + 维度原型透镜加权
│   ├── services/
│   │   ├── event_analysis.py           # 双 Tab 展开研判与 30d Bundle 预生成 (基于 ContextLoader + TaskRunner)
│   │   ├── source_drilldown.py         # 四步实体一年期定向钻取 (基于 ContextLoader + RecallPipeline + TaskRunner)
│   │   ├── budget_manager.py           # 成本预估、CostSession、分段加锁账本与安全 Webhook 告警
│   │   └── llm_search_client.py        # Gemini + Tavily/Brave/SerpApi 客户端
│   ├── schemas/                        # Pydantic 请求/响应契约模型
│   └── routers/                        # 按域拆分的 FastAPI APIRouter 模块 (均 <=500 行)
├── frontend/
│   ├── index.html                      # 精简语义 HTML 外壳 (零大段内联 CSS/JS)
│   ├── analysis.html                   # 展开研判子页外壳
│   ├── drilldown.html                  # 定向钻取子页外壳
│   ├── audit.html                      # 信源审计子页外壳
│   ├── brief.html                      # 专题简报子页外壳
│   ├── private.html                    # 私有信源审查子页外壳
│   ├── css/
│   │   ├── tokens.css                  # 唯一语义 Design Token 真源 ([data-theme="light"|"dark"] + 图谱隔离域)
│   │   ├── common.css                  # 跨页公共组件与统一三档响应式断点 (1120px / 768px)
│   │   ├── dashboard.css               # 主看板专属布局样式
│   │   └── subpages.css                # 研判/钻取/审计/简报子页样式
│   └── js/
│       ├── core/
│       │   ├── api.js                  # apiFetch + 409 预算确认弹窗拦截 + CSRF Header
│       │   ├── taxonomy-store.js       # 动态缓存与渲染 BU / source_channel / dimensions 标签、配色与筛选项
│       │   ├── job-dock.js             # 跨全站子页常驻的 GlobalJobDock 异步任务托盘与幂等轮询器
│       │   └── workbench-shell.js      # 横切底座 5: 子页公共顶栏、脏状态同步、Markdown 安全渲染与导出
│       ├── dashboard/                  # 主看板拆分模块 (feed-cards, watchlist-strip, archive-view, cluster-view, modals)
│       └── subpages/                   # analysis-app.js, drilldown-app.js, audit-app.js, brief-app.js, private-app.js
├── tests/
│   ├── conftest.py                     # 共享 DeterministicStubLLM、FakeDriveServer 与隔离 Settings 夹具
│   ├── test_storage_contract.py        # Local vs FakeDrive 双后端契约、分段锁、防吞异常毁库单测
│   ├── test_security_ssrf.py           # SSRF 私网/Metadata 拦截、流式大小上限、Basic Auth CSRF 契约单测
│   ├── test_taxonomy_recluster.py      # 三轴动态新增分类、多锚点放行、零重抓向量回填与平滑增量重聚类单测
│   ├── test_task_runner_budget.py      # 指纹缓存、防降级毒化、持久化任务信封与并发账本锁单测
│   ├── test_collector_archive.py       # 既有采集、去重、热点状态机、DuckDB 月份剪枝核心回归
│   ├── test_api_e2e.py                 # 全量 REST API 与多页面静态资源/JS 语法端到端冒烟
│   └── test_arch_guardrails.py         # 机械架构守卫: 校验源码文件行数上限、零硬编码分类枚举与零裸 Hex 新增
├── pyproject.toml                      # ruff + pyright + pytest 统一配置
├── .env.example
└── .gitignore
```

### 3.2 五大横切工程契约 (Cross-Cutting Contracts)
1. **`TaskRunner` 统一任务与缓存内核 (`backend/core/task_runner.py`)**：
   - 统一任务信封 Schema：`{ job_id, kind, fingerprint, label, status: "running"|"completed"|"failed", stage, progress, reused_existing, estimated_cost_eur, live_cost_eur, llm_cost, created_at, updated_at, error }`，状态变更同步写穿至 `feed/jobs/<job_id>.json`（保留最近 40 条，启动或跨请求可直接从存储恢复，消除内存丢失 `404`）。
   - **请求指纹幂等与冲突守卫**：相同 `kind + fingerprint` 的 `running` 任务重复提交时直接返回现有任务信封（`reused_existing: true`），防止连点重复扣费。
   - **防降级毒化铁律**：凡 `has_gemini_key=True` 但因配额/超时退回启发式输出的任务（含 `event_analysis` 与 `source_drilldown`），统一标记 `degraded_fallback=True`，仅当次返回前端展示，**严禁写入云盘永久缓存或 30d Bundle**。
2. **`EventContextLoader` 情报上下文与溯源底座 (`backend/core/context_loader.py`)**：
   - 批量接口 `load_events_by_ids(event_ids)` 先查 `active_30d`，缺失项按 `evt_YYYYMMDD_*` 前缀推导月份分片合并读取（将简报导出与批量分析从 `O(K × M)` 降至 `O(受影响月份数)`）。
   - 快照读取统一内置去导航噪音清洗（`_strip_snapshot_boilerplate`）与标准化 `EvidenceCitationRegistry`（确保 LLM 仅能引用 `E1, E2...` 证据编号，由底座确定性绑定回真实 `original_url`）。
3. **`SegmentedLock` + `ArchiveBatchWriter` 存储事务契约 (`backend/storage/`)**：
   - 云盘分布式锁按域拆为 3 个独立锁文件：`feed/.lock_feed_archive.json`、`config/.lock_config.json`、`analytics/.lock_analytics_budget.json`；例如月度聚类或写预算账本仅锁 `analytics_budget`，绝不阻塞用户修改热点（`config`）或浏览看板。
   - 所有批量写入（早报采集、定向刷新、私有信源入库、存量维度回填、批量归档）必须经 `ArchiveBatchWriter` 在内存中完成月度 JSONL 记录合并、Parquet 向量表合并与 `url_dedup_index` 更新，最后在 `feed_archive` 锁内**每个受影响文件仅执行 1 次上传**。
   - **读取异常零容忍**：`GDriveStorageBackend` 区分“文件不存在 (`404` -> 返回 `None`/默认值)”与“鉴权/网络/限流失败 (`401/403/429/5xx` -> 抛出 `StorageReadError`)”；上层 RMW（含 `BudgetManager._read_month_ledger`、`load_watchlist`、`load_dimensions`）遇到 `StorageReadError` 必须中止写入，严禁回退空列表或静态种子覆写云盘。
4. **`RecallPipeline` 与出网安全边界 (`backend/core/security.py` + `backend/collector/recall.py`)**：
   - `validate_safe_outbound_url(url)`：解析主机并解析 DNS A/AAAA 记录，严格拒绝非 `http/https`、回环（`127.0.0.0/8`, `::1`）、私网（`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`）、链路本地与云平台 Metadata（`169.254.0.0/16`, `fe80::/10`, `metadata.google.internal`），同时保护每一次重定向跳点；应用于预算告警 Webhook 与所有网页/PDF 抓取。
   - 流式下载与上传限流：外部网页/PDF 抓取采用 `client.stream("GET", ...)`，超过 `MAX_FETCH_BYTES`（默认 15 MB）立即截断或中止；私有信源上传限制 `MAX_UPLOAD_BYTES`（默认 10 MB）；写接口在启用 Basic Auth 时强制校验同源 `Origin` 或 `X-OIH-Client: 1` 请求头防 CSRF。
   - 历史归档检索 `hybrid_recall.py`：根据 `date_from` / `date_to` 先对 `list_archive_months()` 执行月份区间剪枝（未传起止日期时默认支持最近 12 个月或按需分页扩展），仅拉取命中的月份分片进入 DuckDB。
5. **`WorkbenchShell` 与语义 Design Token (`frontend/css/tokens.css` + `frontend/js/core/`)**：
   - 全站 6 个页面统一加载 `/assets/css/tokens.css`：定义语义表面（`--bg-canvas`, `--bg-surface`, `--bg-elevated`, `--bg-header`）、文本（`--text-primary`, `--text-secondary`, `--text-muted`, `--text-on-dark`）、边框（`--border-subtle`, `--border-strong`）、品牌与状态语义色（`--accent-brand`, `--status-success`, `--status-warn`, `--status-danger`, `--status-info`）及可视化画布独立作用域（`.viz-canvas-scope`），清除散落的硬编码 `#FFFFFF`/`#0F172A` 等字面量，预留 `document.documentElement.dataset.theme` 一键切换能力。
   - 统一三档响应式断点：`Desktop >= 1120px`、`Tablet (PAD) 768px - 1119px`、`Mobile < 768px`；跨断点有状态抽屉/筛选栏采用单实例挂载或同实例样式抽屉化，严禁双实例重复挂载。
   - `GlobalJobDock` 挂载在 `workbench-shell.js` 中：主看板与全部 5 个子页面共享同一套 `sessionStorage + /api/jobs` 任务进度托盘与 409 预算确认弹窗。

### 3.3 三轴分类单一真源 (SSOT) 与平滑增量重聚类契约
1. **三轴分类统一配置驱动 (`TaxonomyRegistry`)**：
   - **业务板块轴 (`business_units` in `orange_taxonomy.json`)**：动态提供板块代码、显示名、高管名录、搜索词、RSS 种子、权威域名及 UI 标签语义令牌；淘汰硬编码 `VALID_BUS` 与 `BU_LABELS`。
   - **信源渠道轴 (`source_channels` in `orange_taxonomy.json`)**：每个渠道配置 `{ label, tier, match_domains, url_patterns, allow_high_dup_merge, badge_token }`；`infer_source_channel()`、归档合并防膨胀规则与前端渠道下拉框全部从该配置派生，后续新增 `ANALYST_REPORT`（分析师报告）或 `PUBLIC_TENDER`（政企标讯）无需改前后端分支代码。
   - **内容维度轴 (`dimensions.json`)**：每个维度支持 `{ code, label, description, keywords, is_custom, is_default_fallback, daily_search_enabled, daily_query_templates, badge_token }`：
     - **默认兜底维度**：由 `is_default_fallback: true` 标记驱动（无标记时取首个维度），彻底移除硬编码 `"STRATEGY_TECH"`；
     - **采集联动与多锚点余弦放行**：开启 `daily_search_enabled` 的维度自动向每日定时任务注入轻量补充查询；前置余弦去噪计算候选文章对 `[BU 锚点向量, 各活跃维度锚点向量]` 的 **最大余弦相似度（Max-Pooling）**，确保新增维度信号不被旧锚点误杀。
   - 新增只读元数据端点 `GET /api/taxonomy/meta`（并内嵌于 `/api/dashboard`），前端 `taxonomy-store.js` 统一由此渲染 Tab、筛选器、弹窗选项与徽章。
2. **零重抓存量维度回填 (`POST /api/dimensions/reclassify`)**：
   - 新增或编辑维度后，支持一键对近 `N` 个月（默认 3 个月）存量归档执行异步无损重打标：
     1. **Stage 1（0 成本向量+词面初筛）**：计算目标维度的单条 Embedding，直接点乘已落盘的 `embeddings.parquet`（余弦 `>= 0.56` 或关键词命中），毫秒级筛出候选子集；
     2. **Stage 2（小批 `fast` 模型精准复核）**：按 15 条/批仅传入候选事件的 `event_id + title + summary_points` 复核多标签归属，通过 `ArchiveBatchWriter` 单次批量更新对应月 `events.jsonl` 与 `active_30d.json`（保留全部原始信源、快照与非关联字段，研判指纹包含排序后的 `dimensions` 自动按需刷新展示）。
3. **平滑增量重聚类 (`POST /api/analytics/cluster` 增强)**：
   - **零重抓向量复用**：直接读取既有 `embeddings.parquet` 执行 UMAP + HDBSCAN（锁外纯内存计算，完成后仅短锁 `analytics_budget` 写入报告）。
   - **稳态簇洞察缓存**：以簇内排序 `event_ids` 集合与上一版 `clusters_latest.json` 做 Jaccard 匹配；当 `Jaccard >= 0.90` 且非强制刷新时，直接复用上一版簇名称、演进洞察与下月跟踪 KPI（`reused_cluster_insights_count` 计入返回统计），仅对新分裂/新凝聚簇调用 `deep` 模型。
   - **可选维度引导透镜 (`dimension_lens_alpha: float = 0.0..0.25`)**：当传入 `dimension_lens_alpha > 0` 时，在内存聚类前将事件原向量与所属维度原型向量按权重线性融合归一化（绝不覆写磁盘原始 `embeddings.parquet`），使聚类簇边界平滑贴合最新分类维度体系，并动态生成完整的 `BU × 新维度` 热力矩阵。

---

## 4. 增量迁移顺序 (Phased Migration)

> **执行铁律**：开工前确认位于 `dev` 并切出 `refactor/v2-arch-convergence`；每次会话严格只执行 **1 个 Phase**；连续报错超 2 轮触发 `phase-debug`；每阶段交卷前必须运行 `spec-review`（双轴 7 项自查 + 实跑全部门禁见 `0` 退出码）；`git commit` 后运行 `handoff-learn` 沉淀暗礁并刷新 `.agents/CONTEXT_SNAPSHOT.md`，随后**新开干净会话**进入下一 Phase。

### Phase 1: 机械门禁、出网安全止血、分段锁与批量存储事务基座
- **范围清单**：
  1. 执行全部 **Drop** 清理项（删除 `PROMPTS_FOR_ANTIGRAVITY.md`、清理 `config_utils` 死状态函数、移除 `setup_dev_env.sh` 对 `~/.bashrc` 的篡改）；合并 `IGNORE_SNIPPET.txt` 至 `.gitignore`/`.dockerignore`；更新 `.env.example` 与 `deploy/deploy_cloud_run.{sh,ps1}`（锁定 `--max-instances=1`）。
  2. 新建 `pyproject.toml` 配置 `ruff`、`pyright` 与 `pytest`；收紧 `Settings` 环境变量解析校验。
  3. 实现 `backend/core/security.py`（`validate_safe_outbound_url` 防 SSRF/Metadata IP、流式下载体积上限 15MB、上传体积上限 10MB、CORS 白名单配置与 Basic Auth 写接口 CSRF Header/Origin 校验）并接入 Webhook 告警、网页抓取与私有信源上传。
  4. 拆分重构 `backend/storage/`（`base.py`、`local.py`、`gdrive.py`、`segmented_lock.py`、`batch_writer.py`）：落地 3 域分段锁与 `ArchiveBatchWriter`、修复 `write_bytes` 持锁阻塞并发读与 1800s 缓存 TTL 全局污染、实现线程安全 OAuth 刷新与显式 `StorageReadError`（修复 `BudgetManager.record_session`、`save_policy`、`load_watchlist`、`load_dimensions` 无锁/吞异常覆写漏洞），默认禁用隐式读取本机全局插件 `token.json`。
  5. 保持旧导入路径薄兼容导出（确保既有 45 组测试零破坏），新增 `tests/test_storage_contract.py`（Local + FakeDrive 双后端对称契约）与 `tests/test_security_ssrf.py`。
- **验收标准 (Definition of Done)**：
  - [ ] `ruff check`、`pyright`、`pytest`（既有 45 组 + 新增存储契约与 SSRF/安全测试）实跑 0 Error 全绿
  - [ ] 模拟 Drive 读取抛 503/429 时，`record_session` 与 `load_watchlist` 显式中止且云盘原数据 100% 完好无损
  - [ ] 模拟 Webhook 或抓取指向 `127.0.0.1` / `169.254.169.254` / `10.x.x.x` 时被 `security.py` 100% 拦截
  - [ ] 通过 `spec-review` 双轴自查并完成 `git commit -m "refactor(phase1): harden storage segmented locks, batch writer, security guards and static gates"`
  - [ ] 运行 `handoff-learn` 更新 `docs/LESSONS.md` 与 `.agents/CONTEXT_SNAPSHOT.md`，重置会话

### Phase 2: 三轴分类单一真源 (SSOT)、三大后端共享底座与无锁采集/分区检索拆解
- **范围清单**：
  1. 升级 `config/orange_taxonomy.json` 与 `config/dimensions.json`，实现 `backend/core/taxonomy_registry.py` 并暴露 `GET /api/taxonomy/meta`（同时内嵌于 `/api/dashboard`），彻底清除后端 `VALID_BUS`、`OFFICIAL_DOMAINS`、`"STRATEGY_TECH"` 硬编码分支。
  2. 实现 `backend/core/context_loader.py`（按月批量定位、统一去导航噪音清洗、真实 URL 引用注册表）与 `backend/core/task_runner.py`（输入指纹缓存、启发式降级禁入永久缓存、请求指纹幂等、落盘 `feed/jobs/<job_id>.json` 任务信封、统一预算确认/批处理降级）。
  3. 按职责拆分 `backend/collector/`（`<= 550L`/文件）：将全部 RSS/多引擎搜索/网页抓取/LLM 提取移至 `write_lock` 之外，入库统一走 `ArchiveBatchWriter` 短锁提交；前置余弦过滤升级为 `BU ∪ 活跃维度` Max-Pooling 多锚点门控，并支持开启 `daily_search_enabled` 的维度自动补充每日检索词。
  4. 实现 `backend/archive/hybrid_recall.py` 月份分区剪枝（消除 `gdrive` 模式下归档查询每次全量拉取所有历史月份至 `/tmp`）；将 `event_analysis` 与 `source_drilldown` 迁移至 `backend/services/` 并统一接入 `EventContextLoader` + `TaskRunner`。
  5. 拆分 `backend/app.py`（3,008L -> 轻量工厂 + `backend/schemas/` + `backend/routers/*.py`，消除导入期线程池副作用，保持所有既有 REST 路径与响应字段 100% 向后兼容）。
- **验收标准 (Definition of Done)**：
  - [ ] 后端所有新建与拆分模块单文件均 `<= 550` 行（硬上限 `<= 650` 行），`ruff` / `pyright` / `pytest` 实跑全绿
  - [ ] 验证在 `orange_taxonomy.json` / `dimensions.json` 中动态新增 1 个虚拟渠道与 1 个新维度时，无需修改任何 Python 代码即可打通搜索放行、渠道归类、打标与归档过滤
  - [ ] 验证采集/定向刷新在外部网络与 LLM 执行阶段不持有 `feed_archive` 云端锁，看板热点编辑不触发 `409` 阻塞，且单批 10 条入库对整月 JSONL/Parquet 仅产生 1 次上传
  - [ ] 通过 `spec-review` 双轴自查并完成 `git commit -m "refactor(phase2): extract cross-cutting backend kernels, 3-axis taxonomy ssot and modular routers"`
  - [ ] 运行 `handoff-learn` 更新 `docs/LESSONS.md` 与 `.agents/CONTEXT_SNAPSHOT.md`，重置会话 (`Phase 2` 结束后建议在新会话开头先跑一次 `arch-check`)

### Phase 3: 零重抓存量向量维度回填、平滑增量重聚类与测试套件解耦
- **范围清单**：
  1. 实现 `backend/archive/dimension_retagger.py` 与 `POST /api/dimensions/reclassify`（支持同步/异步 `TaskRunner` 调用）：基于既有 `embeddings.parquet` 零成本向量初筛 + 小批 `fast` 模型多标签复核 + `ArchiveBatchWriter` 单次原子写回 `events.jsonl` 与 `active_30d.json`，并将排序 `dimensions` 纳入 `event_analysis` 缓存指纹。
  2. 重构 `backend/archive/clustering.py`：锁外执行 UMAP/HDBSCAN 与簇洞察生成（仅最终落盘短锁 `analytics_budget`）；实现 **稳态簇洞察缓存（`Jaccard >= 0.90` 零 LLM 复用）** 与 **可选维度引导透镜（`dimension_lens_alpha` 内存向量融合，零修改原始 `embeddings.parquet`）**。
  3. 修复 `budget_manager.py` 中对聚类与重合成的真实样本数预估（接入 `EventContextLoader`），并为 `dimension_reclassify` 补充成本预估分支。
  4. 将 6,144 行的 `tests/test_backend_core.py` 拆分为 6 个清晰的按域测试模块 + `tests/test_arch_guardrails.py`（固化单文件行数、零硬编码枚举回归断言），确保总测试用例覆盖只增不减。
- **验收标准 (Definition of Done)**：
  - [ ] 新增维度后触发 `reclassify`：验证 0 次外部网页抓取请求、非候选历史事件 0 次 LLM 调用、命中事件 `dimensions` 准确回填且原有真实 `sources`/`original_url` 100% 无损
  - [ ] 重跑聚类时：未变化稳态簇 0 次 LLM 调用直接复用洞察；传入 `dimension_lens_alpha=0.18` 时平滑输出新维度对齐簇与更新后的 `BU × 维度` 热力矩阵，且磁盘 `embeddings.parquet` 原始字节未变
  - [ ] `ruff` / `pyright` / 全套拆分后的 `pytest` 100% 通过
  - [ ] 通过 `spec-review` 双轴自查并完成 `git commit -m "feat(phase3): add zero-refetch dimension backfilling, incremental smooth re-clustering and split test suites"`
  - [ ] 运行 `handoff-learn` 更新 `docs/LESSONS.md` 与 `.agents/CONTEXT_SNAPSHOT.md`，重置会话

### Phase 4: 前端语义 Design Token 统一、巨型单页模块化拆解、跨页任务托盘与 CI 收官
- **范围清单**：
  1. 建立 `/assets/css/tokens.css`（语义颜色/间距/阴影令牌，预置 `[data-theme="light"]` 与 `[data-theme="dark"]` 变量表及 `.viz-canvas-scope` 隔离域）与统一三档响应式布局（`1120px` / `768px`），全量替换 `frontend/` 中散落的 ~700 处硬编码 Hex 字面量。
  2. 构建 `/assets/js/core/`（`api.js`、`taxonomy-store.js`、`job-dock.js`、`workbench-shell.js`）：由 `/api/taxonomy/meta` 动态渲染全站 BU Tab、信源渠道下拉框、维度筛选栏与徽章；将 `GlobalJobDock` 挂载至主看板与全部 5 个子页（消除 `drilldown.html` 重复轮询器，打通跨页后台任务进度追踪）。
  3. 按职责将 `frontend/index.html`（7,571L）与 `frontend/analysis.html`（2,526L）拆解为语义 HTML 外壳 + `/assets/js/dashboard/*.js` 与 `/assets/js/subpages/*.js` 原生 ES Modules（零打包器依赖，安全扩展 `/assets/{asset_path:path}` 白名单静态路由并加路径穿越校验，单文件 `<= 550L`）；在自定义维度弹窗与聚类页接入“存量历史一键回填”与“维度透镜平滑重聚类”开关。
  4. 在 `test_arch_guardrails.py`、`scripts/update_context_snapshot.py`、`cloudbuild.yaml` 与 `cloudbuild.staging.yaml` 中接入全套前后端静态门禁（`ruff` + `pyright` + `pytest` + 前端模块化 JS 语法/硬编码色值扫描与 HTTP 端到端冒烟）。
- **验收标准 (Definition of Done)**：
  - [ ] `frontend/` 下所有 `.html`、`.js`、`.css` 单文件均 `<= 550` 行（硬上限 `<= 650` 行），除 `tokens.css` 与语义数据色板外业务视图 0 新增硬编码 Hex 色值
  - [ ] 桌面端、PAD 与移动端三档视口下看板、热点滑动区、对照 Tab 折叠栏、UMAP 气泡图与子页导航布局正常，切换 `data-theme="dark"` 无隐形文字或白底刺眼漏网，无带状态面板 CSS `hidden` 双挂载
  - [ ] 从主看板启动异步刷新/重回填/重聚类后跳转 `/analysis` 或 `/drilldown`，右下角 `GlobalJobDock` 状态连续不断联；浏览器控制台 0 报错
  - [ ] Docker 镜像构建与 Cloud Build CI 门禁全套实跑全绿，`git status` 干净且零敏感凭据入仓
  - [ ] 通过 `spec-review` 双轴自查并完成 `git commit -m "refactor(phase4): modularize frontend with semantic design tokens, cross-page job dock and full ci gates"`
  - [ ] 运行 `handoff-learn` 完成收官沉淀与 `.agents/CONTEXT_SNAPSHOT.md` 刷新，等待用户确认合入 `dev` -> `staging` 预发验收
