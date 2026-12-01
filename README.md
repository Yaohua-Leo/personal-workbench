# 本地 AI 工作台（Phase 1 ~ Phase 4 全功能）

基于「双路采集 + 本地统一 SQLite 存储 + 纯 Python 调度（`APScheduler`）+ OpenAI 兼容接口 + FastAPI 本地双栏看板」构建的个人 AI 工作台。

## 功能概览

- **第一阶段（数据底座与采集）**：`data/workbench.db`（SQLite WAL + `trigram` FTS5 全文索引）、`wxauto4` 微信 4.x 实时监听、`NanmiCoder/MediaCrawler` 7 平台深度采集与高赞评论同步。
- **第二阶段（微信去噪与每小时 AI 简报）**：规则去噪 + `@我`/待办识别 + OpenAI 兼容接口结构化简报 + Markdown 归档 + Windows 弹窗提醒 + `APScheduler` 整点调度。
- **第三阶段（轻量追更 + CUDA 视频转写 + 博主 Map/Reduce 分析）**：
  - [docker/docker-compose.yml](docker/docker-compose.yml)：一键启动 `RSSHub`（端口 `1200`）与 `WeWe-RSS`（端口 `4000`）
  - [rss_ingest.py](src/workbench/rss_ingest.py)：支持 RSS 2.0 / Atom / JSON Feed 同步
  - [video_asr.py](src/workbench/video_asr.py)：优先提取视频字幕，无字幕时自动提取音轨并调用 CUDA `faster-whisper` 转写
  - [creator_analyzer.py](src/workbench/creator_analyzer.py)：单篇拆解（Map：Hook / 论点 / 结构 / 情绪 / 评论痛点）+ 博主纵向画像（Reduce：选题分布 / 节奏 / 爆款差异）与 Markdown 归档
- **第四阶段（双栏本地 Web 看板）**：[web.py](src/workbench/web.py) 提供 FastAPI + 双栏网页看板（左栏微信简报与强提醒，右栏博主动态、转写与一键深度画像，顶部全局 FTS5 检索）。

## Windows 一键启动脚本

双击根目录脚本即可运行：

- [启动工作台菜单.bat](启动工作台菜单.bat)
- [1_微信连接自检.bat](1_微信连接自检.bat)
- [2_启动微信监听与每小时简报.bat](2_启动微信监听与每小时简报.bat)
- [3_立即生成微信简报.bat](3_立即生成微信简报.bat)
- [4_抓取抖音指定博主.bat](4_抓取抖音指定博主.bat)
- [5_启动工作台网页看板.bat](5_启动工作台网页看板.bat)

## Docker 轻量追更（可选）

```powershell
cd d:\工作台\docker
# 先在项目根目录 .env 中设置 WEWE_AUTH_CODE=<你的随机授权码>
docker compose --env-file ..\.env up -d
```

启动后可在看板右上角点击 `+ 添加 RSS 源`，或通过命令行订阅并同步：

```powershell
uv run workbench add-rss --name "某B站UP主" --url "http://127.0.0.1:1200/bilibili/user/video/12345"
uv run workbench sync-rss
```

## 常用命令行

```powershell
# 查看状态与统计
uv run workbench status

# 微信简报（预览 / 正式生成）
uv run workbench digest --dry-run
uv run workbench digest

# 视频字幕提取或 CUDA 转写
uv run workbench transcribe --limit 5

# 单篇拆解 & 博主纵向画像
uv run workbench analyze-post --post-id 1
uv run workbench profile-creator --creator-id 1 --window 30

# 启动本地双栏网页看板（默认 http://127.0.0.1:8765）
uv run workbench dashboard

# 运行全部测试
uv run pytest -v
```

## 看板安全说明

- 看板只接受 Host 为 `127.0.0.1` / `localhost` 的请求（防 DNS rebinding）。
- 所有写操作（POST / PUT）必须带每次启动随机生成的令牌 `X-Workbench-Token`（网页会自动带上），并校验 Origin（防 CSRF）。看板重启后需要刷新网页。
- 默认拒绝在 `0.0.0.0` 等非本机地址上启动；确需局域网访问时，在 `.env` 中设置 `DASHBOARD_ALLOW_REMOTE=true` 和 `DASHBOARD_ALLOWED_HOSTS=<你的局域网 IP>`。
- 「测试模型连通性」时，如果 Base URL 与已保存的不同，必须手动填写 API Key，不会把已保存的密钥发往新地址。
- MediaCrawler 的 Cookie 通过环境变量 `WORKBENCH_MC_COOKIES` 传给子进程，不出现在命令行参数里。

## 后台任务、日志与单实例
- 看板里的生成简报、单篇拆解、视频转写、博主画像都在后台运行，可以在「任务中心」查看进度或终止。任务记录保存在 `workbench.db` 的 `jobs` 表里，看板重启后，没跑完的任务会显示为“已中断”。
- 日志写在 `output\logs\workbench.log`（自动滚动，密钥和 Cookie 会打码）。排查问题时先看这里。
- 微信监听和定时调度同一时间只能有一个实例：如果 bat 2 已经在运行，看板或第二个窗口会提示“已在运行 (PID x)”。进程意外退出后留下的锁会自动清理。
- LLM 调用遇到超时、429、5xx 会自动重试，参数见 `.env.example` 里的 `LLM_MAX_RETRIES` 等配置项。
