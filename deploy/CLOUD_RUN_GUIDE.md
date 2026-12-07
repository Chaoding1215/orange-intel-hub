# Orange Group 全球新闻情报看板 · Google Cloud Run 一体化部署指南

本架构使用**同一份精简 Linux 容器镜像**同时驱动：
1. **Cloud Run Service (`orange-intel-hub`)**：承载 FastAPI REST API 与单文件前端情报看板（监听 `$PORT`，内置 `/health` 健康探针与可选 HTTP Basic Auth 访问保护，无流量时自动缩容至 0 实例省钱）。
2. **Cloud Run Job 1 (`orange-intel-daily-job`)**：每日 07:30 由 Cloud Scheduler 触发，执行全量早报采集、中文研判、多源综合与 7 天自动归档。
3. **Cloud Run Job 2 (`orange-intel-monthly-cluster-job`)**：每月 1 日 09:00 由 Cloud Scheduler 触发，执行近 3 个月归档二次聚类（UMAP + HDBSCAN + 跨板块演进洞察）。
4. **Google Drive API v3 纯 Python SDK 直连**：通过 GCP Secret Manager 注入 OAuth2 Refresh Token（兼容本地 `token.json` 格式），**零本地磁盘依赖**，归档事件、`watchlist.json` 与 `dimensions.json` 全部持久化于 Google Drive 根目录 `orange-intel-hub-data`（`1-Qf4RhHtfGlIeHD-iw5gAuG2fQWGZ6qF`）。
5. **跨端分布式写锁与写前清缓存**：所有写操作（早报采集、范围刷新、热点增删改、手动/自动归档、月度聚类、私有信源入库）在执行前统一抢占云端锁 `feed/.orange_write_lock.json`（支持同线程重入、超时防死锁自动回收与并发仲裁），拿锁后立即清空本地内存缓存（`invalidate_cache(clear_ids=True)`）确保从云端最新状态执行读-改-写；当另一端正在写入时 API 返回 `409 Conflict` 提示稍后重试。读缓存默认 TTL 为 `30s`（可通过 `GDRIVE_CACHE_TTL_SECONDS` 调节），且支持 `GET /api/dashboard?fresh=1` 强制绕过缓存即时拉取。

---

## 方式 A：零本地安装 · 直接在浏览器 Google Cloud Shell 部署（推荐）

无需在 Windows 本机安装 `gcloud` 或 `Docker`：

### 第 1 步：打开 Google Cloud Shell 并拉取代码
访问 https://shell.cloud.google.com ，在底部终端执行：

```bash
export PROJECT_ID="你的GCP项目ID"
export REGION="europe-west1"
gcloud config set project "$PROJECT_ID"

git clone https://github.com/Chaoding1215/orange-intel-hub.git
cd orange-intel-hub
git checkout feat/cloud-run-job   # 合并进 main 后直接用 main 即可
```

### 第 2 步：将密钥与 Drive OAuth Token 写入 Secret Manager
先启用 Secret Manager API，然后写入 4 个核心密钥（值均来自你本地 `.env` 与 `C:\Users\d00505023\.gemini\antigravity\plugin_data\gdrive\token.json`）：

```bash
gcloud services enable secretmanager.googleapis.com

# 1. Gemini / Tavily / Brave API Keys
printf '%s' '你的_GEMINI_API_KEY'       | gcloud secrets create GEMINI_API_KEY --data-file=- --replication-policy=automatic
printf '%s' '你的_TAVILY_API_KEY'       | gcloud secrets create TAVILY_API_KEY --data-file=- --replication-policy=automatic
printf '%s' '你的_BRAVE_SEARCH_API_KEY' | gcloud secrets create BRAVE_SEARCH_API_KEY --data-file=- --replication-policy=automatic

# 2. 上传本地 token.json 到 Cloud Shell（点击 Cloud Shell 右上角「更多 ⋮ -> 上传文件」上传 token.json 后执行）
gcloud secrets create GDRIVE_OAUTH_TOKEN_JSON --data-file=./token.json --replication-policy=automatic
rm -f ./token.json   # 写入 Secret Manager 后立即删除明文临时文件

# 3. （强烈推荐）为公网看板开启账号密码访问保护：
export DASHBOARD_AUTH_USER="admin"
printf '%s' '设置一个强密码' | gcloud secrets create DASHBOARD_AUTH_PASS --data-file=- --replication-policy=automatic
```

> 若后续需要更新某个密钥的值，使用 `gcloud secrets versions add <SECRET_NAME> --data-file=-` 即可。

### 第 3 步：一键构建镜像并部署 Service + 2 个 Jobs + 2 个定时调度
```bash
chmod +x deploy/deploy_cloud_run.sh
./deploy/deploy_cloud_run.sh
```

脚本会在云端通过 **Cloud Build** 自动构建镜像，并依次部署：
- Cloud Run Service `orange-intel-hub`（完成后终端打印公网 HTTPS 地址）
- Cloud Run Job `orange-intel-daily-job` & `orange-intel-monthly-cluster-job`
- Cloud Scheduler `orange-daily-morning-brief`（每天 `07:30 Asia/Shanghai`）& `orange-monthly-cluster-review`（每月 1 日 `09:00 Asia/Shanghai`）

### 第 4 步：上线验收（2 条命令）
```bash
# 1. 验证前端服务与 Drive API v3 SDK 状态
SERVICE_URL=$(gcloud run services describe orange-intel-hub --region="$REGION" --format='value(status.url)')
curl -fsS "${SERVICE_URL}/health"

# 2. 执行一次只读健康检查 Job，确认无头容器可直连 Google Drive 读写配置与归档
gcloud run jobs execute orange-intel-daily-job \
  --region="$REGION" \
  --args="-m,backend.cloud_job,--task,healthcheck" \
  --wait
```

---

## 方式 B：Windows 本机一键部署（安装 Google Cloud SDK 后）

```powershell
gcloud auth login
.\deploy\deploy_cloud_run.ps1 -ProjectId "你的GCP项目ID" -Region "europe-west1" -DashboardAuthUser "admin" -UploadSecrets
```

---

## 日常运维常用命令

| 场景 | 命令 |
|---|---|
| 手动立即触发一次早报采集 Job | `gcloud run jobs execute orange-intel-daily-job --region=europe-west1 --wait` |
| 手动触发一次 7 天自动归档 | `gcloud run jobs execute orange-intel-daily-job --region=europe-west1 --args="-m,backend.cloud_job,--task,auto-archive" --wait` |
| 手动触发月度聚类 Job | `gcloud run jobs execute orange-intel-monthly-cluster-job --region=europe-west1 --wait` |
| 查看每日采集 Job 实时日志 | `gcloud logging read 'resource.type="cloud_run_job" AND resource.labels.job_name="orange-intel-daily-job"' --limit=50 --format='value(textPayload)'` |

---

## 自动 CI/CD 管道（Cloud Build Trigger + 镜像自动清理）

后续代码合并至 `main` 后，可全自动完成：**拉取 `:latest` 层缓存构建（默认免费额度机型） → 运行 `pytest` 测试门禁 → 推送 `:$SHORT_SHA` 不可变镜像 → 滚动更新 Cloud Run Service → 同步更新 2 个 Jobs → `/health` 健康验收**，同时 Artifact Registry 自动仅保留最近 **2 个镜像** 控制存储费用。

### 一次性配置（在 Google Cloud Shell 执行，约 2 分钟）

1. **配置 Cloud Build 权限与 Artifact Registry 保留最近 2 个镜像策略**：
   ```bash
   export PROJECT_ID="你的GCP项目ID"
   export REGION="europe-west1"
   cd ~/orange-intel-hub
   git pull origin main
   chmod +x deploy/setup_cicd.sh
   ./deploy/setup_cicd.sh
   ```
2. **在 GCP 控制台绑定 GitHub 触发器（点几下即可）**：
   - 打开脚本输出的 Cloud Build Triggers 链接（或进入 **Cloud Build → Triggers → Create Trigger**）。
   - **Event**：选择 `Push to a branch`。
   - **Source**：连接 GitHub 仓库 `Chaoding1215/orange-intel-hub`。
   - **Branch**：填 `^main$`。
   - **Configuration**：选 `Cloud Build configuration file (yaml or json)`，路径保持默认 `cloudbuild.yaml`。
   - **Service account**：保持默认即可（`setup_cicd.sh` 已同时为 Cloud Build 传统 SA 与默认 Compute SA 授予部署权限）。
   - 点击 **Create** 完成。

### 快速回滚
每次自动发布均生成不可变 Revision，若新版本异常，可在 Cloud Run 控制台「Revisions」页或用命令秒级切回上一版本：
```bash
gcloud run revisions list --service=orange-intel-hub --region=europe-west1
gcloud run services update-traffic orange-intel-hub --region=europe-west1 --to-revisions=<上一个REVISION名称>=100
```

---

## 独立预发测试通道（Staging · 方案 1A，不碰 `main` 与生产数据）

当新功能尚不满足合并 `main` 的条件、但又想在任意电脑/手机浏览器测试**完整实时版前后端看板**（含所有读写操作）时，可使用独立的预发通道：

- **独立服务**：`orange-intel-hub-staging`（`min-instances=0`，空闲零费用；绝不影响正式服务 `orange-intel-hub` 与生产 Jobs）
- **独立镜像包**：`orange-intel-hub-staging`（与生产镜像 `orange-intel-hub` 在 Artifact Registry 中独立保留最近 2 个版本，互不顶掉）
- **独立数据目录**：默认绑定隔离的 Google Drive 目录 `orange-intel-hub-data-staging`（`1j535_FIqoE1I0unCu1wdT-aV7AVD1pu4`），亦可设为 `STAGING_STORAGE_BACKEND=local` 做纯临时沙箱；内置硬防线禁止误绑生产目录 `orange-intel-hub-data`
- **复用现有密钥**：自动复用 Secret Manager 中已有的 `GEMINI_API_KEY`、`GDRIVE_OAUTH_TOKEN_JSON`、`DASHBOARD_AUTH_PASS` 等，无需重复建密钥

### 一次性初始化（在 Google Cloud Shell 执行，约 2 分钟）

1. **拉取 `staging` 分支并运行初始化脚本**：
   ```bash
   export PROJECT_ID="你的GCP项目ID"
   export REGION="europe-west1"
   cd ~/orange-intel-hub
   git fetch origin && git checkout staging && git pull origin staging
   chmod +x deploy/setup_staging.sh
   ./deploy/setup_staging.sh
   ```
2. **绑定 `^staging$` 自动构建触发器（约 1 分钟）**：
   - 打开脚本输出的 Cloud Build Triggers 链接；
   - **Name**：`Push-to-staging-auto-deployment`；
   - **Event**：`Push to a branch`；
   - **Source**：`Chaoding1215/orange-intel-hub`；
   - **Branch**：填 `^staging$`；
   - **Configuration**：选 `Cloud Build configuration file`，路径填 **`cloudbuild.staging.yaml`**；
   - 点击 **Create** 即可。

### 日常预发测试闭环
1. 在任意特性分支开发完成后，推送到 `staging` 分支进行公网完整验收（完全不触碰 `main`）：
   ```bash
   git push origin HEAD:staging --force-with-lease
   ```
2. 等待约 2–3 分钟，打开固定的预发公网地址 `https://orange-intel-hub-staging-xxxx.run.app` 完整测试（看板顶部会显示 `orange-intel-hub-data-staging` 以区分正式版）。
3. 确认全部验收通过后，再将特性分支提 PR 合并至 `main` 发布正式版。

> **OAuth Refresh Token 长效提醒**：请确认生成该 OAuth2 客户端的 GCP 项目在「OAuth 同意屏幕 (OAuth consent screen)」处于 **In production（已发布）** 状态（若停留在 Testing 状态，Google 会令 Refresh Token 在 7 天后失效）。

