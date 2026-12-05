---
name: orange-intel-ops
description: Orange 集团全球新闻情报看板的开发、采集、归档与二次聚类核心操作规范。在修改代码、运行采集、审查私有信源或执行聚类分析时强制遵循。
---

# Orange 全球情报看板核心规范

## 1. 零数据库双轨文件架构红线
- 严禁引入 PostgreSQL/MySQL/SQLite 等常驻数据库。
- 结构化全量按月分片存入 `data/archive/YYYY/YYYY-MM/events.jsonl`；向量存入同目录 `embeddings.parquet`；人类可读卡片存入 `data/archive/YYYY/YYYY-MM/<BU>/<YYYY-MM-DD>_<slug>.md`（带标准 YAML Frontmatter）。
- 近 30 天热数据写入 `data/feed/active_30d.json`，历史去重索引写入 `data/feed/url_dedup_index.json`。
- **原子写入原则**：修改任何 `.json`、`.jsonl` 或 `.npy` 时，必须先写入 `.tmp` 临时文件并校验合法，再用 `os.replace()` 原子替换。

## 2. 真实信源 100% 溯源原则
- **严禁 LLM 凭空生成或改写 URL**。所有 `original_url`、`published_at`、`source_name` 必须由 RSS/网页抓取器或联网搜索 API 原始结果硬编码透传。
- 抓取正文后必须清洗为 Markdown 存入 `data/snapshots/YYYY-MM/` 并记录相对路径与 `evidence_quote` 原文引句。
- 术语强制归一化：`MasOrange` -> `Orange España`，`OBS` -> `Orange Business`，`Orange MEA` -> `OMEA`。

## 3. 持续关注热点（Watchlist）状态机规则
- 刷新情报时**必须优先检索** `config/watchlist.json` 中 `status != ARCHIVED` 的热点关键词。
- 命中续报：更新 `last_updated_date`、追加关联 `event_id`、重置静默天数，并作为活跃内容置顶呈现。
- 未命中续报：保留在热点专区，按 `today - last_updated_date` 更新静默天数。
- **7天到期与沉底规则**：默认观察到期日 `observation_due_date = last_updated_date + 7天`。
  - 用户点击「继续保持关注 (+7天)」时，`observation_due_date` 顺延 7 天，并立即召回滑动窗口首屏。
  - 若 `today > observation_due_date` 且未延期，前端将其移入滑动窗口**末端沉底区（首屏不可见）**并触发归档提示。
- **严禁自动归档**：无论静默多久，仅当用户手动确认归档接口被调用后，才可将状态改为 `ARCHIVED`。

## 4. 自定义维度与私有信源审查规则
- 新增自定义维度前，必须结合既有维度定义与近 30 天样本计算语义/关键词交叉重叠率（0–100%），输出分级建议（<30% 建议新增；30–60% 建议收窄边界并提供改写建议；>60% 建议合并或排除重叠区）。
- 上传本地私有信息（`PRIVATE_LOCAL`）入库前，必须串行完成三步检查：(1) 本地历史库余弦相似度查重；(2) 快速联网检索复核关键事实；(3) 识别明显矛盾点并列输出，交由用户逐条裁决是否入库。
