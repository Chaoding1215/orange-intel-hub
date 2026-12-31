---
name: spec-review
description: "仅在 orange-intel-hub 当前重构 Phase 开发完成、执行 git commit 交卷前触发，用于执行双轴 7 项自查（蓝图边界/云盘红线/门禁实证 + 五大横切契约/三轴配置 SSOT/跨模块回归）。不要用于单行小改。"
---

# Spec Review (双轴交卷自查 & 完成前实证)

> **实证铁律**：所有静态门禁与测试命令必须在本轮最终代码改动完成后重新实跑，凭真实终端退出码 `0` 判定，严禁凭记忆宣称通过。

对当前 `git diff` 与新增文件逐项核对以下 **双轴 7 项清单**（存在任一阻断项必须修复重跑后才允许 commit）：

### 轴 A：规格边界、云盘安全红线与机械门禁
1. **阶段范围与模块体量锁死**：未跨界实现后续 Phase 功能；新建或拆分后的源码单文件均控制在软红线 `<= 550` 行（硬上限 `<= 650` 行）内；未引入任何外部关系型/嵌入式常驻数据库。
2. **云盘隔离与出网安全**：严禁触碰 Production Drive（`1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF`）；无 `.env*`/`token.json`/密钥入暂存区；未篡改宿主机 `~/.bashrc`；所有外部 URL 抓取/Webhook 已过 `validate_safe_outbound_url()` 且受字节流/上传大小上限保护。
3. **机械门禁实跑全绿**：逐一实跑并确认退出码为 `0`——`ruff check backend tests scripts`、`pyright`、`pytest`（含 `test_storage_contract.py` Local + FakeDrive 双后端契约测试及全部既有回归用例）、前端 JS 语法与冒烟检查。

### 轴 B：五大横切契约、三轴 SSOT 与回归防线
4. **分段锁与防写放大/防毁库**：网络爬取、LLM 推理与 UMAP 计算均位于 `write_lock` 之外；批量写入走 `ArchiveBatchWriter`（无循环内逐条全表写 JSONL/Parquet）；`record_session` 与配置写入均持对应域分段锁，且读取异常显式抛错（零吞异常回退 `[]`/`None` 覆写云盘）。
5. **三轴分类 SSOT 与 100% 真实溯源**：`BU`、`source_channel`、`dimensions` 无新增前后端硬编码枚举；所有 `original_url` 100% 来自原始抓取/搜索结果透传；启发式降级结果均标记 `degraded_fallback=True` 且未写入永久缓存。
6. **前端语义令牌与跨页状态（Phase 4 重点）**：无新增硬编码 Hex 色值（统一走 `/assets/css/tokens.css`）；跨断点无带状态面板 CSS `hidden` 双挂载；`GlobalJobDock` 跨子页任务进度与 409 预算确认正常联动。
7. **DoD 逐条核验**：核对 `docs/REFACTOR_BLUEPRINT.md` 当前 Phase 的 Definition of Done 全部勾选通过并诚实披露残余风险。
