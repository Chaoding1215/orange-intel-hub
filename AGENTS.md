# Project Guardrails (orange-intel-hub)

## Session Lifecycle & Branch / Drive Red Lines
- 首轮必读 `.agents/CONTEXT_SNAPSHOT.md`、`docs/LESSONS.md` 与 `docs/REFACTOR_BLUEPRINT.md` 当前目标 Phase；严禁开局全库盲扫。
- **施工分支锁死**：重构在 `refactor/v2-arch-convergence`（基于 `dev`）按 Phase 顺序推进；每次会话仅执行当前指定 Phase，严禁跨 Phase 编码。
- **发布与云盘红线**：遵循 `dev → staging → main`（纯文档变更带 `[skip ci]`）；**未经用户明确确认严禁合入 `main`**；默认仅读写 Staging Drive（`1j535_FIqoE1I0unCu1wdT-aV7AVD1pu4`），**严禁写入 Production Drive（`1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF`）**。

## Architecture & Security Hard Lines
- **零数据库与 100% 真实溯源**：严禁引入 PostgreSQL/MySQL/SQLite；所有 `original_url` 必须由抓取/搜索 API 硬编码透传，严禁 LLM 生成或改写 URL。
- **三轴分类单一真源 (SSOT)**：业务板块 (`BU`)、信源渠道 (`source_channel`) 与内容维度 (`dimensions`) 统一由 `config/` 声明并通过 API 下发，严禁在前后端新增硬编码枚举。
- **五大横切契约**：新/改功能必须复用 `TaskRunner`、`EventContextLoader`、`RecallPipeline`、`SegmentedLock + ArchiveBatchWriter` 与前端 `WorkbenchShell`；所有网络抓取与 LLM 推理必须在云端写锁**之外**执行，锁内仅做批量落盘，且读取异常必须显式抛出，严禁吞异常回退空列表/种子覆写云盘。
- **安全与异构兼容**：外发 URL/Webhook 强制经 `validate_safe_outbound_url()` 拦截私网与 Metadata IP，抓取与上传强制字节流上限；严禁篡改宿主机 `~/.bashrc`、硬编码本地路径或提交 `.env*`/`token.json`；多主题仅用 `/assets/css/tokens.css` 语义令牌（禁硬编码 Hex 色值）。
- **模块健康红线**：新建或拆分后的源码单文件软上限 `<= 550` 行（硬上限 `<= 650` 行）。

## Verification & Project Skills Discipline
- **实证铁律**：最终代码改动后，必须亲眼看到 `ruff check`、`pyright`、`pytest`（含 `StorageContractTest`）及前端 JS 静态/冒烟检查真实退出码为 `0`，方可宣称完成。
- 同一问题连续报错超 2 轮立即启用 `phase-debug`；每 Phase 提交前必跑 `spec-review` 双轴自查；`git commit` 后运行 `handoff-learn` 更新 `docs/LESSONS.md` 并执行 `python3 scripts/update_context_snapshot.py`，随后新开干净会话进入下一 Phase（每 2 Phase 按需跑 `arch-check`）。
