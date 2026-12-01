# 第三轮：稳健性改进（后台任务 / LLM 重试 / 单实例锁 / 滚动日志）— 2026-12-01

解压到 `D:\工作台\` 根目录覆盖。不包含也不修改 `.env`、`data\`、`output\`、`external\`、`.venv\`。
覆盖前的原文件备份在 `D:\工作台\_backup_20261201_b\`（保留原路径）。

## 1. 后台任务（任务中心）
- 新增 `src/workbench/jobs.py`：`JobManager` 负责：
  - 在后台线程运行任务，提供进度 `progress {current,total,text}`，支持协作式取消，并自动把日志里的密钥打码。
  - **按类型限并发**：采集 1、视频转写 1（批量转写和单条转写共用，避免抢 GPU）、简报 1、画像 1、单篇拆解 3。超出时返回 HTTP 409，并说明是哪个任务正在运行。
  - 对同一作品 / 同一博主重复点击会复用已在运行的任务，不会重复调用模型。
- **持久化**：`workbench.db` 新增 `jobs` 表，用 `PRAGMA user_version` 做版本化迁移（`SCHEMA_VERSION=1`，旧库启动时自动升级，只新增、不改旧表）。
  - 看板重启时，把上次没跑完的任务标记为 `interrupted`（已中断）。
  - 历史默认保留 200 条（`JOB_HISTORY_LIMIT`），超出自动清理；运行中的任务不会被清理。
- **异步接口**：在原接口的请求体里加 `"background": true`，就会立即返回任务记录（`job_id`）。不加时仍是原来的同步行为，测试和老调用方不受影响。适用接口：
  - `/api/digests/run`（dry_run 预览始终同步）
  - `/api/posts/{id}/analyze`
  - `/api/posts/{id}/transcribe`
  - `/api/creators/{id}/profile`
- 新增 `GET /api/jobs/{id}`。`/api/jobs` 的每条记录新增 `progress`、`params`、`cancellable` 字段；`/api/jobs/{id}/cancel` 可以取消任意类型的任务。
- **取消方式**：
  - 采集：直接结束 MediaCrawler 子进程。
  - 批量转写：在两个视频之间停下，已转写的保留，结果里带 `canceled: true`。
  - 画像：在两篇补齐的拆解之间停下。
  - 简报 / 单篇拆解：在调用模型前后的检查点停下，取消后不会写入半份结果。
  - 正在进行的那一次模型调用无法中途打断，会等它返回后再停。
- **前端**（`app.js` / `styles.css` / `index.html`）：
  - 生成简报、单篇拆解、视频转写、博主画像都改为后台运行。
  - 页面内横幅实时显示 “进行中：第 3/7 段 · 43%”，完成后自动刷新数据。
  - 任务中心显示带百分比的进度条，状态包括 终止中 / 已终止 / 已中断，总览卡片上也有终止按钮。
  - 轮询时只更新进度和日志，不再重绘卡片，所以不会重放入场动画。
  - 如果监听或调度已在其他窗口运行，会显示 “已在其他窗口运行（PID x）”。
- 命令行（CLI）仍是同步执行（`transcribe` / `analyze-post` / `profile-creator` / `digest`）。

## 2. LLM 自动重试（`llm_client.py`）
- 超时、连接错误、408/409/425/429 和 5xx 会自动重试：指数退避加抖动，并遵守 `Retry-After` / `retry-after-ms`。
- 400/401/403/404/422 直接失败，不重试。
- 关闭了 SDK 自带的重试，避免双重重试。
- `response_format` 被拒绝时的回退逻辑保留。
- 新增 `.env` 配置项（都有默认值，不填也能用）：
  - `LLM_MAX_RETRIES=3`
  - `LLM_RETRY_BASE_SECONDS=1.5`
  - `LLM_RETRY_MAX_SECONDS=30`
  - `LLM_TIMEOUT_SECONDS=90`
- 生效范围：简报、单篇拆解、博主画像。
- `pyproject.toml` / `uv.lock`：
  - 显式声明 `psutil`、`httpx`。这两个包本来就是 wxauto4 的依赖，版本不变，不需要额外下载。
  - `wxauto4`、`winotify` 加上 `sys_platform == 'win32'` 标记。
  - `uv.lock` 只改了 workbench 自身那一段，`uv lock --check` 通过。

## 3. 单实例锁（`instance_lock.py`）
- 微信监听和定时调度在启动前，各自获取跨进程锁文件 `data\locks\<名称>.lock`（用 O_EXCL 原子创建，记录 PID 和进程启动时间）。
- 用 psutil 判断持有锁的进程是否还活着：进程已退出、PID 被复用或锁文件损坏，都视为失效锁，自动清理。
- 覆盖的启动方式：
  - bat 2（`scheduler --with-wechat`）
  - `wechat-watch`
  - `scheduler`
  - 看板的监听开关和调度开关
- 重复启动时：
  - 命令行提示 “[已拦截] 微信监听已在运行 (PID x，来源 …)”，退出码 3。
  - 看板返回 409，并显示同样的提示。

## 4. 滚动日志（`logging_setup.py`）
- 日志写入 `output\logs\workbench.log`：UTF-8，单文件 5MB，保留 5 份（可通过 `LOG_DIR` / `LOG_MAX_BYTES` / `LOG_BACKUP_COUNT` 配置）。
- 命令行、看板、调度、监听共用这份日志；看板的 uvicorn 日志也接入这里，但每次请求的 access 行不写入文件。
- 所有日志处理器都挂了打码过滤器，会遮蔽：
  - `sk-…` 形式的密钥
  - `Bearer` 令牌
  - `api_key=` / `token=` / `cookie=` / `a1=` / `web_session=` 等键值
  - `X-Workbench-Token`、`WEWE_AUTH_CODE`
  - 当前配置的 `LLM_API_KEY` 原值
- 任务日志在入库前也会打码。

## 测试
- 新增 `tests/test_robustness.py`（32 个用例），覆盖：迁移、持久化与中断标记、并发与去重、取消（含子进程）、异步接口、重试策略、锁、日志打码与滚动。
- 新增 `tests/conftest.py`：测试日志写到临时目录，不写项目的 `output\logs`。
- 修复 `test_diagnose_wechat_reports_sandbox_desktop`：改用伪造的 `wxauto4` 模块，测试不再连接真实微信。

---

# 变更清单（前端重设计 + P0 安全修复）— 2026-12-01

解压到 `D:\工作台\` 根目录覆盖（路径相对项目根）。不包含也不修改 `.env`、`data\`、`output\`、`external\`。
覆盖前的原文件备份在 `D:\工作台\_backup_20261201\`。

## 前端（高级感重设计）
| 文件 | 说明 |
|---|---|
| `src/workbench/static/index.html` | 重写：侧边导航 4 视图 + Ctrl+K 命令面板 + 模型弹窗 + 阅读器；新增 `<meta name="wb-token">` 占位，由后端注入每次启动的令牌。 |
| `src/workbench/static/styles.css` | 重写：深色 / 浅色主题、玻璃卡片、极光背景、骨架屏、动效，支持 `prefers-reduced-motion`。 |
| `src/workbench/static/app.js` | 重写：原生 JS；所有请求自动带 `X-Workbench-Token`；`safeUrl()` 过滤链接；只在内容变化时重绘。 |
| `src/workbench/static/vendor/InterVariable.woff2` | 新增：Inter 可变字体（OFL 1.1）。 |

## 后端安全修复（其余 API 契约不变）
| 文件 | 说明 |
|---|---|
| `src/workbench/web.py` | `TrustedHostMiddleware`（仅 127.0.0.1 / localhost，及显式放行的主机）；所有非 GET 请求校验 Origin / Sec-Fetch-Site，并强制每次启动随机令牌 `X-Workbench-Token`（`secrets.compare_digest`）；`/` 改为注入令牌，并加 `no-store`、`X-Frame-Options: DENY`、`nosniff`、`no-referrer` 响应头；`check_bind_host()`：非本机地址默认拒绝启动；`0.0.0.0` 时浏览器打开 127.0.0.1。 |
| `src/workbench/config.py` | 新增 `DASHBOARD_ALLOW_REMOTE`（默认 false）和 `DASHBOARD_ALLOWED_HOSTS`。 |
| `src/workbench/runtime.py` | `test_llm_connection`：Base URL 与已保存的不同时，**绝不**回退使用已保存的 Key（必须显式填写；本机 Ollama 用占位 key）；本机判断改为解析 hostname（不再是子串匹配）。MediaCrawler 的 Cookie 改走环境变量。 |
| `src/workbench/media_sync.py` | 新增 `mediacrawler_launch_prefix()` 和 `WORKBENCH_MC_COOKIES` 引导程序（见下）。 |
| `src/workbench/db.py` | 新增 `sanitize_http_url()`；`upsert_creator_post` 入库时只保留 http(s) 链接（RSS 和 MediaCrawler 都经过这里）。 |
| `docker/docker-compose.yml` | `AUTH_CODE: ${WEWE_AUTH_CODE:?…}`，不再硬编码 `workbench123`，未设置时 compose 报错退出。 |
| `.env.example` | 新增 `DASHBOARD_ALLOW_REMOTE`、`DASHBOARD_ALLOWED_HOSTS`、`WEWE_AUTH_CODE`。 |
| `README.md` | Docker 启动改为 `docker compose --env-file ..\.env up -d`；新增“看板安全说明”。 |

**关于 MediaCrawler Cookie**：上游 MediaCrawler 只支持 `--cookies` 参数或 `config/base_config.py`，**不读环境变量**。所以这里用一个 `python -c` 引导程序：从 `WORKBENCH_MC_COOKIES` 取出 Cookie，写入 `config.COOKIES`，然后用 runpy 运行原 `main.py`（其 `--cookies` 默认值就是 `config.COOKIES`）。MediaCrawler 本身一行不改，命令行里也不再出现 Cookie。已用上游最新版的真实 `cmd_arg.parse_cmd` 验证过。不用 Cookie 登录时，启动命令与原来完全一致（`python main.py …`）。

## 测试
| 文件 | 说明 |
|---|---|
| `tests/test_security.py` | 新增 37 个用例：Host 拒绝、令牌、Origin / 跨站、每次启动令牌不同、LLM 密钥不外泄（含 HTTP 层）、绑定地址策略、远程放行、URL 入库过滤、Cookie 不进 argv、引导程序实测、compose / .env.example 检查。 |
| `tests/test_interactive_controls.py`、`tests/test_phase3_4.py` | TestClient 改为 `base_url=http://127.0.0.1:8765` 并带令牌头（适配新的安全中间件，断言不变）。 |

## 其他
- `scripts/demo_dashboard_mock.py`：用假数据预览看板（临时目录，不读 `.env`）。
- `REVIEW.md`：完整代码审查与 Spider_XHS 评估。

## 你需要做的
1. 用 Docker 跑 WeWe-RSS 的话：在 `.env` 里加 `WEWE_AUTH_CODE=<16 位以上随机串>`，然后用 `docker compose --env-file ..\.env up -d` 启动。注意 WeWe-RSS 原来的授权码会随之改变。
2. 重启看板（5_启动工作台网页看板.bat）并刷新浏览器页面（令牌每次启动都会变）。
3. 测试**新的** Base URL 时，需要在弹窗里填 API Key。
