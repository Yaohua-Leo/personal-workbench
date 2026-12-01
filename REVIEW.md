# 个人工作台：代码审查 + Spider_XHS 评估

## 一、按优先级排序的优化清单

### P0：安全 —— ✅ 第 1–5 项已在 2026-12-01 修复（详见 CHANGES.md）
1. **看板没有鉴权，也没有 Host / Origin 校验**（`src/workbench/web.py` 中的 `create_app`）。默认绑定 127.0.0.1 没问题，但：
   - **DNS rebinding**：恶意网页可以把域名解析到 127.0.0.1，然后读取 `/api/status`、`/api/wechat/messages`（聊天记录）。更严重的是可以调用 `POST /api/settings/llm/test`：传入自己的 `base_url` 并把 `api_key` 留空，`runtime.test_llm_connection` 就会用 `.env` 里已保存的密钥去请求攻击者的地址，**密钥会被发出去**。
   - **CSRF**：不带 body 的 POST（如 `/api/wechat/watch/stop`、`/api/rss/sync`、`/api/media/sync`、`/api/scheduler/stop`、`/api/wechat/check`）可以被任意网页用表单触发。
   - 修复方法：加 `TrustedHostMiddleware(allowed_hosts=["127.0.0.1","localhost"])`；所有写操作校验 `Origin`，或者要求一个启动时生成的随机 token（例如 `X-Workbench-Token`，由 index.html 注入）；`llm/test` 在 base_url 和已保存的不一致时，必须显式传入 key，不能回退用已保存的密钥。
2. **`DASHBOARD_HOST` 可以改成 0.0.0.0**（`config.py`）。这样局域网里任何人都能读微信消息、改 `.env`。建议非回环地址时拒绝启动，或者强制开启 token。另外 `run_dashboard` 在 0.0.0.0 时会打开 `http://0.0.0.0:…`，应改为打开 127.0.0.1。
3. **XSS：`post_url` 直接放进 href**（旧 `app.js`）。RSS / 爬虫数据不可信，可能是 `javascript:` 链接。新前端已经用 `safeUrl()` 修掉；后端在 `rss_ingest.py` / `media_sync.py` 入库时也建议只保留 http(s)。
4. **Cookie 通过命令行参数传给 MediaCrawler**（`runtime.start_crawl_job` 的 `--cookies`），任务管理器 / 进程列表里能看到。建议改为环境变量或临时文件（用完即删）。
5. `docker/docker-compose.yml` 中 WeWe-RSS 的 `AUTH_CODE: workbench123` 是弱默认值，应改为从 `.env` 读取（`${WEWE_AUTH_CODE}`）。

### P1：健壮性与架构
6. **耗时接口是同步执行的**：`/api/digests/run`、`/api/posts/{id}/analyze`、`/api/posts/{id}/transcribe`，特别是 `/api/creators/{id}/profile`。`analyze_missing=True` 时会在一个 HTTP 请求里串行调用 LLM 最多 30 次，几分钟没有进度，网络一抖就整个失败。建议统一走 `WorkbenchRuntime` 的 Job 机制（立即返回 job_id，前端轮询），复用现有的 `ManagedJob` 和日志。
7. **Job 管理**（`runtime.py`）：`_jobs` 字典无限增长，进程重启后历史全部丢失；批量转写任务无法取消（`cancel_job` 只处理 subprocess）；没有并发限制，两个 MediaCrawler 同时跑会抢浏览器和 sqlite。建议把任务持久化到一张 `jobs` 表，同类任务互斥，设置 maxlen。
8. **同时只能有一个监听实例**：`2_…bat`（`scheduler --with-wechat`）和看板里的“启动监听”可以同时运行，会出现两个 wxauto4 抢 UI 自动化，还会跑两套 APScheduler，导致重复简报（虽然 `UNIQUE(hour_start,hour_end)` 能挡住一部分）。建议用文件锁或 PID 文件（`data/.watcher.lock`）做单实例。
9. **LLM 调用没有重试和退避**（`llm_client.py`）。你的网络不稳，建议用 `max_retries` 加指数退避，对 429/5xx 自动重试，再加一个总超时；`parse_json_object` 失败时把原文落盘，方便排查。
10. **依赖声明不完整**：`wechat_watcher.py` 用了 `psutil`，`rss_ingest.py` 用了 `httpx`，但 `pyproject.toml` 没写（现在是靠 wxauto4 / openai 间接装上的）。`wxauto4`、`winotify` 应加 `; sys_platform == 'win32'` 标记，否则在非 Windows 上 `uv sync` 会失败。
11. `db.connect()` 每次连接都执行 `PRAGMA journal_mode=WAL`。WAL 是持久化设置，只需在 `init_schema` 里设一次；`create_app` 每次都调用 `init_schema` 也可以加版本号，改成迁移（`PRAGMA user_version`）。

### P2：可观测性与体验
12. **日志**：只有 CLI 的 `basicConfig` 输出到控制台；看板和 bat 一关窗口日志就没了。建议加 `RotatingFileHandler` 写到 `data/logs/workbench.log`；MediaCrawler 子进程的输出也同时写一份到文件。
13. **启动体验**：`4_抓取抖音指定博主.bat` 把博主 URL 写死了，应改为从 `.env` 或参数读取。可以加一个 `0_首次安装.bat`（`uv sync` + 复制 `.env.example` + 检查 Node / MediaCrawler 是否存在）。看板启动时，如果端口被占用应给出中文提示。
14. **Git**：仓库还没有任何 commit。建议先提交一次，并确认 `.gitignore` 已覆盖 `.env`、`data/`、`external/`（已覆盖）。
15. **测试**：现在 24 个测试都通过，但缺少：前端冒烟（Playwright 打开 `/` 无 console error）、`update_env_file` 不破坏其他键、`test_llm_connection` 的安全行为、并发 crawl 的互斥、`safeUrl` / 入库 URL 过滤。可以加 `ruff` 和 `pytest -q` 的 pre-commit。
16. **性能**：`/api/posts` 每次都返回全文 `content` 和 `analysis_markdown`，列表页可以只返回摘要字段，详情按需取；`/api/wechat/messages` 可以加分页（游标 `id < ?`）。

## 二、Spider_XHS 能否接入

**仓库**：https://github.com/cv-cat/Spider_XHS
- 约 8.6k star、1.47k fork，最后推送于 2026-10-22（UTC+8）。
- 语言为 Python + Node.js（签名用 JS，通过 PyExecJS 运行，需要 Node 20+）。
- 依赖：curl_cffi、PyExecJS、requests、loguru、openpyxl、opencv-python、numpy、qrcode 等。

**它能做什么**：逆向了小红书 PC 端和创作者平台的签名（x-s / x-t / x-s-common 等），并封装成 API：
- 笔记详情（无水印图片和视频）
- 用户主页的全部笔记，以及喜欢、收藏的笔记
- 搜索笔记和用户
- 评论（一级和全部）
- 扫码、手机验证码或 Cookie 登录
- 另外还有私信、直播、创作者平台发布、蒲公英 KOL 数据

用法例如 `XHS_Apis(XHSPcAuth.from_cookie(c)).bootstrap().get_user_all_notes(url)`，`spider/spider.py` 可以导出 Excel 或媒体文件。

**许可与风险**：
- README 徽章标的是 MIT，但仓库根目录**没有 LICENSE 文件**，README 还声明“仅供学习交流，禁止任何商业化行为”，许可状态不清晰。自用学习问题不大，不要拿去商用或再分发。
- 抓取违反小红书用户协议。签名逆向随时可能失效（项目更新频繁就说明经常失效），账号有被风控或封禁的风险。建议用小号，控制频率，不要用私信、发布这类会写入平台的接口。

**和现有方案对比**：
- 工作台里的小红书**已经接好了**：`media_sync.py` 里的 `PLATFORM_SPECS["xhs"]` 会读取 MediaCrawler 的 `xhs_note` / `xhs_note_comment` 表，看板采集页也有“小红书 xhs”按钮。
- 也就是说，MediaCrawler 已经覆盖了小红书博主主页、单条详情、关键词搜索和评论。
- Spider_XHS 的优势：纯 HTTP，不开浏览器，速度快、资源占用小；能取无水印媒体；接口更全。
- Spider_XHS 的劣势：要额外装 Node；签名逆向比 MediaCrawler 的浏览器方案更容易失效；数据结构不同，需要自己写映射。

**如果接入，怎么接（和 MediaCrawler 同构）**：
1. 目录：`external/Spider_XHS/`（已被 `.gitignore` 忽略），并用独立 venv（`external/Spider_XHS/.venv`），避免 curl_cffi、opencv 污染主环境。
2. 适配层：新建 `src/workbench/xhs_spider_sync.py`。用子进程调用一个小脚本 `scripts/xhs_spider_runner.py`（运行在 Spider_XHS 的 venv 里），输出 JSON Lines；主进程读取后映射到 `db.upsert_creator` 和 `db.upsert_creator_post`（字段：note_id → post_uid，title/desc → title/content，liked_count/comment_count/collected_count/share_count，type=video → media_type，评论 → top_comments）。
3. 运行时：`runtime.start_crawl_job` 加一个 `engine` 参数（`mediacrawler` | `spider_xhs`），复用 ManagedJob 的日志和取消；`media_sync.mediacrawler_python_executable` 也照此再写一个。
4. 配置：`.env` 加 `SPIDER_XHS_DIR`、`XHS_COOKIES`（只放 `.env`，并用环境变量传给子进程，不要放进命令行参数）。
5. 入口：新增 `6_抓取小红书博主（Spider_XHS）.bat`，内容为 `call scripts\run_workbench.bat crawl --platform xhs --engine spider_xhs --creator-id "%XHS_URL%"`；看板采集页在选择小红书时显示“引擎”切换。

**建议：现在先不接，以后按需再接。**
- 理由一：MediaCrawler 已经能覆盖小红书的博主、详情、搜索和评论，而工作台的主要瓶颈在 P0 安全和 P1 任务机制。
- 理由二：多一套逆向依赖，就多一个经常坏的点。
- 下一步：先用现有的“采集博主 → 小红书 xhs”实际跑一次。如果 MediaCrawler 的小红书经常失败、太慢，或者你需要无水印媒体，再按上面 1–5 步做一个可选引擎，大约 1–2 天，其中映射和测试是主要工作量。
