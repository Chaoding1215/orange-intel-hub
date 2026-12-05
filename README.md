# Orange Group 全球新闻情报看板（Antigravity 2.0 本地零数据库 Starter）

本压缩包为即开即用的项目脚手架，已预置 Antigravity 技能规范、Orange 五大板块监控词库、基础内容维度、持续关注热点初始配置及 3 段部署提示词。

## 快速启动步骤

1. **解压并用 Antigravity 2.0 打开文件夹**
   解压后得到 `orange-intel-hub/`，在 Antigravity 2.0 中选择 `Open Folder` 打开该目录。

2. **配置环境变量**
   将 `.env.example` 复制为 `.env`，填入你的 `GEMINI_API_KEY`（其余项保持默认即可运行；如使用本地 Ollama `bge-m3` 向量模型，将 `EMBEDDING_PROVIDER` 设为 `ollama`）。

3. **初始化 Python 环境**
   在 Antigravity 内置终端中运行：
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .venv\Scripts\Activate.ps1
   # macOS / Linux:
   # source .venv/bin/activate
   pip install -r requirements.txt
   ```

4. **按顺序发送部署提示词**
   打开根目录的 `PROMPTS_FOR_ANTIGRAVITY.md`，依次将 Prompt 1、Prompt 2 发送给 Antigravity 完成前后端生成与内置浏览器验收，随后按 Prompt 3 在左侧 `Automations` 面板配置定时任务。

5. **首次采数并启动看板**
   ```bash
   python backend/collector.py --mode daily
   python run.py
   ```
