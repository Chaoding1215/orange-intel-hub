# Project Lessons Learned (orange-intel-hub)

> 仅记录无法由 Linter 直接捕获的跨环境运行暗礁（单条 <= 2 行，全文 <= 50 行）。每次开工必读；已固化进 Lint/契约单测的条目应及时删去保持精炼。

## Cloud Run & Deployment Topology
- **单实例与请求后 CPU 节流**：Cloud Run Service 保持 `min-instances=0` + `max-instances=1`；HTTP 响应返回后容器 CPU 会被节流甚至回收，严禁在 `BackgroundTasks` 或脱离请求生命周期的线程中长持 Google Drive 分布式写锁。
- **健康探针与无 Node 容器**：Google Frontend 保留 `/healthz` 路径，外部探针统一用 `/health`；生产 Python 镜像不含 `node`，`pytest` 内联前端语法探针须对 `shutil.which("node")` 做优雅跳过，并由 Cloud Build 独立 `node:22-slim` 步骤校验 `frontend/js/**/*.js`。
- **Cloud Build 容器门禁转义与非 root 只读工作区**：Cloud Build YAML `args:` 中 Bash 变量/命令替换须写成 `$${VAR}` / `$$(cmd)`；镜像以非 root `appuser` 运行时 `/workspace` 为只读，须为 `ruff` 加 `--no-cache`（及 `RUFF_CACHE_DIR=/tmp/ruff_cache`）、`pytest` 加 `-o cache_dir=/tmp/pytest_cache`、`pyright` 安装 `pyright[nodejs]` 并设 `XDG_CACHE_HOME=/tmp/.cache`。
- **纯文档提交防误触构建**：仅修改文档/快照合并至 `staging` 或 `main` 时，提交信息与 PR 合并标题/正文必须带 `[skip ci]`，避免浪费 Cloud Build 额度与滚动重启服务。
- **NumPy 2.4+ 破坏 Numba/UMAP**：`numpy>=2.6` 移除了 `np.row_stack`/`np.trapz`/`np.in1d` 会导致 `numba 0.63` + `umap-learn` 导入崩溃 -> `requirements.txt` 须保留 `numpy>=2.0.0,<2.4.0` 上界直至 `numba` 正式兼容。

## Google Drive Zero-DB & Storage Consistency
- **锁外重推理、锁内短批写**：RSS 抓取、多引擎搜索、网页/PDF 下载、LLM 生成与 UMAP 计算必须在 `write_lock` 之外完成；仅在最终提交阶段获取对应域分段锁并通过 `ArchiveBatchWriter` 单次批量写回，严防 10-30 分钟锁死看板或 N+1 写放大触发 `403 userRateLimitExceeded`。
- **严禁吞读异常回退空值毁库**：Google Drive 瞬态网络超时或 `429` 时必须显式抛错中断 RMW，严禁 `except Exception: return []` 或静默把容器内置静态 `config/*.json` 种子覆写回云盘冲掉线上热点与账本。
- **本机全局插件凭据隔离**：默认禁止静默挂载 `~/.gemini/antigravity/plugin_data/gdrive/token.json`，必须显式配置 `GDRIVE_ROOT_FOLDER_ID`（默认指向 Staging `1j535_FIqoE1I0unCu1wdT-aV7AVD1pu4`），严防本机调试误写私人主盘或生产盘。
- **Local 模式下禁把 `LocalStorageBackend` 传入云端列表配置读取**：本地模式 `save_dimensions/watchlist` 写入 `config/*.json`，若将指向 `data/` 的 `LocalStorageBackend` 传给 `load_dimensions(..., storage=...)` 会把旧种子复制到 `data/config/` 造成配置双轨漂移 -> 仅在 `storage.backend_name != "local"` 时显式透传 `storage`。

## Search, Taxonomy & LLM Cost Guardrails
- **0 结果禁回退无界 Grounding**：当任一主搜索引擎（Tavily/Brave/SerpApi）正常返回 0 条结果（如节假日 1 天窄窗口）时应直接返回 `[]`，严禁误判为引擎故障回退高价 Gemini Grounding（`$35/1k`）。
- **启发式降级禁毒化永久缓存**：当 Gemini 配额耗尽或超时回退至启发式规则输出时（含 `event_analysis` 与 `source_drilldown`），必须标记 `degraded_fallback=True` 且跳过云盘永久缓存写入，确保配额恢复后自动自愈。
- **异步任务先落盘再改终态与懒加载入口**：`TaskRunner` 必须先将 `completed`/`failed` 信封写穿 `feed/jobs/<id>.json` 再更新内存状态，避免跨实例/重启轮询读到过期 `running`；`backend/app.py` 仅用 PEP 562 `__getattr__("app")` 懒初始化，严禁导入期起池或连云盘。
- **热点泳道拒稿禁污染全局 URL 去重集**：Watchlist 泳道仅因与特定热点无关而过滤的候选严禁写入全局 `dedup_seen_hashes`，否则后续 BU 常规泳道会静默漏采合法板块新闻。
