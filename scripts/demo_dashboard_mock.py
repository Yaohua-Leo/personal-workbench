"""Usage: uv run python scripts/demo_dashboard_mock.py [port]

Run the dashboard with seeded mock data (box-only demo, never touches real data)."""
import sys, shutil, tempfile
from pathlib import Path
import uvicorn
from workbench.config import Settings
from workbench.db import WorkbenchDB
from workbench.runtime import ManagedJob
from workbench.web import create_app

root = Path(tempfile.mkdtemp(prefix="wbdemo_"))
s = Settings(_env_file=None, project_root=root, workbench_db_path=root/"data/workbench.db",
    wechat_digest_dir=root/"out/d", creator_report_dir=root/"out/c", audio_cache_dir=root/"data/a",
    llm_base_url="https://api.deepseek.com", llm_api_key="sk-demo-000000000000abcd", llm_model="deepseek-chat",
    wechat_listen_chats="R!co.,产品研发群,家人群", wechat_my_names="Leo")
db = WorkbenchDB(s.db_file); db.init_schema()
msgs = [("R!co.","Alice","@Leo 记得下午三点评审工作台需求"),("产品研发群","王工","v0.3 看板已部署到测试环境，大家帮忙回归一下"),
 ("产品研发群","Sun","周五前需要把 FTS5 检索的性能报告发我"),("家人群","妈妈","周末回家吃饭吗？"),("R!co.","Bob","收到，我来整理会议纪要"),
 ("产品研发群","李雷","[图片]"),("R!co.","Alice","附件：需求文档 v2.pdf")]
for i,(c,snd,t) in enumerate(msgs):
    db.insert_wechat_message(chat_name=c, sender=snd, content=t, msg_uid=f"m{i}", received_at=f"2026-12-01T1{i%10}:0{i}:00+08:00")
ids=[1,2]
db.save_hourly_digest(hour_start="2026-12-01T09:00:00", hour_end="2026-12-01T10:00:00",
  high_priority=[{"chat_name":"R!co.","sender":"Alice","reason":"@我 + 会议时间","action_item":"参加下午三点工作台需求评审","deadline":"今天 15:00","time":"10:00"},
                 {"chat_name":"产品研发群","sender":"Sun","reason":"明确待办","action_item":"周五前提交 FTS5 检索性能报告","deadline":"周五 18:00","time":"10:12"}],
  summaries=[{"chat_name":"R!co.","message_count":3,"summary":"Alice 提醒下午三点评审工作台需求，Bob 负责会议纪要。"},
             {"chat_name":"产品研发群","message_count":4,"summary":"v0.3 看板已上测试环境，需要大家回归；Sun 催 FTS5 性能报告。"}],
  message_count=7, markdown_path=str(root/"out/d/2026-12-01_10.md"), message_ids=ids)
db.save_hourly_digest(hour_start="2026-12-01T08:00:00", hour_end="2026-12-01T09:00:00", high_priority=[],
  summaries=[{"chat_name":"家人群","message_count":2,"summary":"妈妈问周末是否回家吃饭。"}], message_count=2, markdown_path="")
c1 = db.upsert_creator(platform="dy", creator_uid="u1", name="硬核AI实验室", profile_url="https://www.douyin.com/user/xxx")
c2 = db.upsert_creator(platform="bili", creator_uid="rss1", name="科技早报", profile_url="http://127.0.0.1:1200/bilibili/user/video/12345", fetch_mode="rsshub")
posts=[("本地大模型跑在 4090 上到底有多快？","实测 Qwen2.5-14B 在单卡上的推理速度，附完整部署流程与踩坑记录。",128000,3400,"video"),
 ("我用 Python 手搓了一个个人工作台","微信简报 + 博主追踪 + 全文检索，一个周末搞定。",56000,980,"video"),
 ("别再乱买显卡了","三分钟讲清楚显存、带宽和量化的关系。",230000,7800,"video"),
 ("AI 工具周报 第 42 期","本周值得关注的 8 个开源项目。",8200,120,"article")]
pids=[]
for i,(t,ct,lk,cm,mt) in enumerate(posts):
    pids.append(db.upsert_creator_post(creator_id=c1 if i<3 else c2, platform="dy" if i<3 else "bili", post_uid=f"p{i}", title=t, content=ct,
      post_url="https://www.douyin.com/video/1", media_type=mt, published_at=f"2026-11-2{i}T20:00:00", likes_count=lk, comments_count=cm, collects_count=lk//9,
      transcript="大家好，今天我们来实测一下……"*20 if i==0 else ""))
db.save_post_analysis(post_id=pids[0], title_hook="数字冲击 + 硬件信仰：『到底有多快』制造悬念", core_thesis="消费级显卡已足够跑 14B 模型日常使用",
  narrative_structure="悬念开场 → 实测数据 → 部署教程 → 踩坑总结", emotional_value="干货感 + 省钱的获得感", comment_pain_points=["求部署脚本","显存不够怎么办","Mac 能跑吗"],
  full_markdown="# 单篇拆解\n\n## Hook\n数字冲击\n\n## 结构\n1. 悬念\n2. 实测\n3. 教程\n\n> 评论区最关心的是**部署脚本**。", model_name="deepseek-chat")
db.save_creator_profile(creator_id=c1, window_post_count=3, topic_distribution={"硬件评测":5,"部署教程":3,"工具推荐":2,"观点输出":1},
  posting_cadence="每周 2~3 更，集中在周二/周五 20:00", hit_vs_flop_insights="带具体数字和实测的标题点赞是平均值的 3.2 倍；纯观点类表现最差。",
  full_markdown="# 博主纵向画像：硬核AI实验室\n\n## 选题分布\n- 硬件评测 45%\n- 部署教程 27%\n\n## 建议\n- 继续强化实测数据", model_name="deepseek-chat")
app = create_app(s)
rt = app.state.runtime
j = ManagedJob(job_id="a1b2c3d4e5", kind="crawl", title="[dy/creator] https://www.douyin.com/user/MS4w...", status="running")
for l in ["[MediaCrawler] 启动浏览器...","[MediaCrawler] 已登录，开始抓取博主主页","[MediaCrawler] 已获取 12/15 条作品"]: j.logs.append(l)
rt._jobs[j.job_id]=j
j2 = ManagedJob(job_id="f6e5d4c3b2", kind="transcribe", title="批量待转写视频", status="succeeded", finished_at="2026-12-01T10:20:00", result={"checked":4,"transcribed":2})
j2.logs.append("完成：检查 4 个视频，成功转写 2 个。"); rt._jobs[j2.job_id]=j2
port = int(sys.argv[1]) if len(sys.argv)>1 else 8765
uvicorn.run(app, host="127.0.0.1", port=port, log_level="warning")
