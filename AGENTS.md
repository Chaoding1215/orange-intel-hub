# Orange Intel Hub — Project Always-On Rules

## 1. 新对话首轮自动对齐（强制）
- 每次新对话第 1 轮，先读取 `.agents/CONTEXT_SNAPSHOT.md` 对齐当前阶段、分支拓扑与待办（严禁一上来全量扫描 `git log` 或遍历整个代码库）。
- 确认本地分支位于 `feat/cloud-run-job`；运行环境已由 `.agents/environment.json` 自动执行 `bash scripts/setup_dev_env.sh` 准备就绪（需要复核时可幂等重跑）。

## 2. 分支与 CI/CD 红线（强制）
- 所有开发保持在 `feat/cloud-run-job`；改动通过 PR 合入 `staging` 验证。
- **未经用户明确确认，严禁合入或直推 `main`**；严禁删除 `feat/cloud-run-job` 或 `staging` 分支。
- 无应用代码变更（仅改文档/快照/脚本等）合并到 `staging` 或 `main` 时，必须在提交信息、PR 标题及 PR 合并提交的 `--subject`/`--body` 中包含 `[skip ci]`，避免误触发 GCP Cloud Build。

## 3. 数据隔离与架构红线（强制）
- **Google Drive 隔离**：默认仅读写 Staging Drive（`orange-intel-hub-data-staging` / `1j535_FIqoE1I0unCu1wdT-aV7AVD1pu4`）；Production Drive（`orange-intel-hub-data` / `1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF`）未经明确授权严禁写入。
- **架构纪律**：零数据库双轨文件架构（禁引 PostgreSQL/MySQL/SQLite）；100% 真实信源 URL 透传（严禁 LLM 伪造 URL）；文件写入遵循 `.tmp` + `os.replace()` 原子替换；详细操作遵循 `orange-intel-ops` 与 `orange-intel-context` 技能。

## 4. 阶段收尾快照（强制）
- 完成重要里程碑、合并 PR 或准备新开对话前，更新 `.agents/context_focus.json` 并运行 `python3 scripts/update_context_snapshot.py` 原子覆写 `.agents/CONTEXT_SNAPSHOT.md`（严禁写入任何密钥或 Token）。
