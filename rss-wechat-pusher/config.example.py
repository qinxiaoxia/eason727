# 复制此文件为 config.py 并填写你的配置

import json
import os

# 企业微信机器人 Webhook 地址（也可用环境变量 WECHAT_WEBHOOK）
WECHAT_WEBHOOK = os.getenv("WECHAT_WEBHOOK") or "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=xxx"

# 采集群机器人（可选）：与主群推送内容、格式完全一致；未配置则只发主群
# GitHub Secrets 任选其一：
#   WECHAT_WEBHOOK_COLLECTOR — 完整 webhook URL
#   WECHAT_COLLECTOR_BOT_ID  — 仅 key，自动拼成 .../webhook/send?key=
# WECHAT_COLLECTOR_BOT_SECRET 标准群 webhook 发送不用；留作对接/备注，勿提交仓库
WECHAT_WEBHOOK_COLLECTOR = (os.getenv("WECHAT_WEBHOOK_COLLECTOR") or "").strip()
_collector_bot_id = (os.getenv("WECHAT_COLLECTOR_BOT_ID") or "").strip()
if not WECHAT_WEBHOOK_COLLECTOR and _collector_bot_id:
    WECHAT_WEBHOOK_COLLECTOR = (
        f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_collector_bot_id}"
    )
WECHAT_COLLECTOR_BOT_SECRET = (os.getenv("WECHAT_COLLECTOR_BOT_SECRET") or "").strip()

# 监管机构预警推送时 @ 的成员 userid（群机器人 text 的 mentioned_list）
# GitHub Secret「WECHAT_REGULATORY_MENTION_USERIDS」：["wangxuyang","qinxiaoxia"] 或逗号分隔
def _parse_str_list_env(name: str, default=None):
    raw = (os.getenv(name) or "").strip()
    if raw:
        try:
            v = json.loads(raw)
            if isinstance(v, list):
                return [str(x).strip() for x in v if str(x).strip()]
        except json.JSONDecodeError:
            pass
        return [x.strip() for x in raw.split(",") if x.strip()]
    return list(default or [])


WECHAT_REGULATORY_MENTION_USERIDS = _parse_str_list_env(
    "WECHAT_REGULATORY_MENTION_USERIDS",
    ["wangxuyang", "qinxiaoxia"],
)

# WeWe RSS 地址（用于识别公众号来源，规则分类仅对公众号生效）
WEWE_RSS_URL = os.getenv("WEWE_RSS_URL") or "https://eason727.zeabur.app/feeds/all.atom"

# RSS 源配置：每项为 (feed_url, source_type)
# source_type: "wewe_rss" = 微信公众号（WeWe/SupSub），"rss" = 普通 RSS
# 环境变量 FEEDS_JSON 可覆盖，格式：[["url1","wewe_rss"],["url2","rss"]]
# 本地生成源（main.py 发现文件即自动追加）：
# - generate_yijinglab_feed.py → generated_feeds/yijinglab.xml（蚁景日报拆条）
# - generate_skylance_feed.py → generated_feeds/skylance.xml（Skylance 中文简报）
# Skylance：SKYLANCE_FEED_DISABLE / FORCE / LOOKBACK_DAYS / HTTP_PROXY / MAX_ITEMS
#
# 补源策略（2026-12）：
# 1) 突发快讯：BleepingComputer / The Hacker News / SecurityWeek
# 2) 金融·泄露赛道：DataBreaches（银行/支付实害常见）；监管/马会仍靠公众号+简报
# 3) THN/FreeBuf 噪声大 → 多归「网安新闻」走 soft digest_only；重大/重点赛道仍可抬升
# FreeBuf 在 Actions 易 405：设 FREEBUF_RSS_MIRROR，或只在 SupSub 里订、不单独写 URL
_feeds_json = os.getenv("FEEDS_JSON")
FEEDS = (
    [(u, t) for u, t in json.loads(_feeds_json)] if _feeds_json
    else [
        ("https://eason727.zeabur.app/feeds/all.atom", "wewe_rss"),
        # SupSub「全球金融行业网络安全事件」focus 合集（与全订阅可并存）
        ("https://supsub.net/feed/118f04b5-0c4b-4a3c-a139-73f582358aa1/focuses/864/rss", "wewe_rss"),
        ("https://www.helpnetsecurity.com/feed/", "rss"),
        ("http://hackernews.cc/feed", "rss"),
        ("https://api.anquanke.com/data/v1/rss", "rss"),
        ("https://www.4hou.com/feed", "rss"),
        ("http://securityaffairs.co/wordpress/feed", "rss"),
        # —— 高时效英文（跨国实害 / 停服）——
        ("https://www.bleepingcomputer.com/feed/", "rss"),
        ("https://feeds.feedburner.com/TheHackersNews", "rss"),
        ("https://www.securityweek.com/feed/", "rss"),
        ("https://www.darkreading.com/rss.xml", "rss"),
        ("https://isc.sans.edu/rssfeed.xml", "rss"),
        ("https://krebsonsecurity.com/feed/", "rss"),
        ("https://therecord.media/feed", "rss"),
        # —— 泄露/勒索专线（贴金融实害）——
        ("https://www.databreaches.net/feed/", "rss"),
        # —— 国内综合 ——
        ("https://www.secrss.com/rss", "rss"),
        ("https://www.hkcert.org/getrss/security-bulletin", "rss"),  # 香港电脑保安事故协调中心
        # FreeBuf：Actions 易 405，可设 FREEBUF_RSS_MIRROR 或改走 SupSub
        ("https://www.freebuf.com/feed/", "rss"),
        # 微步在线 / CNCERT：无公开标准 RSS → 请在 SupSub 订对应公众号或看官网栏目
    ]
)

# 定时推送（北京时间，定时档六类）：9:30 / 12:00 / 15:30 / 17:30（须与 zeabur-cron-trigger 一致）
# 9:30 用「昨 15:30～今 9:30」窗口；其余三档推「今天」未推稿
SCHEDULED_PUSH_TIMES = [(9, 30), (12, 0), (15, 30), (17, 30)]

# 定时档时间窗口（± 分钟）
SCHEDULED_WINDOW_MINUTES = 2

# 轮巡（仅「实时两类」）：北京 6、18 整点（12:00 改由定时档同跑实时+六类，避免双跑）
POLL_HOURS_BEIJING = (6, 18)
# 整点后若干分钟内视为本轮轮巡（容错 GitHub Actions 延迟）
POLL_WINDOW_MINUTES = 5

# 大模型分类 / 翻译（快模型）；IOC 提取见 LLM_IOC_MODELS
LLM_API_KEY = os.getenv("LLM_API_KEY") or ""
LLM_BASE_URL = os.getenv("LLM_BASE_URL") or "https://dashscope.aliyuncs.com/compatible-mode/v1"
LLM_MODEL = os.getenv("LLM_MODEL") or "qwen-plus"
# GitHub Secret「LLM_MODELS_JSON」示例：["qwen-plus"]
_llm_models_json = os.getenv("LLM_MODELS_JSON")
try:
    LLM_MODELS = json.loads(_llm_models_json) if _llm_models_json else []
except json.JSONDecodeError:
    LLM_MODELS = []
if not LLM_MODELS:
    LLM_MODELS = ["qwen-plus", "qwen-turbo"]

# 外文标题改写：用对话模型写成通顺中文，勿用 qwen-mt-*（直译容易机翻腔）
# GitHub Secret「LLM_TRANSLATE_MODELS_JSON」可覆盖；标题推送实际走 LLM_MODELS
_llm_translate_models_json = os.getenv("LLM_TRANSLATE_MODELS_JSON")
try:
    LLM_TRANSLATE_MODELS = json.loads(_llm_translate_models_json) if _llm_translate_models_json else []
except json.JSONDecodeError:
    LLM_TRANSLATE_MODELS = []
if not LLM_TRANSLATE_MODELS:
    LLM_TRANSLATE_MODELS = ["qwen-plus", "qwen-turbo"]

# 监管机构 IOC 提取；GitHub Secret「LLM_IOC_MODELS_JSON」示例：["qwen-plus"]
_llm_ioc_models_json = os.getenv("LLM_IOC_MODELS_JSON")
try:
    LLM_IOC_MODELS = json.loads(_llm_ioc_models_json) if _llm_ioc_models_json else []
except json.JSONDecodeError:
    LLM_IOC_MODELS = []
if not LLM_IOC_MODELS:
    LLM_IOC_MODELS = ["qwen-plus"]

# 跨源去重 / 跟进：规则召回 Top-K + LLM 终裁（same_event|followup|distinct）
# STORY_DEDUP_LLM=0 关闭模型终裁（仅规则快路径：同题/高置信中文转载）
# STORY_DEDUP_LLM_TOPK=5          每条新稿最多对照几条旧稿
# STORY_DEDUP_RECALL_SIM=0.35     召回相似度下限（宁多送模型）
# STORY_DEDUP_RULE_REPOST_SIM=0.82  中文改写转载规则快路径阈值

# 纯英文标题自动翻译为中文（需配置 LLM）
# 勿使用「数学专用」等不适配 NLP 的模型名做翻译，易拒答或重复输出
TRANSLATE_ENABLED = True

# 英文正文：抓取后生成中文摘要 HTML → 上传阿里云 OSS，企微只附外链
# 环境变量 TRANSLATE_BODY_ENABLED=0 关闭
TRANSLATE_BODY_ENABLED = os.getenv("TRANSLATE_BODY_ENABLED", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)
# 阿里云 OSS（GitHub Secrets 同名；桶需公共读或上传时对象 ACL public-read）
OSS_ACCESS_KEY_ID = os.getenv("OSS_ACCESS_KEY_ID") or ""
OSS_ACCESS_KEY_SECRET = os.getenv("OSS_ACCESS_KEY_SECRET") or ""
OSS_BUCKET = os.getenv("OSS_BUCKET") or ""
# 如 oss-cn-hangzhou.aliyuncs.com（不要带 https:// 也可）
OSS_ENDPOINT = os.getenv("OSS_ENDPOINT") or ""
# 对象前缀，默认 rss-summaries/
OSS_PREFIX = os.getenv("OSS_PREFIX") or "rss-summaries/"
# 公开访问前缀；留空则用 https://{bucket}.{endpoint}/
# 例：https://your-bucket.oss-cn-hangzhou.aliyuncs.com 或绑定的自定义域名
OSS_PUBLIC_BASE_URL = (os.getenv("OSS_PUBLIC_BASE_URL") or "").rstrip("/")
# 兼容旧名：若设了 TRANSLATE_VIEW_BASE_URL 且未设 OSS_PUBLIC_BASE_URL，上传后也用它拼链接
TRANSLATE_VIEW_BASE_URL = (os.getenv("TRANSLATE_VIEW_BASE_URL") or OSS_PUBLIC_BASE_URL or "").rstrip("/")

# 中文摘要可读预览（Workbuddy 等）：OSS 默认域名会强制下载，上传后调同事接口换成快照链接
# GitHub Secrets：SUMMARY_PREVIEW_BASE_URL / SUMMARY_PREVIEW_SHARECODE
# SUMMARY_PREVIEW_ENABLED=0 可关闭（企微仍发 OSS 原链）
SUMMARY_PREVIEW_ENABLED = os.getenv("SUMMARY_PREVIEW_ENABLED", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)
SUMMARY_PREVIEW_BASE_URL = (os.getenv("SUMMARY_PREVIEW_BASE_URL") or "").rstrip("/")
SUMMARY_PREVIEW_SHARECODE = (os.getenv("SUMMARY_PREVIEW_SHARECODE") or "").strip()

# 知识库归档到 OSS（kb/）；KB_ARCHIVE_ENABLED=0 关闭
OSS_KB_PREFIX = os.getenv("OSS_KB_PREFIX") or "kb/"
# 每日要点 PDF（briefs/）；DAILY_BRIEF_ENABLED=0 关闭；北京 18:00 轮巡后自动生成
OSS_BRIEF_PREFIX = os.getenv("OSS_BRIEF_PREFIX") or "briefs/"

# 漏洞信息推送收紧（仍入库；企微仅推「常用栈/办公/中间件」；高危词 alone 不够）
# VULN_PUSH_FILTER=0 关闭过滤；VULN_COMPONENT_WHITELIST 逗号追加常用组件词
VULN_PUSH_FILTER = os.getenv("VULN_PUSH_FILTER", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)
# 可选：覆盖默认组件白名单（列表）；不配则用 vuln_push_filter 内置（含 PHP/Spring/Nginx 等）
# VULN_COMPONENT_WHITELIST = ["php", "spring", "nginx"]

# 新闻/赛事/AI 四类：默认仅进每日 PDF；国家重点、重大AI、全国/顶级赛、重点赛道才发企微
# SOFT_CATEGORY_FILTER=0 关闭；SOFT_PUSH_EXTRA_KEYWORDS 逗号追加放行词
# 重点赛道（金融/交易/马会/博彩福彩；全球银行/博彩第一优先级可 LLM 抬升）→ 命中必须企微：
# WATCHLIST_LLM=0 可关闭模型抬升
# 推送门闩 LLM 终裁（规则粗筛后）：
#   VULN_PUSH_LLM=0          关闭漏洞推送模型终裁
#   VULN_CLASSIFY_LLM=0      关闭「是否真是漏洞通告」分类终裁（默认开；研究/侧信道只降不抬）
#   CAMPUS_CONTEST_LLM=0     关闭大学生/校园赛事模型兜底剔除（默认开）
#   MAJOR_INCIDENT_LLM=0     关闭重大事件口径模型终裁（默认开；规则过后再终裁降级，不抬升）
#   SOFT_PUSH_LLM=0          关闭软类例外（国家/AI/赛事）模型终裁
# WATCHLIST_FILTER=0 关闭；WATCHLIST_GLOBAL=0 退回仅港内地；WATCHLIST_EXTRA_KEYWORDS 追加
SOFT_CATEGORY_FILTER = os.getenv("SOFT_CATEGORY_FILTER", "1").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)

# 跨源同事件去重：STORY_DEDUP_LLM=0 关闭关系 LLM（默认开）；
# STORY_DEDUP_SIM_RATIO 默认 0.68；STORY_DEDUP_RULE_SAME_SIM 默认 0.95（仅几乎同标题才规则直接去重，其余交 LLM）
# 批次按发稿时间升序处理，同事件保留最先发稿
# 跟进须 LLM 确认「同一原事件 + 实质进展」（扩大/扭转/因事件的防御响应），禁止同类新闻冒充跟进

# 公众号噪声：规则未命中时用分类模型复核是否属网安/AI 情报（见 classifier.exclusion_reason）
# 环境变量 NOISE_LLM_REVIEW=0 关闭；=all 时对全部 RSS 源复核
NOISE_LLM_REVIEW = os.getenv("NOISE_LLM_REVIEW", "").strip().lower() not in ("0", "false", "no", "off")
