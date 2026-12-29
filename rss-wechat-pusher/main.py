#!/usr/bin/env python3
"""
RSS 推送到企业微信机器人
- 静默：北京每天 20:00–次日 6:00 不推送（实时与定时均不推，拉取入库照常）
- 实时两类（监管预警、重大事件）：北京 6、18 整点轮巡 + 9:30/12:00/15:30/17:30 定时同推；夜间发布的在次日 6:00 后非静默时段补推
- 定时六类（漏洞/网安新闻/赛事/其他 + AI行业资讯 + AI与信息安全技术）：9:30 档用「昨 15:30～今 9:30」时间窗；12:00/15:30/17:30 与手动 --push-now 仅「今天」稿（北京日期）
- 去重：已写入 pushed 的链接不再推送
- 全量：`--push-all-now`；临时含昨天：`--push-now --with-yesterday`
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone, timedelta
from pathlib import Path

import feedparser
import requests
from bs4 import BeautifulSoup

try:
    from config import (
        WECHAT_WEBHOOK,
        WECHAT_WEBHOOK_COLLECTOR,
        FEEDS,
        SCHEDULED_PUSH_TIMES,
        SCHEDULED_WINDOW_MINUTES,
        POLL_HOURS_BEIJING,
        POLL_WINDOW_MINUTES,
    )
    from classifier import (
        classify,
        major_incident_priority,
        REALTIME_CATEGORIES,
        TIMED_PUSH_CATEGORIES,
        is_regulatory_ioc_alert,
        exclusion_reason,
    )
except ImportError:
    import json
    import os
    webhook = os.getenv("WECHAT_WEBHOOK")
    feeds_json = os.getenv("FEEDS_JSON")
    if webhook and feeds_json:
        WECHAT_WEBHOOK = webhook
        WECHAT_WEBHOOK_COLLECTOR = (os.getenv("WECHAT_WEBHOOK_COLLECTOR") or "").strip()
        _cid = (os.getenv("WECHAT_COLLECTOR_BOT_ID") or "").strip()
        if not WECHAT_WEBHOOK_COLLECTOR and _cid:
            WECHAT_WEBHOOK_COLLECTOR = (
                f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={_cid}"
            )
        FEEDS = [(u, t) for u, t in json.loads(feeds_json)]
        SCHEDULED_PUSH_TIMES = [(9, 30), (12, 0), (15, 30), (17, 30)]
        SCHEDULED_WINDOW_MINUTES = 5
        POLL_HOURS_BEIJING = (6, 18)
        POLL_WINDOW_MINUTES = 5
        from classifier import (
            classify,
            major_incident_priority,
            REALTIME_CATEGORIES,
            TIMED_PUSH_CATEGORIES,
            is_regulatory_ioc_alert,
            exclusion_reason,
        )
    else:
        print("请复制 config.example.py 为 config.py 并填写配置")
        sys.exit(1)

# 本机生成的补充源（定时 workflow 先跑 generate_*_feed.py）
FEEDS = list(FEEDS)
# 线上 FEEDS_JSON 可能仍写着旧 focus；统一换成当前合集，并去掉已停用源
_SUP_SUB_FOCUS_OLD = (
    "https://supsub.net/feed/118f04b5-0c4b-4a3c-a139-73f582358aa1/focuses/655/rss"
)
_SUP_SUB_FOCUS_NEW = (
    "https://supsub.net/feed/118f04b5-0c4b-4a3c-a139-73f582358aa1/focuses/864/rss"
)
_HKCERT_RSS_NEW = "https://www.hkcert.org/getrss/security-bulletin"


def _normalize_feeds(feeds):
    out = []
    seen = set()
    for url, source_type in feeds:
        u = (url or "").strip()
        st = source_type
        if "focuses/655/" in u:
            u = _SUP_SUB_FOCUS_NEW
            st = "wewe_rss"
        low = u.lower().rstrip("/")
        if low.endswith("hkcert.org/rss"):
            u = _HKCERT_RSS_NEW
            st = "rss"
        key = u.rstrip("/")
        if not u or key in seen:
            continue
        seen.add(key)
        out.append((u, st))
    if _SUP_SUB_FOCUS_NEW.rstrip("/") not in seen:
        out.append((_SUP_SUB_FOCUS_NEW, "wewe_rss"))
    return out


FEEDS = _normalize_feeds(FEEDS)
_gen_dir = Path(__file__).resolve().parent / "generated_feeds"
for _gen_name, _ in (
    ("yijinglab.xml", "蚁景日报"),
    ("skylance.xml", "Skylance简报"),
):
    _gen_path = _gen_dir / _gen_name
    if _gen_path.is_file():
        _gen_url = f"file://{_gen_path.resolve()}"
        if _gen_url not in {u for u, _ in FEEDS}:
            FEEDS.append((_gen_url, "rss"))

# 数据库路径：CI 下用仓库内文件（可持久化），本地用用户目录
if os.getenv("CI") and os.getenv("GITHUB_WORKSPACE"):
    DB_DIR = Path(os.getenv("GITHUB_WORKSPACE")) / "rss-wechat-pusher"
    DB_PATH = DB_DIR / "rss_push.db"
else:
    DB_DIR = Path(os.path.expanduser("~/.rss-wechat-pusher"))
    DB_DIR.mkdir(exist_ok=True)
    DB_PATH = DB_DIR / "rss_push.db"
# 企业微信 markdown 单条上限 4096 字节（中文约 3 字节/字），超长自动分片
MAX_CONTENT_BYTES = int(os.getenv("WECHAT_MAX_BYTES", "3800"))


def init_db(conn):
    """初始化数据库"""
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS articles (
            link TEXT PRIMARY KEY,
            title TEXT,
            summary TEXT,
            category TEXT,
            incident_priority TEXT,
            author TEXT,
            source_url TEXT,
            published_str TEXT,
            first_seen_at TEXT
        );
        CREATE TABLE IF NOT EXISTS pushed (
            link TEXT PRIMARY KEY,
            pushed_at TEXT,
            push_type TEXT
        );
        CREATE TABLE IF NOT EXISTS meta (
            k TEXT PRIMARY KEY,
            v TEXT
        );
        CREATE TABLE IF NOT EXISTS excluded (
            link TEXT PRIMARY KEY,
            title TEXT,
            reason TEXT,
            author TEXT,
            source_url TEXT,
            published_str TEXT,
            excluded_at TEXT
        );
        CREATE TABLE IF NOT EXISTS feedback (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            link TEXT NOT NULL,
            label TEXT NOT NULL,
            note TEXT,
            who TEXT,
            created_at TEXT NOT NULL,
            title_snap TEXT,
            category_snap TEXT,
            push_type_snap TEXT
        );
    """)
    conn.commit()
    _migrate_articles_schema(conn)
    try:
        from ops_common import ensure_feedback_table

        ensure_feedback_table(conn)
    except Exception:
        pass


def _migrate_articles_schema(conn):
    """为旧库补充 incidents 优先级、情报库扩展列等。"""
    cur = conn.execute("PRAGMA table_info(articles)")
    cols = {row[1] for row in cur.fetchall()}
    alters = []
    if "incident_priority" not in cols:
        alters.append("ALTER TABLE articles ADD COLUMN incident_priority TEXT")
    # 长期情报库字段（JSON 文本列，少表好迁）
    for col in (
        "title_zh",
        "summary_zh",
        "summary_url",
        "tags_json",
        "cves_json",
        "iocs_json",
        "entities_json",
    ):
        if col not in cols:
            alters.append(f"ALTER TABLE articles ADD COLUMN {col} TEXT")
    for sql in alters:
        conn.execute(sql)
    if alters:
        conn.commit()


def get_known_links(conn):
    """已入库的文章链接"""
    cur = conn.execute("SELECT link FROM articles")
    return {row[0] for row in cur.fetchall()}


def get_known_article_meta(conn):
    """已入库文章的分类与优先级，用于跳过重复 LLM 分类。"""
    cur = conn.execute("SELECT link, category, incident_priority FROM articles")
    return {row[0]: (row[1] or "", row[2]) for row in cur.fetchall()}


def get_excluded_links(conn):
    """已规则剔除、不再处理的链接。"""
    cur = conn.execute("SELECT link FROM excluded")
    return {row[0] for row in cur.fetchall()}


def _exclude_noise_items(conn, items):
    """推送前再次剔除噪声（覆盖已入库的历史稿），并写入 excluded。"""
    if not items:
        return []
    kept = []
    batch = []
    now = datetime.now().isoformat()
    for item in items:
        title = item.get("title") or ""
        author = item.get("author") or ""
        summary = item.get("summary") or ""
        link = item.get("link") or ""
        if not link:
            continue
        st = item.get("source_type") or _source_type_for_feed_url(item.get("source_url") or "")
        reason = exclusion_reason(author, title, summary, st)
        # 规则未点名校园时，赛事类或像赛事的稿再走模型兜底
        if not reason:
            from classifier import should_block_campus_contest

            if should_block_campus_contest(title, summary, item.get("category") or ""):
                reason = "校园赛事"
        if reason:
            batch.append((link, title, reason, author, item.get("source_url") or "", item.get("published_str") or "", now))
        else:
            kept.append(item)
    if batch:
        conn.executemany(
            """INSERT OR IGNORE INTO excluded
               (link, title, reason, author, source_url, published_str, excluded_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            batch,
        )
        conn.commit()
        print(f"推送前剔除噪声 {len(batch)} 条", flush=True)
    return kept


def _recent_wechat_titles_for_dedup(conn, days: int = 14, limit: int = 800):
    """
    仅「已发企微」标题作跨源去重 prior（realtime/scheduled）。
    不用 digest_only/未推/误杀的 dedup_skip，避免「仅入库未推」把可推重大事件打死。
    返回 ([(title, link), ...], {link: summary}, {link: published_str})
    """
    days = max(1, min(int(days or 14), 60))
    limit = max(100, min(int(limit or 800), 2000))
    def _expand_prior_rows(rows):
        titles = []
        summaries = {}
        published = {}
        for r in rows:
            orig = (r[0] or "").strip()
            zh = (r[1] or "").strip() if len(r) > 1 else ""
            link = r[2] if len(r) > 2 else ""
            summary = (r[3] or "")[:1200] if len(r) > 3 else ""
            pub = (r[4] or "")[:19] if len(r) > 4 else ""
            if not link:
                continue
            # 中文改写和英文原文都进 prior，避免只拿一侧对不上
            seen = set()
            for t in (zh, orig):
                if t and t not in seen:
                    seen.add(t)
                    titles.append((t, link))
            summaries[link] = summary
            if pub:
                published[link] = pub
        return titles, summaries, published

    try:
        # 同时取 title_zh 与原文，跨中英/改写标题对照
        cur = conn.execute(
            f"""SELECT a.title, IFNULL(a.title_zh, ''),
                       a.link, IFNULL(a.summary, ''), IFNULL(a.published_str, '')
                FROM articles a
                INNER JOIN pushed p ON a.link = p.link
                WHERE a.title IS NOT NULL AND a.title != ''
                  AND p.push_type IN ('realtime', 'scheduled')
                  AND (
                    substr(IFNULL(p.pushed_at,''),1,10) >= date('now', '-{days} days')
                    OR substr(IFNULL(a.published_str,''),1,10) >= date('now', '-{days} days')
                  )
                ORDER BY p.pushed_at DESC
                LIMIT {limit}"""
        )
        return _expand_prior_rows(cur.fetchall())
    except Exception:
        try:
            cur = conn.execute(
                """SELECT a.title, IFNULL(a.title_zh, ''),
                          a.link, IFNULL(a.summary, ''), IFNULL(a.published_str, '')
                   FROM articles a
                   INNER JOIN pushed p ON a.link = p.link
                   WHERE p.push_type IN ('realtime', 'scheduled')
                     AND a.title IS NOT NULL AND a.title != ''
                   ORDER BY p.pushed_at DESC LIMIT 800"""
            )
            return _expand_prior_rows(cur.fetchall())
        except Exception:
            return [], {}, {}


def _repair_false_dedup_skips(conn) -> int:
    """
    清掉近 2 日被误标的 dedup_skip（尤其 Skylance 重大事件），便于本轮重新进入推送队列。
    仅删 push_type=dedup_skip，不改 articles。
    """
    try:
        cur = conn.execute(
            """DELETE FROM pushed
               WHERE push_type = 'dedup_skip'
                 AND pushed_at >= datetime('now', '-2 days')
                 AND (
                   link LIKE '%skylancesecurity.com%'
                   OR link IN (
                     SELECT a.link FROM articles a
                     WHERE a.category IN ('重大安全事件', '监管机构预警')
                       AND IFNULL(a.first_seen_at,'') >= datetime('now', '-2 days')
                   )
                 )"""
        )
        n = cur.rowcount if cur.rowcount is not None else 0
        conn.commit()
        if n:
            print(f"[去重] 已清除近 2 日可疑 dedup_skip {n} 条，等待重推", flush=True)
        return int(n or 0)
    except Exception as e:
        print(f"[去重] 清除误杀 dedup_skip 失败: {e}", flush=True)
        return 0


def _dedupe_cross_source(conn, items):
    """
    跨网站同一事件只推一条：与近两周「已发企微」标题 + 本批次互比。
    批次按发稿时间升序；LLM 判同事件则去重，保留最先发稿；
    纯转载 → pushed(dedup_skip)；实质跟进稿保留并带 _followup_of_*。
    """
    if not items:
        return []
    from story_dedup import dedupe_items_keep_first

    prior, prior_sums, prior_pubs = _recent_wechat_titles_for_dedup(conn, days=14)

    kept, dropped = dedupe_items_keep_first(
        items,
        prior_titles=prior,
        prior_summaries=prior_sums,
        prior_published=prior_pubs,
    )
    if dropped:
        now = datetime.now().isoformat()
        for d in dropped:
            link = d.get("link") or ""
            if not link:
                continue
            conn.execute(
                "INSERT OR IGNORE INTO pushed (link, pushed_at, push_type) VALUES (?, ?, ?)",
                (link, now, "dedup_skip"),
            )
            print(
                f"[去重] 跨源重复，跳过: {(d.get('title') or '')[:36]} "
                f"≈ {(d.get('dedup_of_title') or '')[:36]}",
                flush=True,
            )
        conn.commit()
        print(f"跨源去重跳过 {len(dropped)} 条，保留 {len(kept)} 条", flush=True)
    follow_n = sum(1 for k in kept if k.get("is_followup"))
    if follow_n:
        print(f"[去重] 识别跟进稿 {follow_n} 条（保留推送）", flush=True)
        for k in kept:
            if not k.get("is_followup"):
                continue
            print(
                f"[去重] 跟进: {(k.get('title') or '')[:36]} "
                f"← {(k.get('_followup_of_title') or '')[:36]}",
                flush=True,
            )
    return kept


def get_pushed_links(conn):
    """已推送的链接"""
    cur = conn.execute("SELECT link FROM pushed")
    return {row[0] for row in cur.fetchall()}


def _parse_published_to_beijing(published_str):
    """解析 published_str（假定 UTC）为北京时区 datetime"""
    if not published_str or not isinstance(published_str, str):
        return None
    try:
        s = published_str.strip()[:16]
        utc = datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
        from zoneinfo import ZoneInfo
        return utc.astimezone(ZoneInfo("Asia/Shanghai"))
    except Exception:
        return None


def _is_today_beijing(dt):
    """是否北京时间的当天"""
    if not dt:
        return False
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        return dt.date() == now.date()
    except ImportError:
        return False


def _is_yesterday_beijing(dt):
    """是否北京时间的昨天（按日历日）"""
    if not dt:
        return False
    try:
        from zoneinfo import ZoneInfo
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        return dt.date() == (now.date() - timedelta(days=1))
    except ImportError:
        return False


def _is_today_or_yesterday_beijing(dt):
    return _is_today_beijing(dt) or _is_yesterday_beijing(dt)


def _now_beijing():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Asia/Shanghai"))
    except ImportError:
        return datetime.now()


def _is_quiet_hours_beijing_now():
    """北京 20:00–次日 6:00 为静默时段，不执行任何推送。"""
    now = _now_beijing()
    h = now.hour
    return h >= 20 or h < 6


def _is_publish_time_in_quiet_hours(dt):
    """文章发布时间是否落在 20:00–次日 6:00（北京，不含 6:00 整）。"""
    if not dt:
        return False
    total_m = dt.hour * 60 + dt.minute
    if total_m >= 20 * 60:
        return True
    if total_m < 6 * 60:
        return True
    return False


def _realtime_should_queue_for_push(dt):
    """是否把实时两类加入待推送队列（入库后候选，最终以 eligibility 为准）。"""
    if not dt:
        return False
    if _is_publish_time_in_quiet_hours(dt):
        return True
    if _is_today_beijing(dt):
        return True
    if _is_yesterday_beijing(dt):
        return True
    return False


def _realtime_article_eligible_now(dt, now_bj):
    """
    当前时刻是否允许推送该实时稿（须非静默时段）。
    - 夜间发布：次日 6:00～当日 19:59 之间的非静默轮巡可推
    - 日间 6:00–20:00 发布：仅今天或昨天稿（补昨天白天遗留）
    """
    if not dt:
        return False
    if _is_quiet_hours_beijing_now():
        return False
    if _is_publish_time_in_quiet_hours(dt):
        if now_bj.date() > dt.date():
            return 6 <= now_bj.hour < 20
        if now_bj.date() == dt.date():
            return now_bj.hour >= 6 and now_bj.hour < 20
        return False
    if _is_today_beijing(dt):
        return True
    if _is_yesterday_beijing(dt):
        return True
    return False


def _is_in_930_window(dt):
    """是否在前一天 15:30 至当天 9:30 之间（北京）"""
    if not dt:
        return False
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Shanghai")
        now = datetime.now(tz)
        today_930 = now.replace(hour=9, minute=30, second=0, microsecond=0)
        yesterday_1530 = (now - timedelta(days=1)).replace(hour=15, minute=30, second=0, microsecond=0)
        return yesterday_1530 <= dt <= today_930
    except ImportError:
        return False


def _get_scheduled_slot():
    """当前若在定时窗口内，返回 config 中某一档 (h,m)，否则 None"""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Shanghai")
        now = datetime.now(tz)
    except ImportError:
        now = datetime.now()
    for h, m in SCHEDULED_PUSH_TIMES:
        center = now.replace(hour=h, minute=m, second=0, microsecond=0)
        start = center - timedelta(minutes=SCHEDULED_WINDOW_MINUTES)
        end = center + timedelta(minutes=SCHEDULED_WINDOW_MINUTES)
        if start <= now <= end:
            return (h, m)
    return None


def _is_polling_slot_beijing():
    """当前是否在北京轮巡窗口内（整点 ± POLL_WINDOW_MINUTES，小时见 POLL_HOURS_BEIJING）"""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Asia/Shanghai")
        now = datetime.now(tz)
    except ImportError:
        now = datetime.now()
    if now.hour not in POLL_HOURS_BEIJING:
        return False
    return now.minute <= POLL_WINDOW_MINUTES + 1


def _get_run_mode():
    """
    poll: 轮巡，仅推送实时两类
    scheduled: 定时，仅推送定时档六类（非实时两类）
    None: 不在窗口，仅拉取入库不推送
    环境变量 RSS_PUSH_MODE=poll|scheduled 强制模式（12:00 与轮巡重叠时，轮巡 workflow 须强制 poll）
    """
    ov = os.getenv("RSS_PUSH_MODE", "").strip().lower()
    if ov in ("poll", "polling"):
        return "poll"
    if ov in ("scheduled", "timed"):
        return "scheduled"
    if _get_scheduled_slot():
        return "scheduled"
    if _is_polling_slot_beijing():
        return "poll"
    return None


def _collect_realtime_to_push(conn, new_realtime, include_db_backlog):
    """
    本轮待推送的实时两类。
    include_db_backlog=False：仅本 run 新入库的 new_realtime（与轮巡行为一致）。
    include_db_backlog=True：合并库内当日仍未推送的实时类（用于 --push-all-now）。
    """
    if not include_db_backlog:
        return list(new_realtime)
    by_link = {item["link"]: item for item in new_realtime}
    ph = ",".join("?" * len(REALTIME_CATEGORIES))
    cur = conn.execute(
        f"""SELECT link, title, summary, published_str, category, author, source_url, incident_priority
           FROM articles WHERE category IN ({ph})
             AND link NOT IN (SELECT link FROM pushed)
             AND link NOT IN (SELECT link FROM excluded)""",
        tuple(REALTIME_CATEGORIES),
    )
    for link, title, summary, ps, cat, author, su, ip in cur.fetchall():
        if link in by_link:
            continue
        dt_bj = _parse_published_to_beijing(ps)
        if not _realtime_should_queue_for_push(dt_bj):
            continue
        su = su or ""
        st = _source_type_for_feed_url(su)
        by_link[link] = {
            "title": title,
            "summary": summary or "",
            "published_str": ps,
            "link": link,
            "category": cat,
            "author": author or "",
            "source_url": su,
            "source_type": st,
            "incident_priority": ip,
        }
    return list(by_link.values())


def parse_date(entry):
    """解析发布日期"""
    for attr in ("published_parsed", "updated_parsed", "created_parsed"):
        t = getattr(entry, attr, None)
        if t:
            try:
                return datetime(*t[:6], tzinfo=timezone.utc)
            except (TypeError, ValueError):
                pass
    return None


def format_published(entry):
    """格式化为 YYYY-MM-DD HH:mm（北京时间，国外源统一换算）"""
    dt = parse_date(entry)
    if dt:
        try:
            from zoneinfo import ZoneInfo
            dt_bj = dt.astimezone(ZoneInfo("Asia/Shanghai"))
            return dt_bj.strftime("%Y-%m-%d %H:%M")
        except ImportError:
            return dt.strftime("%Y-%m-%d %H:%M")
    return ""


def _lookup_entry_meta_from_feeds(link):
    """按链接在已配置 RSS 源中查找条目元数据（测试/补推时用）。"""
    link = (link or "").strip()
    if not link:
        return {}
    for feed_url, source_type in FEEDS:
        try:
            d = feedparser.parse(feed_url)
        except Exception:
            continue
        for entry in d.entries:
            entry_link = _normalize_entry_link(getattr(entry, "link", "") or "", feed_url)
            if entry_link == link or link in entry_link or entry_link in link:
                return {
                    "title": getattr(entry, "title", "") or "",
                    "author": get_author(entry),
                    "published_str": format_published(entry),
                    "source_url": feed_url,
                    "source_type": source_type,
                }
    return {}


def get_author(entry):
    """从 entry 提取公众号/作者"""
    author = getattr(entry, "author", None)
    if author:
        if isinstance(author, dict):
            return author.get("name", "") or author.get("email", "")
        return str(author)
    source = getattr(entry, "source", None)
    if source and hasattr(source, "title"):
        return getattr(source, "title", "") or ""
    return ""


def _source_type_for_feed_url(feed_url: str) -> str:
    """根据 config.FEEDS 匹配条目所属 feed 类型（wewe_rss / rss），旧库无类型字段时用。"""
    if not feed_url:
        return "rss"
    ff = feed_url.rstrip("/")
    for u, st in FEEDS:
        uu = u.rstrip("/")
        if ff == uu or ff.startswith(uu + "/"):
            return st
    return "rss"


# RSS 源误用本机绑定地址时（如 hackernews.cc 输出 http://0.0.0.0:8080/post/...），企业微信 markdown 链接会失效
_BAD_ENTRY_LINK_HOSTS = frozenset({"0.0.0.0", "127.0.0.1", "localhost", "::1"})


def _normalize_entry_link(link: str, feed_url: str) -> str:
    """
    将条目 link 规范为可点击的公网 URL。
    部分站点 RSS 生成器使用 0.0.0.0:端口 等内网地址，需用订阅 feed 的域名替换 host。
    """
    from urllib.parse import urlparse, urlunparse, urljoin

    s = (link or "").strip()
    if not s:
        return s
    fp = urlparse(feed_url or "")
    pub_scheme = fp.scheme if fp.scheme in ("http", "https") else "https"
    pub_netloc = fp.netloc
    if not pub_netloc:
        return s

    lp = urlparse(s)
    if not lp.scheme and not lp.netloc:
        return urljoin(f"{pub_scheme}://{pub_netloc}/", s)

    host = (lp.hostname or "").lower()
    if host not in _BAD_ENTRY_LINK_HOSTS:
        return s

    fixed = urlunparse((pub_scheme, pub_netloc, lp.path or "/", lp.params, lp.query, lp.fragment))
    if fixed != s:
        print(f"链接已修正 ({pub_netloc}): {s[:80]} -> {fixed[:80]}", flush=True)
    return fixed


def _hostname_from_feed(feed_url: str) -> str:
    """RSS/Atom 页的域名，用于网站类来源展示。"""
    from urllib.parse import urlparse

    fu = (feed_url or "").lower()
    # 本地生成 feed 无 netloc，与其它 RSS 域名一致用裸域
    if "yijinglab.xml" in fu or "/generated_feeds/yijing" in fu:
        return "yijinglab.com"
    if "skylance.xml" in fu or "/generated_feeds/skylance" in fu:
        return "skylancesecurity.com"

    p = urlparse(feed_url or "")
    host = (p.netloc or "").split("@")[-1].lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _source_bracket_label(author: str, source_type: str, feed_url: str) -> str:
    """
    紧挨时间的括号备注：来源：xx公众号 / 来源：xx网站
    - wewe_rss：优先用 RSS 里的作者名作为公众号名
    - rss：用订阅域名 + 「网站」
    """
    st = (source_type or "rss").strip().lower()
    author = (author or "").strip()
    host = _hostname_from_feed(feed_url)
    if st == "wewe_rss":
        if author:
            core = author if author.endswith("公众号") else f"{author}公众号"
        elif host:
            core = f"{host}公众号"
        else:
            core = "未知公众号"
    else:
        # 本地生成 RSS：固定展示约定域名
        if host == "yijinglab.com":
            core = "www.yijinglab.com"
        elif host == "skylancesecurity.com":
            core = "skylancesecurity.com"
        elif host:
            core = f"{host}网站"
        else:
            core = "未知网站"
    return f"来源：{core}"


def fetch_feed(url):
    """
    拉取 RSS：requests 拉正文再 feedparser 解析。
    FreeBuf 等对云主机/脚本常返回 405：使用浏览器级请求头，并对 /feed、/feed/、镜像 URL 依次重试。
    若 GitHub Actions 仍 405，可在 Secrets 设置 FREEBUF_RSS_MIRROR 为自建 RSSHub 等镜像完整地址。
    支持 file:/// 本地路径（如 generated_feeds/yijinglab.xml）。
    """
    from urllib.parse import urlparse, unquote

    if (url or "").startswith("file:"):
        try:
            raw = unquote(urlparse(url).path)
            if sys.platform == "win32" and len(raw) >= 3 and raw[0] == "/" and raw[2] == ":":
                raw = raw.lstrip("/")
            p = Path(raw)
            if not p.is_file():
                print(f"本地 feed 不存在: {p}", flush=True)
                return []
            text = p.read_text(encoding="utf-8", errors="replace")
            d = feedparser.parse(text)
            return d.entries if d.entries else []
        except Exception as e:
            print(f"读取本地 feed 失败 {url}: {e}", flush=True)
            return []

    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    def headers_for(target):
        p = urlparse(target)
        referer = f"{p.scheme}://{p.netloc}/" if p.scheme and p.netloc else "https://www.freebuf.com/"
        return {
            "User-Agent": ua,
            "Accept": "application/rss+xml,application/atom+xml,application/xml,text/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en-US;q=0.8,en;q=0.7",
            "Referer": referer,
            "Cache-Control": "no-cache",
        }

    candidates = []
    seen = set()

    def add(u):
        if u and u not in seen:
            seen.add(u)
            candidates.append(u)

    low = (url or "").lower()
    mirror = (os.getenv("FREEBUF_RSS_MIRROR") or "").strip()
    if mirror and "freebuf.com" in low:
        add(mirror)

    add(url)

    if "freebuf.com" in low:
        stripped = url.rstrip("/")
        if stripped.endswith("/feed"):
            add(stripped + "/")
        elif not url.endswith("/"):
            add(stripped + "/")

    session = requests.Session()
    last_err = None
    for u in candidates:
        try:
            r = session.get(u, headers=headers_for(u), timeout=25, allow_redirects=True)
            if r.status_code in (403, 405):
                last_err = f"{r.status_code} Client Error for url: {u}"
                continue
            r.raise_for_status()
            r.encoding = r.apparent_encoding or getattr(r, "encoding", None) or "utf-8"
            d = feedparser.parse(r.text)
            return d.entries if d.entries else []
        except requests.HTTPError as e:
            resp = e.response
            if resp is not None and resp.status_code in (403, 405):
                last_err = str(e)
                continue
            last_err = str(e)
            continue
        except Exception as e:
            last_err = str(e)
            continue

    print(f"拉取失败 {url}: {last_err or 'unknown'}")
    return []


# 分类对应的 emoji
CATEGORY_STYLE = {
    "监管机构预警": "🔴",
    "重大安全事件": "🔥",
    "漏洞信息": "🐛",
    "网安新闻资讯": "📰",
    "网安赛事资讯": "🏆",
    "AI行业资讯": "🤖",
    "AI与信息安全技术": "🔗",
    "其他资讯": "📋",
}


CATEGORY_ORDER = [
    "监管机构预警",
    "重大安全事件",
    "漏洞信息",
    "网安新闻资讯",
    "网安赛事资讯",
    "AI行业资讯",
    "AI与信息安全技术",
    "其他资讯",
]

# 重大安全事件推送行内展示的优先级（与 classifier.major_incident_priority 对应）
_MAJOR_INCIDENT_PRIORITY_LABEL = {
    "high": "🔴 高优先级",
    "medium": "🟡 中优先级",
    "low": "🟢 低优先级",
}

# 国家网络安全通报中心监管预警 → 宜抓取正文提取 IOC（见 classifier.is_regulatory_ioc_alert）
IOC_ALERT_AUTHOR = "国家网络安全通报中心"

# 翻译缓存，避免重复调用
_translate_cache = {}

# Cookie 墙 / 验证码 / Cloudflare 等「假正文」特征
_JUNK_PAGE_RE = re.compile(
    r"cookie\s*policy|we use cookies|accept\s*(all\s*)?cookies|necessary cookies|"
    r"non[-\s]?necessary cookies|manage consent|gdpr|cf-browser-verification|"
    r"just a moment|checking your browser|attention required|enable javascript|"
    r"captcha|cloudflare|verify you are human|access denied|"
    r"必要的?\s*cookie|非必要的?\s*cookie|接受\s*cookie|cookie\s*同意",
    re.I,
)


def _html_to_plain(html: str) -> str:
    if not html:
        return ""
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe"]):
        tag.decompose()
    return soup.get_text(separator="\n", strip=True)


def _entry_plain_text(entry) -> str:
    """从 RSS entry 取最长可用正文（content:encoded 优先于 summary）。"""
    chunks = []
    content = getattr(entry, "content", None) or (entry.get("content") if hasattr(entry, "get") else None)
    if content:
        for c in content:
            if isinstance(c, dict):
                chunks.append(c.get("value") or "")
            else:
                val = getattr(c, "value", None)
                chunks.append(val if val is not None else str(c))
    for key in ("summary", "description"):
        if hasattr(entry, "get"):
            chunks.append(entry.get(key) or "")
        else:
            chunks.append(getattr(entry, key, "") or "")
    plains = [_html_to_plain(x) for x in chunks if x]
    plains = [p for p in plains if len(p) >= 40]
    if not plains:
        return ""
    return max(plains, key=len)


def _is_junk_web_text(text: str, title: str = "", *, for_llm_summary: bool = False) -> bool:
    """
    判断是否为 Cookie 墙 / 验证码页 / 反爬挑战页等无效正文。
    对抓取页：英文标题关键词若几乎不出现在正文里，也视为抓错页。
    对 LLM 中文摘要：禁止用「英标题词未出现」误杀（纯中文摘要是正常的）。
    """
    t = (text or "").strip()
    if len(t) < 40:
        return True
    low = t.lower()
    junk_hits = len(_JUNK_PAGE_RE.findall(t)) + len(_JUNK_PAGE_RE.findall(low))
    # 去重粗算：同一模式可能重复匹配
    if _JUNK_PAGE_RE.search(t) or _JUNK_PAGE_RE.search(low):
        # Cookie 文案占比高，或几乎没有实质段落
        cookie_ratio = (low.count("cookie") + t.count("Cookie") + t.count("cookie")) / max(len(t), 1)
        if cookie_ratio > 0.008 or junk_hits >= 2:
            return True
        if ("必要" in t or "consent" in low) and "cookie" in low:
            return True

    # LLM 已生成的中文摘要：只看 Cookie/验证码特征，不再要求英标题词回现
    if for_llm_summary:
        return False
    cjk_n = len(re.findall(r"[\u4e00-\u9fff]", t))
    if cjk_n >= 24 and cjk_n / max(len(t), 1) >= 0.35:
        # 正文以中文为主（译稿/摘要），跳过英标题关键词校验
        return False

    # 英文标题关键词应在正文出现；否则多半抓到了外壳页
    words = re.findall(r"[A-Za-z]{4,}", title or "")
    # 去掉过于通用的词
    stop = {
        "that", "this", "with", "from", "your", "have", "will", "been",
        "were", "they", "their", "about", "into", "also", "more", "than",
        "over", "unit", "into", "after", "before", "under",
    }
    words = [w for w in words if w.lower() not in stop]
    if len(words) >= 3:
        hits = sum(1 for w in words if w.lower() in low)
        if hits < max(1, len(words) // 5):
            return True
    return False


def _fetch_via_jina(url: str) -> str:
    """
    用 Jina Reader 拉取可读正文（绕过部分 Cookie/简易反爬）。
    可用环境变量 ARTICLE_JINA_READER=0 关闭。
    """
    if (os.getenv("ARTICLE_JINA_READER", "1") or "1").strip().lower() in (
        "0",
        "false",
        "no",
        "off",
    ):
        return ""
    target = (url or "").strip()
    if not target.startswith("http"):
        return ""
    # r.jina.ai 接受 https://r.jina.ai/<url>
    proxy = f"https://r.jina.ai/{target}"
    try:
        r = requests.get(
            proxy,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (compatible; rss-wechat-pusher/1.0; +https://github.com/)"
                ),
                "Accept": "text/plain,text/markdown,*/*",
            },
            timeout=25,
        )
        if r.status_code >= 400:
            return ""
        text = (r.text or "").strip()
        # Jina 会带 Title/URL Meta；去掉过短或明显失败页
        if len(text) < 120:
            return ""
        if _is_junk_web_text(text):
            return ""
        return text[:20000]
    except Exception:
        return ""


def _extract_main_text_from_html(html: str) -> str:
    soup = BeautifulSoup(html or "", "html.parser")
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "nav", "footer", "aside"]):
        tag.decompose()
    body = (
        soup.find(id="js_content")
        or soup.find(class_=re.compile(r"rich_media_content|entry-content|post-content|article-content|td-post-content", re.I))
        or soup.find("article")
        or soup.find("main")
    )
    if body:
        return body.get_text(separator="\n", strip=True)
    el = soup.find("body")
    return el.get_text(separator="\n", strip=True) if el else ""


def _fetch_article_text(url, title: str = ""):
    """
    抓取文章正文。
    顺序：直连页面 → 失败/Cookie墙时用 Jina Reader。
    返回空串表示无法得到可用正文（调用方应回退 RSS summary）。
    """
    ua = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    headers = {
        "User-Agent": ua,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
        "Cache-Control": "no-cache",
    }
    text = ""
    try:
        r = requests.get(url, headers=headers, timeout=18, allow_redirects=True)
        r.raise_for_status()
        r.encoding = r.apparent_encoding or "utf-8"
        text = _extract_main_text_from_html(r.text)
    except Exception:
        text = ""

    if text and not _is_junk_web_text(text, title):
        return text

    if text and _is_junk_web_text(text, title):
        print(f"[抓取] 疑似 Cookie/验证码页，改用可读代理: {(url or '')[:60]}", flush=True)
    else:
        print(f"[抓取] 直连失败或正文过短，改用可读代理: {(url or '')[:60]}", flush=True)

    jina = _fetch_via_jina(url)
    if jina and not _is_junk_web_text(jina, title):
        return jina
    # 直连文本若并非 junk 只是短，上面已返回；此处 junk/空则放弃
    return ""


# 非恶意 IP（本地/保留地址），不计入有效 IOC
_IGNORE_IPS = {"0.0.0.0", "255.255.255.255"}


def _is_meaningful_ip(ip):
    """排除本地、保留地址"""
    if not ip or ip in _IGNORE_IPS:
        return False
    if ip.startswith("127."):  # loopback
        return False
    return True


_IP_V4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_DOMAIN_RE = re.compile(
    r"^[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?(?:\.[a-zA-Z0-9-]+)+$"
)


def _is_plausible_domain(value):
    if not value or value == "-":
        return False
    if _IP_V4_RE.fullmatch(value):
        return False
    return bool(_DOMAIN_RE.fullmatch(value))


def _normalize_ioc_pair(address, ip):
    """校验并规范为 (恶意地址, 关联IP)。"""
    address = (address or "").strip()
    ip = (ip or "").strip()
    if not address or address == "-":
        if ip and _is_meaningful_ip(ip):
            return ("", ip)
        return None
    if _IP_V4_RE.fullmatch(address):
        if not _is_meaningful_ip(address):
            return None
        if ip and not _is_meaningful_ip(ip):
            ip = ""
        return (address, ip)
    if _is_plausible_domain(address):
        if ip and not _is_meaningful_ip(ip):
            ip = ""
        return (address, ip)
    return None


_IOC_LLM_SYSTEM = (
    "你是网络安全 IOC 提取助手。从国家网络安全通报中心等机构发布的通报正文中，"
    "按出现顺序提取每一条恶意 IOC。"
    "每条包含 address（恶意地址/恶意网址，可为域名或 IPv4）和 ip（关联 IP；"
    "若恶意地址本身即为 IP 且无单独关联 IP 字段，则 ip 留空字符串）。"
    "只提取通报正文「恶意地址信息」列表中的 IOC，忽略归属地、病毒家族、描述等段落里的无关 IP。"
    "只输出 JSON 数组，不要 markdown 或其它说明。格式示例："
    '[{"address":"evil.example.com","ip":"1.2.3.4"},{"address":"5.6.7.8","ip":""}]'
)


def _parse_llm_ioc_response(content):
    """解析 LLM 返回的 IOC JSON 数组。"""
    if not content:
        return []
    raw = content.strip()
    fence = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", raw, re.DOTALL)
    if fence:
        raw = fence.group(1)
    else:
        bracket = re.search(r"(\[.*\])", raw, re.DOTALL)
        if bracket:
            raw = bracket.group(1)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, list):
        return []
    pairs = []
    seen = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        address = item.get("address") or item.get("domain") or item.get("恶意地址") or ""
        ip = item.get("ip") or item.get("关联IP") or item.get("关联ip") or ""
        pair = _normalize_ioc_pair(address, ip)
        if pair and pair not in seen:
            seen.add(pair)
            pairs.append(pair)
    return pairs[:20]


def _extract_iocs_by_llm(text, title=""):
    """监管机构 IOC 通报：优先用大模型从正文结构化提取。"""
    from llm_utils import call_llm_with_fallback, get_llm_providers

    if not text or not get_llm_providers("ioc"):
        return []
    body = text[:12000]
    user = f"标题：{title}\n\n正文：\n{body}" if title else f"正文：\n{body}"
    content = call_llm_with_fallback(
        [{"role": "user", "content": user}],
        max_tokens=1024,
        system=_IOC_LLM_SYSTEM,
        purpose="ioc",
    )
    pairs = _parse_llm_ioc_response(content or "")
    if pairs:
        print(f"[IOC] LLM 提取成功: {len(pairs)} 条", flush=True)
    return pairs


def _extract_iocs_regex(text):
    """正则兜底：从正文提取域名与 IP，尝试配对为 (恶意地址, 关联IP)。"""
    if not text:
        return []
    pairs = []
    for m in re.finditer(
        r"(?:恶意地址|恶意网址|域名)[:：]\s*([^\s，。\n]+)\s*(?:关联IP(?:地址)?|恶意IP(?:地址)?)[:：]\s*([\d.]+)",
        text,
    ):
        pair = _normalize_ioc_pair(m.group(1), m.group(2))
        if pair:
            pairs.append(pair)
    if not pairs:
        for m in re.finditer(
            r"([a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?(?:\.[a-zA-Z0-9-]+)+)\s*\n(?:[^\n]*\n){0,8}?(\d{1,3}(?:\.\d{1,3}){3})\b",
            text,
        ):
            pair = _normalize_ioc_pair(m.group(1), m.group(2))
            if pair and pair not in pairs:
                pairs.append(pair)
    if not pairs:
        for m in re.finditer(r"(?:恶意网址|恶意地址)[:：]\s*([^\s，。\n]+)", text):
            pair = _normalize_ioc_pair(m.group(1), "")
            if pair:
                pairs.append(pair)
        ips_only = [
            ip
            for ip in dict.fromkeys(re.findall(r"(?:恶意IP|关联IP)(?:地址)?[:：]\s*([\d.]+)", text))
            if _is_meaningful_ip(ip)
        ]
        if pairs and ips_only:
            pairs = [
                (d, ips_only[i] if i < len(ips_only) else ips_only[-1]) if not ip else (d, ip)
                for i, (d, ip) in enumerate(pairs)
            ]
        elif not pairs and ips_only:
            pairs = [("", ip) for ip in ips_only[:20]]
    return pairs[:20]


def _extract_iocs(text, title=""):
    """监管机构 IOC 通报：LLM 优先，失败或未配置时回退正则。"""
    if not text:
        return []
    pairs = _extract_iocs_by_llm(text, title)
    if pairs:
        return pairs
    pairs = _extract_iocs_regex(text)
    if pairs:
        print(f"[IOC] 正则兜底提取: {len(pairs)} 条", flush=True)
    return pairs


def _build_ioc_push_content(item):
    """构建「重点防范」类文章的特殊格式（含 IOC）。若无有效 IOC 则返回 None，改用基础格式。"""
    title = item.get("title") or ""
    try:
        from config import TRANSLATE_ENABLED
    except ImportError:
        TRANSLATE_ENABLED = True
    if TRANSLATE_ENABLED and title and _should_translate_title(title):
        t2, ok = _translate_to_chinese(title[:200])
        if ok:
            title = f"{t2}（译）"
    link = item.get("link") or ""
    time_str = item.get("published_str") or ""
    text = _fetch_article_text(link, title=title)
    pairs = _extract_iocs(text, title)
    if not pairs:
        return None  # 无有效 IOC，用基础格式
    try:
        from intel_store import iocs_from_pairs, persist_article_enrichment

        persist_article_enrichment(
            link,
            title=item.get("title") or title,
            summary=item.get("summary") or "",
            category=item.get("category") or "监管机构预警",
            iocs_json=iocs_from_pairs(pairs),
        )
    except Exception as e:
        print(f"[IOC] 回写情报库失败: {e}", flush=True)
    feed_url = item.get("source_url") or ""
    st = item.get("source_type") or _source_type_for_feed_url(feed_url)
    src = _source_bracket_label(item.get("author") or "", st, feed_url)
    lines = [
        "【信息类型】监管机构预警",
        f"【标题】{title}",
        f"【时间】{time_str}（{src}）",
        f"【链接】{link}",
        "【相关IOC】",
    ]
    cn_nums = ["一", "二", "三", "四", "五", "六", "七", "八", "九", "十"]
    for i, (domain, ip) in enumerate(pairs):
        num = f"（{cn_nums[i]}）" if i < len(cn_nums) else f"（{i+1}）"
        if domain and ip:
            lines.append(f"{num}恶意地址：{domain} 关联IP：{ip}")
        elif domain:
            lines.append(f"{num}恶意地址：{domain}")
        elif ip:
            lines.append(f"{num}关联IP：{ip}")
    return "\n".join(lines)


def _has_chinese(text):
    """检测文本是否包含汉字（含日文汉字，需配合假名判断）"""
    if not text:
        return False
    for c in text:
        if "\u4e00" <= c <= "\u9fff":
            return True
    return False


def _has_japanese_kana(text: str) -> bool:
    """平假名/片假名 → 日文稿（汉字区与中文重叠，不能单靠汉字判断）。"""
    for c in text or "":
        o = ord(c)
        if 0x3040 <= o <= 0x309F:  # Hiragana
            return True
        if 0x30A0 <= o <= 0x30FF:  # Katakana
            return True
        if 0x31F0 <= o <= 0x31FF:  # Katakana Phonetic Extensions
            return True
    return False


def _should_translate_title(title: str) -> bool:
    """
    是否需要译成简体中文标题：
    - 日文（含假名）：译
    - 无汉字：译（英文等）
    - 已有明显中文主体：不译
    - 仅夹少量汉字、主体仍是英文：仍译
    """
    if not title or not str(title).strip():
        return False
    t = str(title).strip()
    if _has_japanese_kana(t):
        return True
    cn = sum(1 for c in t if "\u4e00" <= c <= "\u9fff")
    latin = sum(1 for c in t if ("a" <= c <= "z") or ("A" <= c <= "Z"))
    if cn == 0:
        return True
    # 中文够成句：即使前面有产品英文名也不当外文稿
    if cn >= 4:
        return False
    # 极少汉字 + 英文占绝对主体
    if latin >= 10 and latin >= cn * 4:
        return True
    return False


def _is_yijinglab_item(item: dict) -> bool:
    fu = (item.get("source_url") or "").lower()
    if "yijinglab" in fu or "generated_feeds/yijing" in fu:
        return True
    author = (item.get("author") or "").lower()
    return "yijinglab" in author


def _is_skylance_item(item: dict) -> bool:
    """Skylance 简报：国内常打不开原站，一律出中文摘要页。"""
    link = (item.get("link") or "").lower()
    fu = (item.get("source_url") or "").lower()
    author = (item.get("author") or "").lower()
    if "skylancesecurity.com" in link:
        return True
    if "skylance" in fu or "generated_feeds/skylance" in fu:
        return True
    return "skylance" in author


# 常见外媒/英文源：即使标题已是中文（蚁景转载、库内已译）也出中文摘要
_EN_SUMMARY_HOST_HINTS = (
    "securityaffairs.com",
    "helpnetsecurity.com",
    "bleepingcomputer.com",
    "thehackernews.com",
    "krebsonsecurity.com",
    "therecord.media",
    "cybersecuritynews.com",
    "grahamcluley.com",
    "darkreading.com",
    "zdnet.com",
    "techcrunch.com",
    "arstechnica.com",
    "reuters.com",
    "bloomberg.com",
    "wired.com",
    "en.yna.co.kr",
    "english.radio.cz",
    "skylancesecurity.com",  # 国内打不开，强制中文摘要
    "databreaches.net",
    "securityweek.com",
    "isc.sans.edu",
    "sans.edu",
    "krebsonsecurity.com",
    "therecord.media",
)


def _link_looks_foreign_english(link: str) -> bool:
    host = ""
    try:
        from urllib.parse import urlparse

        host = (urlparse(link or "").netloc or "").lower()
    except Exception:
        host = (link or "").lower()
    if not host:
        return False
    return any(h in host for h in _EN_SUMMARY_HOST_HINTS)


def _needs_chinese_body_summary(item: dict, title: str = "") -> bool:
    """
    是否应生成中文摘要外链。
    - 英/日文标题：要
    - Skylance：国内打不开原站，中文标题也要
    - 外媒英文域名 / 蚁景外链英文原文：即使标题已中文也要
    """
    t = (title or item.get("title") or "").strip()
    if not t:
        return False
    if _should_translate_title(t):
        return True
    if _is_skylance_item(item):
        return True
    link = (item.get("link") or "").strip()
    if _link_looks_foreign_english(link):
        return True
    if not _is_yijinglab_item(item):
        return False
    low = link.lower()
    if not low or "yijinglab.com" in low:
        return False
    return True


# 外文标题改写：不要逐词机翻，写成通顺的中文新闻标题
_TRANSLATION_SYSTEM = """你是网络安全值班编辑。用户给出已公开发表的外文资讯标题（英文、日文、韩文等），请改写成一句通顺的简体中文新闻标题。
硬性要求：
- 意译并重写，像中文安全媒体标题；禁止逐词机翻、翻译腔、生硬直译。
- 先写清主体和发生了什么；CVE 编号必须原样保留（写成 CVE-年-序号，禁止改成 CVS/CVSS）；产品名、厂商名、恶意软件家族名可保留。
- 日文/韩文标题也改写成简体中文，不要保留假名或韩文正文。
- 只输出一行标题：不要引号、不要解释、不要「译」字、不要前后缀。
- 禁止拒绝回答或输出免责声明。"""


def _looks_like_llm_refusal(text: str) -> bool:
    """模型拒答、合规话术 → 不用作标题展示"""
    if not text or not text.strip():
        return True
    t = text.strip()
    low = t.lower()
    for s in (
        "我不能", "我无法", "对不起", "抱歉", "无法提供", "不能提供", "无法翻译",
        "不能翻译", "不提供", "涉及非法", "不道德", "不符合", "服务准则",
        "安全原因", "违规内容", "无法完成", "不应提供", "不予", "拒绝",
    ):
        if s in t:
            return True
    for s in (
        "i cannot", "i can't", "i'm sorry", "sorry,", "unable to translate",
        "cannot translate", "can't translate", "cannot provide", "as an ai",
        "i will not", "i'm not able",
    ):
        if s in low:
            return True
    return False


def _restore_cve_ids(text: str, *sources: str) -> str:
    """标题改写后把 CVE 编号纠正回来，避免 CVE 被写成 CVS。"""
    out = (text or "").strip()
    if not out:
        return out
    try:
        from story_dedup import extract_cves
    except Exception:
        return out
    src_ids = []
    seen = set()
    for src in sources:
        for cve in extract_cves(src or ""):
            if cve not in seen:
                seen.add(cve)
                src_ids.append(cve)
    if not src_ids:
        return out
    for cve in src_ids:
        parts = cve.split("-")
        if len(parts) < 3:
            continue
        year, num = parts[1], parts[2]
        out = re.sub(rf"(?i)CVS[-_\s]?{year}[-_\s]?{num}", cve, out)
        out = re.sub(rf"(?i)CVE[-_\s]?{year}[-_\s]?{num}", cve, out)
    have = extract_cves(out)
    title_ids = extract_cves(sources[0] if sources else "")
    for cve in src_ids:
        if cve in have:
            continue
        num = cve.split("-")[-1]
        # 原文标题带编号、或改写里只剩数字时，补回标准 CVE
        if cve in title_ids or (num and num in out):
            out = f"{out} {cve}".strip()
            have = extract_cves(out)
    return out


def _sanitize_translation_output(raw: str, original: str) -> str:
    """去掉「translated to:」链式重复、多行废话，检测拒答后回退英文原标题"""
    if not raw:
        return original
    s = raw.strip().strip('"').strip("'")
    # 模型反复「translated to:」时只取最后一次后面的文本
    for _ in range(8):
        m = re.search(r"(?i)translated\s*to\s*:\s*(.+)$", s)
        if m:
            s = m.group(1).strip()
            continue
        m2 = re.search(r"(?:译为|翻译为|翻译结果)[:：]\s*(.+)$", s)
        if m2:
            s = m2.group(1).strip()
            continue
        break
    s = s.split("\n")[0].strip()
    for prefix in ("中文标题：", "翻译结果：", "翻译：", "标题：", "结果：", "输出："):
        if s.startswith(prefix):
            s = s[len(prefix) :].strip()
    s = re.sub(r"[（(]译[）)]\s*$", "", s).strip()
    if len(s) > 200:
        s = s[:200].rstrip()
    if _looks_like_llm_refusal(s):
        return original
    # 要求有中文；若仍全英文则视为失败，避免把拒答残句推出去
    if not _has_chinese(s):
        return original
    return s


def _translate_title_for_display(
    full_title: str, max_in: int = 500, max_out: int = 200, summary: str = ""
):
    """
    用完整标题（限长）调用改写，避免只取前 80 字导致中英比例失真或截断在词中间。
    返回 (展示用标题, 是否译成功)。失败时退回与原先一致的 80 字截断展示。
    """
    full_title = (full_title or "").strip()
    if not full_title:
        return "", False
    tin = full_title[:max_in]
    t, ok = _translate_to_chinese(tin, summary=summary)
    if ok:
        if len(t) > max_out:
            t = t[: max_out - 1].rstrip() + "…"
        return t, True
    short = full_title[:80] + ("..." if len(full_title) > 80 else "")
    return short, False


def _translate_to_chinese(title, summary: str = ""):
    """
    将非中文标题改写成通顺简体中文。
    返回 (展示用标题, 是否采用了中文标题)。失败时第二项为 False，展示仍用原文。
    """
    if not title:
        return title, False
    cache_key = title if not (summary or "").strip() else f"{title}\n{(summary or '')[:180]}"
    if cache_key in _translate_cache:
        cached = _translate_cache[cache_key]
        if isinstance(cached, tuple) and len(cached) == 2:
            return cached
        ok = cached != title and _has_chinese(cached or "") and not _looks_like_llm_refusal(cached or "")
        return (cached if ok else title, ok)

    from llm_utils import call_llm_with_fallback, get_llm_providers

    if not get_llm_providers():
        _translate_cache[cache_key] = (title, False)
        return title, False

    user = f"原标题：{title}"
    sum_s = re.sub(r"\s+", " ", (summary or "").strip())[:280]
    if sum_s:
        user += f"\n摘要：{sum_s}"
    user += "\n请改写成一句通顺的简体中文标题。"
    # 用分类同款对话模型重写；不用 qwen-mt 直译，避免机翻腔
    raw = call_llm_with_fallback(
        [{"role": "user", "content": user}],
        max_tokens=256,
        system=_TRANSLATION_SYSTEM,
        purpose="default",
    )
    if not raw:
        _translate_cache[cache_key] = (title, False)
        return title, False

    cleaned = _sanitize_translation_output(raw, title)
    if cleaned and cleaned != title:
        cleaned = _restore_cve_ids(cleaned, title, summary)
    ok = cleaned != title and _has_chinese(cleaned) and not _looks_like_llm_refusal(cleaned)
    pair = (cleaned if ok else title, ok)
    _translate_cache[cache_key] = pair
    return pair


def _body_summary_enabled() -> bool:
    try:
        from config import TRANSLATE_BODY_ENABLED
        return bool(TRANSLATE_BODY_ENABLED)
    except ImportError:
        return os.getenv("TRANSLATE_BODY_ENABLED", "1").strip().lower() not in (
            "0",
            "false",
            "no",
            "off",
        )


def _html_escape(s: str) -> str:
    return (
        (s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _summary_day_slug(link: str, published_str: str = ""):
    day = (published_str or "")[:10]
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", day):
        day = _now_beijing().strftime("%Y-%m-%d")
    slug = hashlib.sha1((link or "").encode("utf-8")).hexdigest()[:12]
    return day, slug


def _summary_file_rel(link: str, published_str: str = "") -> str:
    day, slug = _summary_day_slug(link, published_str)
    return f"rss-wechat-pusher/translated/{day}/{slug}.html"


def _summary_public_url(link: str, published_str: str, abs_path: Path | None = None) -> str:
    """优先阿里云 OSS 公开 URL，再经预览代理换成可读快照；未配置 OSS 则无法给领导打开。"""
    from oss_utils import oss_enabled, oss_object_key, oss_public_url, upload_file
    from preview_proxy import to_readable_url

    day, slug = _summary_day_slug(link, published_str)
    key = oss_object_key(day, slug)
    if not oss_enabled():
        print("[摘要] 未配置 OSS，无法生成可打开外链（勿再用 GitHub/jsDelivr）", flush=True)
        return ""
    if abs_path is not None and abs_path.is_file():
        try:
            oss_url = upload_file(key, abs_path)
        except Exception as e:
            print(f"[摘要] OSS 上传失败，回退拼 URL: {e}", flush=True)
            oss_url = oss_public_url(key)
    else:
        oss_url = oss_public_url(key)
    return to_readable_url(oss_url) if oss_url else ""


_BODY_SUMMARY_SYSTEM = (
    "你是网络安全行业中文编辑。用户给出资讯正文（可能是英文、日文或中文，且可能不完整）。"
    "请提炼领导可快速阅读的**简体中文**内容，只输出 JSON 对象，不要 markdown 代码围栏："
    '{"summary":"约300到500字中文摘要","bullets":["要点1","要点2","要点3"]}'
    "bullets 3到5条；不要编造正文没有的事实；专有名词/CVE 可保留英文；日文请意译为通顺简体。"
    "若正文明显是 Cookie 声明、隐私政策、验证码/人机验证页而非文章，"
    "则输出 {\"summary\":\"\",\"bullets\":[]}。"
)


def _parse_body_summary_json(raw: str):
    if not raw:
        return None
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    else:
        m = re.search(r"(\{.*\})", text, re.DOTALL)
        if m:
            text = m.group(1)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict):
        summary = (data.get("summary") or "").strip()
        bullets = data.get("bullets") or []
        if not isinstance(bullets, list):
            bullets = []
        bullets = [str(x).strip() for x in bullets if str(x).strip()][:5]
        if summary and _has_chinese(summary) and not _looks_like_llm_refusal(summary):
            return summary, bullets
    # 模型偶发不回 JSON：整段中文也当作摘要
    plain = raw.strip().strip("`").strip()
    if (
        plain
        and _has_chinese(plain)
        and not _looks_like_llm_refusal(plain)
        and len(plain) >= 40
        and not plain.lstrip().startswith("{")
    ):
        return plain[:2000], []
    return None


def _fallback_zh_summary_from_text(title: str, text: str) -> str:
    """JSON 摘要失败时：用翻译链路把标题+RSS/残文压成中文摘要。"""
    from llm_utils import call_llm_with_fallback, get_llm_providers

    if not get_llm_providers():
        return ""
    blob = f"标题：{title}\n\n{(text or '').strip()[:1800]}"
    raw = call_llm_with_fallback(
        [{"role": "user", "content": blob}],
        max_tokens=700,
        system=(
            "你是网安中文编辑。根据给定标题与片段（可为英文或日文）写 150～300 字简体中文摘要。"
            "只输出摘要正文，不要 JSON、不要标题、不要免责声明。"
        ),
        purpose="default",
    )
    s = (raw or "").strip()
    if s and _has_chinese(s) and not _looks_like_llm_refusal(s):
        return s[:2000]
    return ""


def _render_summary_html(
    cn_title: str,
    time_str: str,
    src: str,
    link: str,
    summary: str,
    bullets: list,
) -> str:
    esc = _html_escape
    lis = "\n".join(f"<li>{esc(b)}</li>" for b in bullets) or "<li>（无）</li>"
    src_line = (src or "").strip()
    if src_line and not src_line.startswith("来源"):
        src_line = f"来源：{src_line}"
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>{esc(cn_title)}</title>
<style>
body{{font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
margin:0;padding:20px 18px 48px;line-height:1.65;color:#1a1a1a;background:#fafafa;max-width:720px}}
h1{{font-size:1.25rem;margin:0 0 12px;line-height:1.4}}
.meta{{font-size:.9rem;color:#555;margin:0 0 20px}}
.meta a{{color:#06c;word-break:break-all}}
h2{{font-size:1.05rem;margin:22px 0 10px;border-left:3px solid #1a6fb5;padding-left:8px}}
p{{margin:0 0 12px;white-space:pre-wrap}}
ul{{margin:0;padding-left:1.2em}}
li{{margin:6px 0}}
.foot{{margin-top:28px;font-size:.8rem;color:#888}}
</style>
</head>
<body>
<h1>{esc(cn_title)}</h1>
<p class="meta">时间：{esc(time_str)}<br/>{esc(src_line)}<br/>原文：<a href="{esc(link)}">{esc(link)}</a></p>
<h2>中文摘要</h2>
<p>{esc(summary)}</p>
<h2>要点</h2>
<ul>
{lis}
</ul>
<p class="foot">由 RSS 推送机器人自动生成，仅供内部快速阅读；细节以原文为准。</p>
</body>
</html>
"""


def _summary_html_looks_junk(html: str, title: str = "", *, for_llm_summary: bool = False) -> bool:
    """已生成的摘要页若在讲 Cookie/验证码，视为脏缓存需重做。"""
    if not html or len(html) < 40:
        return True
    plain = _html_to_plain(html) if "<" in (html or "") else (html or "")
    if _is_junk_web_text(plain, title, for_llm_summary=for_llm_summary):
        return True
    if ("Cookie" in plain or "cookie" in plain) and (
        "必要" in plain or "非必要" in plain or "同意" in plain
    ):
        tl = (title or "").lower()
        if "cookie" not in tl and "隐私" not in (title or "") and "privacy" not in tl:
            return True
    return False


def _ensure_chinese_body_summary(item: dict, display_title: str) -> str:
    """
    英文稿：抓正文→中文摘要+要点→写本地并上传阿里云 OSS，返回 OSS 公开 URL；失败返回空串。
    正文优先：直连/Jina → RSS summary；并过滤 Cookie/验证码假页面。
    """
    if not _body_summary_enabled():
        return ""
    title = (item.get("title") or "").strip()
    if not title or not _needs_chinese_body_summary(item, title):
        return ""
    link = (item.get("link") or "").strip()
    if not link:
        return ""

    published_str = item.get("published_str") or ""
    rel = _summary_file_rel(link, published_str)
    repo_root = Path(os.getenv("GITHUB_WORKSPACE") or Path(__file__).resolve().parent.parent)
    abs_path = repo_root / rel

    if abs_path.is_file() and abs_path.stat().st_size > 80:
        try:
            existing = abs_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            existing = ""
        if existing and not _summary_html_looks_junk(existing, title):
            url = _summary_public_url(link, published_str, abs_path)
            if url:
                return url
        else:
            print(f"[摘要] 发现脏缓存（Cookie/验证码页），重新生成: {title[:40]}", flush=True)

    body = _fetch_article_text(link, title=title)
    rss_sum = _html_to_plain(item.get("summary") or "")
    if (not body or _is_junk_web_text(body, title)) and rss_sum and not _is_junk_web_text(
        rss_sum, title
    ):
        print(f"[摘要] 页面不可用，改用 RSS 摘要: {title[:40]}", flush=True)
        body = rss_sum
    if not body or _is_junk_web_text(body, title):
        print(f"[摘要] 无可用正文，按标题生成简要说明: {title[:40]}", flush=True)
        body = (
            "(Full article text unavailable due to site protection.)\n"
            f"Title: {title}\n"
            "Please summarize only from the title; state that details need the original link."
        )

    from llm_utils import call_llm_with_fallback, get_llm_providers

    if not get_llm_providers() and not get_llm_providers("translate"):
        print(f"[摘要] 无可用 LLM，跳过: {title[:40]}", flush=True)
        return ""
    user = f"标题：{title}\n\n正文：\n{body[:8000]}"
    parsed = None
    for attempt in range(3):
        raw = call_llm_with_fallback(
            [{"role": "user", "content": user}],
            max_tokens=900,
            system=_BODY_SUMMARY_SYSTEM,
        )
        parsed = _parse_body_summary_json(raw or "")
        if parsed:
            break
        print(
            f"[摘要] LLM 解析失败 retry {attempt + 1}/3: {title[:40]}",
            flush=True,
        )
    if not parsed:
        fb = _fallback_zh_summary_from_text(title, body)
        if fb:
            print(f"[摘要] 使用翻译兜底摘要: {title[:40]}", flush=True)
            parsed = (fb, [])
        else:
            print(f"[摘要] LLM 与兜底均失败: {title[:40]}", flush=True)
            return ""
    summary, bullets = parsed
    # 中文摘要用宽松 junk 检测，避免「英标题词未回现」误杀译稿
    if _is_junk_web_text(summary, title, for_llm_summary=True) or _summary_html_looks_junk(
        summary, title, for_llm_summary=True
    ):
        print(f"[摘要] LLM 仍输出 Cookie/无效内容，丢弃: {title[:40]}", flush=True)
        return ""
    feed_url = item.get("source_url") or ""
    st = item.get("source_type") or _source_type_for_feed_url(feed_url)
    src = _source_bracket_label(item.get("author") or "", st, feed_url)
    time_str = published_str
    cn_title = (display_title or title).replace("（译）", "").strip() or title
    cn_title = re.sub(r"[（(]译[）)]\s*$", "", cn_title).strip() or title
    cn_title = re.sub(r"^\s*【\s*跟进\s*】\s*", "", cn_title).strip() or cn_title

    zh_body = summary
    if bullets:
        zh_body = summary + "\n" + "\n".join(f"· {b}" for b in bullets)
    # OSS 失败时仍可在企微内嵌一段中文，避免点进纯英文站
    item["_inline_summary_zh"] = (zh_body or "")[:500]
    item["summary_zh"] = (zh_body or "")[:4000]

    html = _render_summary_html(cn_title, time_str, src, link, summary, bullets)
    try:
        abs_path.parent.mkdir(parents=True, exist_ok=True)
        abs_path.write_text(html, encoding="utf-8")
        print(f"[摘要] 已写入 {rel}", flush=True)
    except OSError as e:
        print(f"[摘要] 写入失败: {e}", flush=True)
        # 本地都写不了仍保留内嵌摘要供企微使用
        try:
            from intel_store import persist_article_enrichment

            persist_article_enrichment(
                link,
                title=title,
                summary=item.get("summary") or "",
                category=item.get("category") or "",
                title_zh=cn_title,
                summary_zh=zh_body[:4000],
            )
        except Exception as e2:
            print(f"[摘要] 回写情报库失败: {e2}", flush=True)
        return ""

    from oss_utils import oss_enabled, oss_object_key, upload_html

    url = ""
    if not oss_enabled():
        print("[摘要] 未配置 OSS，企微将用内嵌中文摘要（请在 Secrets 配置 OSS_*）", flush=True)
    else:
        day, slug = _summary_day_slug(link, published_str)
        try:
            oss_url = upload_html(oss_object_key(day, slug), html)
            print(f"[摘要] 已上传 OSS: {oss_url}", flush=True)
            from preview_proxy import to_readable_url

            url = to_readable_url(oss_url)
        except Exception as e:
            print(f"[摘要] OSS 上传失败，企微改用内嵌摘要: {e}", flush=True)

    # 回写情报库：中文标题/摘要/链接 + 标签/CVE/实体（外链优先可读快照）
    try:
        from intel_store import persist_article_enrichment

        persist_article_enrichment(
            link,
            title=title,
            summary=item.get("summary") or "",
            category=item.get("category") or "",
            title_zh=cn_title,
            summary_zh=zh_body[:4000],
            summary_url=url or "",
        )
    except Exception as e:
        print(f"[摘要] 回写情报库失败: {e}", flush=True)
    return url


def _lookup_article_row(link: str) -> dict:
    """从库取父事件标题/中文标题/摘要链，失败返回空 dict。"""
    link = (link or "").strip()
    if not link:
        return {}
    try:
        conn = sqlite3.connect(DB_PATH, timeout=10)
        try:
            cur = conn.execute("PRAGMA table_info(articles)")
            cols = {r[1] for r in cur.fetchall()}
            select = ["title", "summary", "link", "author", "source_url", "published_str"]
            for c in ("title_zh", "summary_url", "summary_zh"):
                if c in cols:
                    select.append(c)
            row = conn.execute(
                f"SELECT {', '.join(select)} FROM articles WHERE link = ? LIMIT 1",
                (link,),
            ).fetchone()
            if not row:
                return {}
            return dict(zip(select, row))
        finally:
            conn.close()
    except Exception:
        return {}


def _display_title_zh(
    title: str, title_zh: str = "", *, translate: bool = True, summary: str = ""
) -> str:
    """展示用中文标题。外文标题一律重新改写；中文标题才复用已有 title_zh。"""
    full = (title or "").strip()
    zh = (title_zh or "").strip()
    raw = full[:80] + ("..." if len(full) > 80 else "")
    if not full:
        return zh[:80] + ("..." if len(zh) > 80 else "")
    try:
        from config import TRANSLATE_ENABLED
    except ImportError:
        TRANSLATE_ENABLED = True
    if translate and TRANSLATE_ENABLED and _should_translate_title(full):
        t, ok = _translate_title_for_display(full, summary=summary)
        if ok and t:
            return f"{t}（译）"
        if zh:
            return zh[:80] + ("..." if len(zh) > 80 else "")
        return raw
    if zh:
        return zh[:80] + ("..." if len(zh) > 80 else "")
    return raw


def _parent_item_for_summary(parent_row: dict, fallback_title: str, fallback_link: str) -> dict:
    return {
        "title": parent_row.get("title") or fallback_title,
        "summary": parent_row.get("summary") or parent_row.get("summary_zh") or "",
        "link": parent_row.get("link") or fallback_link,
        "author": parent_row.get("author") or "",
        "source_url": parent_row.get("source_url") or "",
        "published_str": parent_row.get("published_str") or "",
        "summary_url": parent_row.get("summary_url") or "",
    }


def _build_single_category_content(category, items):
    """构建单个分类的 Markdown 内容（使用 comment 灰色字体，视觉更紧凑）"""
    try:
        from config import TRANSLATE_ENABLED
    except ImportError:
        TRANSLATE_ENABLED = True
    emoji = CATEGORY_STYLE.get(category, "📌")
    lines = [f"### {emoji} {category}", ""]
    for item in items:
        full = (item.get("title") or "").strip()
        title = _display_title_zh(
            full,
            item.get("title_zh") or "",
            translate=True,
            summary=item.get("summary") or "",
        )
        parent_title_raw = (item.get("_followup_of_title") or "").strip()
        parent_link = (item.get("_followup_of_link") or "").strip()
        is_fu = bool(item.get("is_followup")) and bool(parent_title_raw or parent_link)
        if is_fu and "【跟进】" not in title:
            title = f"【跟进】{title}"
        link = item.get("link") or ""
        time_str = item.get("published_str") or ""
        feed_url = item.get("source_url") or ""
        st = item.get("source_type") or _source_type_for_feed_url(feed_url)
        src = _source_bracket_label(item.get("author") or "", st, feed_url)
        title_safe = (title or "").replace("]", "］").replace("[", "［")
        this_summary_url = (item.get("summary_url") or "").strip()
        need_zh_body = bool(
            full and (is_fu or _needs_chinese_body_summary(item, full))
        )
        # 外媒/日文/Skylance：必须尽量出中文摘要（与标题翻译开关解耦）
        if _body_summary_enabled() and need_zh_body:
            this_summary_url = _ensure_chinese_body_summary(item, title) or this_summary_url
            if this_summary_url:
                item["summary_url"] = this_summary_url
        inline_zh = (
            item.get("_inline_summary_zh")
            or item.get("summary_zh")
            or ""
        ).strip()

        # 外媒：标题点进中文摘要；原文单独给出（源站无中文版）
        click_url = this_summary_url if (need_zh_body and this_summary_url) else link
        lines.append(f"[{title_safe}]({click_url})")
        if category == "重大安全事件":
            pri = item.get("incident_priority")
            if pri not in ("high", "medium", "low"):
                pri = major_incident_priority(full, item.get("summary") or "")
            pri_t = _MAJOR_INCIDENT_PRIORITY_LABEL.get(pri, "🟢 低优先级")
            lines.append(f"> {pri_t}　{time_str}（{src}）")
        else:
            lines.append(f"> {time_str}（{src}）")

        if is_fu:
            if this_summary_url and click_url != this_summary_url:
                lines.append(f"> [中文摘要]({this_summary_url})")
            elif this_summary_url and link:
                lines.append(f"> [原文]({link})")
            elif inline_zh:
                one = re.sub(r"\s+", " ", inline_zh)[:220]
                lines.append(f"> 摘要：{one}")
                if link:
                    lines.append(f"> [原文]({link})")
            parent_row = _lookup_article_row(parent_link) if parent_link else {}
            stored_parent_zh = (
                (parent_row.get("title_zh") or "").strip()
                or parent_title_raw
            )
            stored_parent_zh = re.sub(r"^\s*【\s*跟进\s*】\s*", "", stored_parent_zh).strip()
            parent_zh = stored_parent_zh or _display_title_zh(
                parent_row.get("title") or parent_title_raw,
                parent_row.get("title_zh") or "",
                translate=True,
                summary=parent_row.get("summary") or "",
            )
            parent_item = _parent_item_for_summary(
                parent_row, parent_title_raw, parent_link
            )
            parent_sum = (parent_row.get("summary_url") or "").strip()
            if _body_summary_enabled() and (parent_row.get("title") or parent_title_raw):
                need = _needs_chinese_body_summary(
                    parent_item, parent_row.get("title") or parent_title_raw
                ) or _should_translate_title(
                    parent_row.get("title") or parent_title_raw or ""
                )
                if need or not parent_sum:
                    parent_sum = (
                        _ensure_chinese_body_summary(parent_item, parent_zh) or parent_sum
                    )
            if parent_zh:
                psafe = parent_zh.replace("]", "］").replace("[", "［")
                if parent_sum:
                    lines.append(f"> 关联此前：[{psafe}]({parent_sum})")
                    if parent_link:
                        lines.append(f"> [原文]({parent_link})")
                elif parent_link:
                    lines.append(f"> 关联此前：[{psafe}]({parent_link})")
                else:
                    lines.append(f"> 关联此前：{psafe}")
        elif need_zh_body:
            if this_summary_url:
                # 标题已链到摘要时，只补原文；否则单独给中文摘要
                if click_url == this_summary_url:
                    if link:
                        lines.append(f"> [原文]({link})")
                else:
                    lines.append(f"> [中文摘要]({this_summary_url})")
            elif inline_zh:
                one = re.sub(r"\s+", " ", inline_zh)[:220]
                lines.append(f"> 摘要：{one}")
                if link and click_url != link:
                    lines.append(f"> [原文]({link})")
            elif link and click_url != link:
                lines.append(f"> [原文]({link})")
        lines.append("")
    return "\n".join(lines).strip()


def _is_ioc_alert_item(item):
    """是否为国家网络安全通报中心监管预警稿（抓取正文尝试 IOC 特殊格式）。"""
    return is_regulatory_ioc_alert(item.get("author") or "", item.get("title") or "")


def send_wechat_per_category(webhook, items_by_category):
    """按分类分别推送，每个类型一条消息。重点防范类单独抓正文提取 IOC 后按特殊格式推送。"""
    for i, category in enumerate(CATEGORY_ORDER):
        items = items_by_category.get(category, [])
        if not items:
            continue
        if i > 0:
            time.sleep(0.3)
        # 监管机构预警：重点防范类若有有效 IOC 则用特殊格式，否则用基础格式；均可 @ 值班同事
        if category == "监管机构预警":
            mentions = _regulatory_mention_userids()
            ioc_items = [x for x in items if _is_ioc_alert_item(x)]
            normal_items = [x for x in items if not _is_ioc_alert_item(x)]
            for item in ioc_items:
                time.sleep(0.3)
                content = _build_ioc_push_content(item)
                if content:
                    send_wechat(
                        webhook,
                        content,
                        use_markdown=False,
                        mention_userids=mentions,
                    )
                else:
                    normal_items.append(item)  # 无有效 IOC，并入基础格式
            items = normal_items
            if items:
                content = _build_single_category_content(category, items)
                # text + mentioned_list 才能可靠 @；有配置时监管预警走 text
                send_wechat(
                    webhook,
                    content,
                    use_markdown=not bool(mentions),
                    mention_userids=mentions or None,
                )
            continue
        if items:
            content = _build_single_category_content(category, items)
            send_wechat(webhook, content)


def _split_by_bytes(content, max_bytes):
    """按字节数分割，避免 UTF-8 中文超限"""
    chunks = []
    enc = "utf-8"
    while content:
        b = content.encode(enc)
        if len(b) <= max_bytes:
            chunks.append(content)
            break
        # 从 max_bytes 往前找换行符，避免截断
        cut = b[:max_bytes].rfind(b"\n")
        if cut <= 0:
            cut = max_bytes
        chunk = b[:cut].decode(enc, errors="ignore")
        chunks.append(chunk)
        content = content[len(chunk):].lstrip()
    return chunks


def _regulatory_mention_userids():
    """监管机构预警 @ 的企微 userid 列表。"""
    try:
        from config import WECHAT_REGULATORY_MENTION_USERIDS
        ids = WECHAT_REGULATORY_MENTION_USERIDS
        if isinstance(ids, (list, tuple)):
            return [str(x).strip() for x in ids if str(x).strip()]
    except ImportError:
        pass
    raw = (os.getenv("WECHAT_REGULATORY_MENTION_USERIDS") or "").strip()
    if not raw:
        return []
    try:
        v = json.loads(raw)
        if isinstance(v, list):
            return [str(x).strip() for x in v if str(x).strip()]
    except json.JSONDecodeError:
        pass
    return [x.strip() for x in raw.split(",") if x.strip()]


def _collector_webhook_url():
    """采集群 webhook；未配置则返回空字符串。"""
    try:
        url = (WECHAT_WEBHOOK_COLLECTOR or "").strip()
    except NameError:
        url = (os.getenv("WECHAT_WEBHOOK_COLLECTOR") or "").strip()
        bot_id = (os.getenv("WECHAT_COLLECTOR_BOT_ID") or "").strip()
        if not url and bot_id:
            url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={bot_id}"
    return url


def _send_wechat_to_url(webhook, content, use_markdown=True, mention_userids=None):
    """向指定 webhook 发送；失败则抛出异常。"""
    chunks = _split_by_bytes(content, MAX_CONTENT_BYTES)
    mentions = [str(x).strip() for x in (mention_userids or []) if str(x).strip()]
    max_attempts = 3
    post_timeout = 20

    for i, chunk in enumerate(chunks):
        if i > 0:
            time.sleep(0.3)
        if use_markdown:
            payload = {"msgtype": "markdown", "markdown": {"content": chunk}}
        else:
            text_body = {"content": chunk}
            if mentions and i == 0:
                text_body["mentioned_list"] = mentions
            payload = {"msgtype": "text", "text": text_body}
        last_err = None
        for attempt in range(1, max_attempts + 1):
            try:
                r = requests.post(webhook, json=payload, timeout=post_timeout)
                r.raise_for_status()
                j = r.json()
                if j.get("errcode") != 0:
                    print(f"企业微信返回错误: {j}")
                elif mentions and i == 0 and not use_markdown:
                    print(f"已 @ 成员: {', '.join(mentions)}", flush=True)
                last_err = None
                break
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                last_err = e
                print(f"发送失败（第 {attempt}/{max_attempts} 次）: {e}", flush=True)
                if attempt < max_attempts:
                    time.sleep(2 * attempt)
            except Exception as e:
                print(f"发送失败: {e}")
                raise
        if last_err is not None:
            raise last_err


def send_wechat(webhook, content, use_markdown=True, mention_userids=None):
    """发送到主群 webhook；若配置了采集群则同步发送相同内容（采集失败不影响主群）。"""
    _send_wechat_to_url(webhook, content, use_markdown, mention_userids)
    collector = _collector_webhook_url()
    if collector and collector.rstrip("/") != (webhook or "").rstrip("/"):
        try:
            _send_wechat_to_url(collector, content, use_markdown, mention_userids)
            print("已同步至采集群机器人", flush=True)
        except Exception as e:
            print(f"采集群发送失败（不影响主群）: {e}", flush=True)


def is_scheduled_time():
    """当前是否在定时推送时间窗口内（使用北京时区，兼容 GitHub Actions UTC 环境）"""
    return _get_scheduled_slot() is not None


def main():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA journal_mode = WAL")
    init_db(conn)
    # 修复：指纹误杀（如「银行」通配）导致的 dedup_skip，允许本轮重推
    _repair_false_dedup_skips(conn)
    known_meta = get_known_article_meta(conn)
    excluded_links = get_excluded_links(conn)
    pushed = get_pushed_links(conn)
    processed_links = set(known_meta.keys()) | excluded_links

    # 1. 并行拉取所有源
    raw_entries = []

    def fetch_one(feed_url, source_type):
        entries = fetch_feed(feed_url)
        return [(feed_url, source_type, e) for e in entries]

    with ThreadPoolExecutor(max_workers=8) as ex:
        futures = {ex.submit(fetch_one, url, st): (url, st) for url, st in FEEDS}
        for future in as_completed(futures):
            try:
                raw_entries.extend(future.result())
            except Exception as e:
                url, st = futures[future]
                print(f"拉取失败 {url}: {e}")

    # 2. 已入库/已剔除跳过；噪声规则过滤；仅新文章走 LLM 分类
    skipped_known = 0
    skipped_excluded = 0
    skipped_noise = 0
    noise_batch = []
    to_classify = []
    now_str = datetime.now().isoformat()
    for feed_url, source_type, entry in raw_entries:
        link = _normalize_entry_link(entry.get("link") or "", feed_url)
        if not link:
            continue
        if link in processed_links:
            if link in known_meta:
                skipped_known += 1
            else:
                skipped_excluded += 1
            continue
        title = (entry.get("title") or "").strip()
        summary = _entry_plain_text(entry) or (entry.get("summary") or "")
        author = get_author(entry)
        published_str = format_published(entry)
        noise_label = exclusion_reason(author, title, summary, source_type)
        if noise_label:
            noise_batch.append(
                (link, title, noise_label, author, feed_url, published_str, now_str)
            )
            processed_links.add(link)
            skipped_noise += 1
            continue
        to_classify.append((feed_url, source_type, entry))

    def _classify_entry(item):
        feed_url, source_type, entry = item
        link = _normalize_entry_link(entry.get("link") or "", feed_url)
        title = (entry.get("title") or "").strip()
        summary = _entry_plain_text(entry) or (entry.get("summary") or "")
        author = get_author(entry)
        published_str = format_published(entry)
        category, incident_priority = classify(author, title, summary, source_type)
        return (
            link,
            title,
            summary,
            category,
            incident_priority,
            author,
            feed_url,
            published_str,
            source_type,
        )

    all_new = []
    if to_classify:
        workers = max(1, min(int(os.getenv("LLM_CLASSIFY_WORKERS", "4")), 8))
        print(f"新文章 {len(to_classify)} 条待分类（并发 {workers}）", flush=True)
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for row in ex.map(_classify_entry, to_classify):
                all_new.append(row)
    if skipped_known:
        print(f"跳过已入库 {skipped_known} 条（不重复分类）", flush=True)
    if skipped_excluded:
        print(f"跳过已剔除 {skipped_excluded} 条", flush=True)
    if noise_batch:
        conn.executemany(
            """INSERT OR IGNORE INTO excluded
               (link, title, reason, author, source_url, published_str, excluded_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            noise_batch,
        )
        conn.commit()
        print(f"规则剔除噪声 {skipped_noise} 条（不入库、不分类）", flush=True)

    # 分类后：网安赛事若涉及高校/大学生，模型兜底剔除（不入库）
    if all_new:
        from classifier import should_block_campus_contest

        kept_new = []
        campus_batch = []
        campus_now = datetime.now().isoformat()
        for row in all_new:
            link, title, summary, category, incident_priority, author, feed_url, published_str, source_type = row
            if should_block_campus_contest(title, summary, category or ""):
                campus_batch.append(
                    (link, title, "校园赛事", author, feed_url, published_str, campus_now)
                )
                processed_links.add(link)
                continue
            kept_new.append(row)
        if campus_batch:
            conn.executemany(
                """INSERT OR IGNORE INTO excluded
                   (link, title, reason, author, source_url, published_str, excluded_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                campus_batch,
            )
            conn.commit()
            print(f"分类后剔除校园/大学生赛事 {len(campus_batch)} 条（不入库）", flush=True)
        all_new = kept_new

    known = set(known_meta.keys())

    new_realtime = []
    insert_now = datetime.now().isoformat()
    for link, title, summary, category, incident_priority, author, feed_url, published_str, source_type in all_new:
        if link in known:
            continue
        conn.execute(
            """INSERT OR IGNORE INTO articles
               (link, title, summary, category, incident_priority, author, source_url, published_str, first_seen_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (link, title, summary, category, incident_priority, author, feed_url, published_str, insert_now),
        )
        try:
            from intel_store import persist_article_enrichment

            title_zh = ""
            if title and _has_chinese(title) and not _should_translate_title(title):
                title_zh = title
            persist_article_enrichment(
                link,
                title=title,
                summary=summary or "",
                category=category or "",
                title_zh=title_zh,
                conn=conn,
            )
        except Exception as e:
            print(f"[情报] 新稿标注失败: {e}", flush=True)
        known.add(link)
        # 监管预警、重大事件→实时推送（公众号+网站均支持，以分类为准）
        if category in REALTIME_CATEGORIES and link not in pushed:
            dt_bj = _parse_published_to_beijing(published_str)
            if _realtime_should_queue_for_push(dt_bj):
                new_realtime.append({
                    "title": title,
                    "summary": summary or "",
                    "published_str": published_str,
                    "link": link,
                    "category": category,
                    "author": author or "",
                    "source_url": feed_url,
                    "source_type": source_type,
                    "incident_priority": incident_priority,
                })

    conn.commit()

    force_push_all = "--push-all-now" in sys.argv or os.getenv("PUSH_ALL_NOW") == "1"
    include_yesterday = "--with-yesterday" in sys.argv or os.getenv("SCHEDULED_INCLUDE_YESTERDAY") == "1"
    force_timed_digest = (
        force_push_all
        or "--push-now" in sys.argv
        or os.getenv("PUSH_SCHEDULED_NOW") == "1"
        or os.getenv("RSS_PUSH_MODE", "").strip().lower() in ("scheduled", "timed")
    )
    if force_timed_digest and not force_push_all:
        mode = "scheduled"
    else:
        mode = _get_run_mode()

    quiet_now = _is_quiet_hours_beijing_now()
    if quiet_now:
        print("提示: 北京静默时段（20:00–次日 6:00），不执行任何推送（拉取与入库已完成）。")

    # 2. 实时两类：轮巡 run；定时 9:30/15:30 run 也顺带推送（与定时档同次执行，便于去掉紧邻的 10:00/16:00 轮巡）
    #    或 --push-all-now 全量（静默时段不推）
    if not quiet_now and (mode == "poll" or mode == "scheduled" or force_push_all):
        realtime_items = _collect_realtime_to_push(conn, new_realtime, include_db_backlog=force_push_all)
        now_bj = _now_beijing()
        realtime_items = [
            x
            for x in realtime_items
            if _realtime_article_eligible_now(_parse_published_to_beijing(x.get("published_str")), now_bj)
        ]
        if realtime_items:
            realtime_items = _exclude_noise_items(conn, realtime_items)
            realtime_items = _dedupe_cross_source(conn, realtime_items)
        if realtime_items:
            by_cat = {}
            for item in realtime_items:
                by_cat.setdefault(item["category"], []).append(item)
            send_wechat_per_category(WECHAT_WEBHOOK, by_cat)
            for item in realtime_items:
                conn.execute(
                    "INSERT OR IGNORE INTO pushed (link, pushed_at, push_type) VALUES (?, ?, ?)",
                    (item["link"], datetime.now().isoformat(), "realtime"),
                )
            conn.commit()
            tag = "全量实时" if force_push_all else ("定时+实时" if mode == "scheduled" else "轮巡实时")
            print(f"{tag}推送 {len(realtime_items)} 条")
    elif new_realtime and mode not in ("poll", "scheduled") and not force_push_all:
        if quiet_now:
            print(f"提示: 有 {len(new_realtime)} 条实时类文章已入库，当前为静默时段，将在次日 6:00 后轮巡补推。")
        else:
            print(f"提示: 有 {len(new_realtime)} 条实时类文章已入库，当前非轮巡/定时时段，将在 6/18 整点轮巡或 9:30/12:00/15:30/17:30 定时中推送")

    # 3. 定时档：原四类 + AI 两类（9:30 时间窗；12:00/15:30/17:30 当天）或强制汇总；静默时段不推
    slot = _get_scheduled_slot()
    if (
        not quiet_now
        and (force_push_all or (mode == "scheduled" and (slot is not None or force_timed_digest)))
    ):
        ph = ",".join("?" * len(TIMED_PUSH_CATEGORIES))
        cur = conn.execute(
            f"""SELECT link, title, published_str, category, author, source_url, summary,
                       IFNULL(title_zh, '') FROM articles
               WHERE category IN ({ph}) AND link NOT IN (SELECT link FROM pushed)
                 AND link NOT IN (SELECT link FROM excluded)""",
            tuple(TIMED_PUSH_CATEGORIES),
        )
        rows = cur.fetchall()
        # --push-now --with-yesterday：临时把定时档六类扩到「今天或昨天」（北京），不沿用 9:30 时间窗
        if force_timed_digest and include_yesterday:
            rows = [
                r for r in rows
                if _is_today_or_yesterday_beijing(_parse_published_to_beijing(r[2]))
            ]
        elif slot == (9, 30):
            rows = [
                r for r in rows
                if _is_in_930_window(_parse_published_to_beijing(r[2]))
            ]
        elif slot in ((12, 0), (15, 30), (17, 30)):
            rows = [
                r for r in rows
                if _is_today_beijing(_parse_published_to_beijing(r[2]))
            ]
        elif force_timed_digest:
            rows = [
                r for r in rows
                if _is_today_beijing(_parse_published_to_beijing(r[2]))
            ]
        if rows:
            row_items = []
            for row in rows:
                link, title, published_str, category, author, source_url, summary = row[:7]
                title_zh = (row[7] if len(row) > 7 else "") or ""
                su = source_url or ""
                st = _source_type_for_feed_url(su)
                row_items.append({
                    "title": title,
                    "title_zh": title_zh,
                    "published_str": published_str,
                    "link": link,
                    "category": category,
                    "author": author or "",
                    "source_url": su,
                    "source_type": st,
                    "summary": summary or "",
                })
            row_items = _exclude_noise_items(conn, row_items)
            row_items = _dedupe_cross_source(conn, row_items)
            try:
                from vuln_push_filter import filter_timed_items_for_vuln_push

                row_items, vuln_skipped = filter_timed_items_for_vuln_push(row_items)
            except Exception as e:
                print(f"[漏洞过滤] 加载失败，按原样推送: {e}", flush=True)
                vuln_skipped = []
            if vuln_skipped:
                now_skip = datetime.now().isoformat()
                for item in vuln_skipped:
                    conn.execute(
                        "INSERT OR IGNORE INTO pushed (link, pushed_at, push_type) VALUES (?, ?, ?)",
                        (item["link"], now_skip, "vuln_filtered"),
                    )
                    reason = item.get("_vuln_skip_reason") or "未命中推送条件"
                    print(
                        f"[漏洞过滤] 跳过推送: {(item.get('title') or '')[:48]} ({reason})",
                        flush=True,
                    )
                conn.commit()
                print(f"[漏洞过滤] 本轮跳过 {len(vuln_skipped)} 条漏洞（已入库，不发企微）", flush=True)
            # 新闻/赛事/AI 四类：默认仅进日报 PDF；国家重点/重大AI/全国赛才发企微
            try:
                from soft_category_filter import filter_timed_items_for_soft_categories

                row_items, soft_skipped = filter_timed_items_for_soft_categories(row_items)
            except Exception as e:
                print(f"[软推送] 加载失败，按原样推送: {e}", flush=True)
                soft_skipped = []
            if soft_skipped:
                # 仅日报的英文稿仍生成中文摘要（供 PDF / 知识库），不发企微
                for item in soft_skipped:
                    try:
                        t = (item.get("title") or "").strip()
                        if t and _needs_chinese_body_summary(item, t):
                            _ensure_chinese_body_summary(item, t)
                    except Exception as e:
                        print(
                            f"[软推送] 预生成摘要失败: {(item.get('title') or '')[:40]} ({e})",
                            flush=True,
                        )
                now_soft = datetime.now().isoformat()
                for item in soft_skipped:
                    conn.execute(
                        "INSERT OR IGNORE INTO pushed (link, pushed_at, push_type) VALUES (?, ?, ?)",
                        (item["link"], now_soft, "digest_only"),
                    )
                    reason = item.get("_soft_skip_reason") or "仅日报"
                    print(
                        f"[软推送] 仅日报: {(item.get('title') or '')[:48]} ({reason})",
                        flush=True,
                    )
                conn.commit()
                print(
                    f"[软推送] 本轮 {len(soft_skipped)} 条进 PDF、不发企微",
                    flush=True,
                )
            if row_items:
                by_cat = {}
                for item in row_items:
                    by_cat.setdefault(item["category"], []).append(item)
                send_wechat_per_category(WECHAT_WEBHOOK, by_cat)
                now = datetime.now().isoformat()
                for item in row_items:
                    conn.execute(
                        "INSERT OR IGNORE INTO pushed (link, pushed_at, push_type) VALUES (?, ?, ?)",
                        (item["link"], now, "scheduled"),
                    )
                conn.commit()
                print(f"定时推送 {len(row_items)} 条")
            elif force_timed_digest and not vuln_skipped and not soft_skipped:
                hint = "（含昨天）" if include_yesterday else ""
                print(f"定时推送: 0 条{hint}（无待推送文章，可能已推送过）")
            elif force_timed_digest and (vuln_skipped or soft_skipped) and not row_items:
                print(
                    f"定时推送: 0 条（过滤后无企微推送；漏洞跳过 {len(vuln_skipped)}，仅日报 {len(soft_skipped)}）",
                    flush=True,
                )
        elif force_timed_digest:
            hint = "（含昨天）" if include_yesterday else ""
            print(f"定时推送: 0 条{hint}（无待推送文章，可能已推送过）")
    elif mode is None and not new_realtime and not quiet_now:
        print("提示: 当前不在轮巡时段(北京 6/18 整点) 或 定时档(9:30/12:00/15:30/17:30)；实时两类在轮巡/定时；定时档六类在上述定时点。使用 python main.py --push-now 仅推定时档，或 python main.py --push-all-now 全量推送。")

    # 知识库：历史文章归档到 OSS（可检索）
    try:
        from kb_archive import sync_knowledge_base_if_enabled

        sync_knowledge_base_if_enabled(conn)
    except Exception as e:
        print(f"[知识库] {e}", flush=True)

    # 每日要点 PDF：北京 18:00 轮巡后，或 --daily-brief / GENERATE_DAILY_BRIEF=1
    try:
        from daily_brief import generate_daily_brief, maybe_run_end_of_day_brief

        if "--daily-brief" in sys.argv or os.getenv("GENERATE_DAILY_BRIEF", "").strip() in (
            "1",
            "true",
            "yes",
            "on",
        ):
            brief_day = (os.getenv("DAILY_BRIEF_DATE") or "").strip() or None
            generate_daily_brief(
                brief_day, conn=conn, notify_wechat="--no-notify" not in sys.argv
            )
        else:
            maybe_run_end_of_day_brief(
                slot if mode == "scheduled" or force_timed_digest else None,
                conn,
                mode=mode,
            )
    except Exception as e:
        print(f"[每日要点] {e}", flush=True)

    conn.close()
    print("完成")


def test_llm():
    """测试 LLM API 是否可用（与分类相同：多模型则按顺序尝试）"""
    try:
        from llm_utils import call_llm_with_fallback, get_llm_providers
    except ImportError:
        print("无法加载 llm_utils")
        return
    providers = get_llm_providers()
    if not providers:
        print("未配置 LLM：需要 LLM_API_KEY + LLM_BASE_URL，以及 LLM_MODEL 或 LLM_MODELS / LLM_MODELS_JSON")
        return
    names = [p[2] for p in providers]
    print(f"测试 LLM 连接（按顺序最多 {len(providers)} 个）: {names}")
    try:
        content = call_llm_with_fallback(
            [{"role": "user", "content": "只回复：测试成功"}],
            max_tokens=20,
        )
        if content:
            print(f"✓ 成功！API 返回: {content[:80]}...")
        else:
            print("✗ 全部模型均未返回内容")
    except requests.exceptions.HTTPError as e:
        print(f"✗ HTTP 错误: {e}")
        if e.response is not None:
            try:
                err = e.response.json()
                print(f"  详情: {err}")
            except Exception:
                print(f"  响应: {e.response.text[:200]}")
        print("  可能原因：API Key 无效、未充值、模型名错误")
    except Exception as e:
        print(f"✗ 调用失败: {e}")


# --test-ioc 默认用国家网络安全通报中心文章测试（可传自定义 URL）
TEST_IOC_URL = "https://mp.weixin.qq.com/s/DeBK7x9fmAer3zfK4YQyFg"
TEST_IOC_TITLE = "国家通报10个境外恶意网址和IP威胁网络安全"


def test_ioc():
    """用历史文章测试 IOC 提取。无有效 IOC 时按基础格式推送。"""
    idx = sys.argv.index("--test-ioc") + 1 if "--test-ioc" in sys.argv else -1
    url = sys.argv[idx] if idx > 0 and idx < len(sys.argv) and not sys.argv[idx].startswith("-") else TEST_IOC_URL
    meta = _lookup_entry_meta_from_feeds(url)
    title = meta.get("title") or TEST_IOC_TITLE
    item = {
        "title": title,
        "link": url,
        "published_str": meta.get("published_str") or "",
        "author": meta.get("author") or IOC_ALERT_AUTHOR,
        "source_url": meta.get("source_url") or "",
        "source_type": meta.get("source_type") or "wewe_rss",
    }
    if not item["published_str"]:
        print("警告：RSS 未命中该链接，时间字段为空", flush=True)
    print(f"测试 IOC 提取: {url}")
    text = _fetch_article_text(url, title=title)
    pairs = _extract_iocs(text, title)
    print(f"提取到 {len(pairs)} 条 IOC")
    for i, p in enumerate(pairs, 1):
        print(f"  {i}. {p}")
    content = _build_ioc_push_content(item)
    if content:
        print("--- 有有效 IOC，特殊格式 ---")
        print(content)
        send_wechat(
            WECHAT_WEBHOOK,
            content,
            use_markdown=False,
            mention_userids=_regulatory_mention_userids(),
        )
        print("✓ 已推送（特殊格式）")
    else:
        print("--- 无有效 IOC，按基础格式 ---")
        by_cat = {"监管机构预警": [item]}
        send_wechat_per_category(WECHAT_WEBHOOK, by_cat)
        print("✓ 已推送（基础格式）")


def test_oss():
    """上传 ping.html 到 OSS，打印可打开的 URL（测国内连通）。"""
    from oss_utils import oss_enabled, test_upload_ping

    if not oss_enabled():
        print(
            "未配置 OSS。请设置环境变量或 config.py：\n"
            "  OSS_ACCESS_KEY_ID / OSS_ACCESS_KEY_SECRET\n"
            "  OSS_BUCKET / OSS_ENDPOINT\n"
            "  可选 OSS_PUBLIC_BASE_URL（自定义域名或桶外网域名）"
        )
        return
    try:
        url = test_upload_ping()
        print(f"✓ 已上传，请用手机/电脑打开:\n{url}")
    except Exception as e:
        print(f"✗ OSS 上传失败: {e}")


if __name__ == "__main__":
    if "--test-llm" in sys.argv:
        test_llm()
    elif "--test-ioc" in sys.argv:
        test_ioc()
    elif "--test-oss" in sys.argv:
        test_oss()
    elif "--sync-kb" in sys.argv:
        import sqlite3
        from kb_archive import sync_knowledge_base

        conn = sqlite3.connect(str(DB_PATH))
        init_db(conn)
        print(sync_knowledge_base(conn))
        conn.close()
    elif "--daily-brief-only" in sys.argv:
        from daily_brief import generate_daily_brief

        day = None
        if "--date" in sys.argv:
            i = sys.argv.index("--date")
            if i + 1 < len(sys.argv):
                day = sys.argv[i + 1]
        generate_daily_brief(day, notify_wechat="--no-notify" not in sys.argv)
    else:
        main()
