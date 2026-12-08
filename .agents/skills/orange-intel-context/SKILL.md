---
name: orange-intel-context
description: 新对话秒级恢复 Orange Intel Hub 开发上下文与阶段收尾覆写式快照的强制规范。在开启新对话、切换任务、或需要更新/接续项目状态时优先调用。
---
# Orange Intel Hub 零噪音上下文接续规范

## 1. 新对话 Turn 1 秒级恢复（强制）
1. **先读单文件快照**：直接读取仓库根目录下的 `.agents/CONTEXT_SNAPSHOT.md`（约 100 行，覆盖当前分支拓扑、Staging 领先 Main 的变更、生产状态、Drive 隔离红线与下一步待办）。
2. **严禁盲翻历史**：除排查具体 Bug 需要外，不要一上来执行冗长的 `git log` 全量扫描或重复遍历整个代码库。
3. **验证环境就绪**：新云环境已由 `.agents/environment.json` 自动执行 `bash scripts/setup_dev_env.sh`（幂等且支持 `requirements.txt` 哈希跳过，<0.3s）。如需手动重建或校验，执行：
   ```bash
   bash scripts/setup_dev_env.sh
   ```

## 2. 阶段收尾“覆写式快照”更新（强制）
每当完成一个重要里程碑、合并 PR 到 `staging`/`main`、或准备开启新对话前：
1. 若焦点或待办发生变化，先更新 `.agents/context_focus.json`（或通过 CLI 参数传入 `--milestone` / `--pending`）。
2. 运行覆写式生成器，**原子覆盖** `.agents/CONTEXT_SNAPSHOT.md`：
   ```bash
   python3 scripts/update_context_snapshot.py
   ```
3. **零噪音纪律**：
   - `.agents/CONTEXT_SNAPSHOT.md` 永远采用**覆写式（Overwrite-Only）**更新，严禁追加时间线日记，篇幅控制在 150 行以内；
   - 严禁在快照或配置中写入任何 API Key、OAuth Token 或密码。
