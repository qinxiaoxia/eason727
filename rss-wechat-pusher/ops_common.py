"""
运维共用：DB 路径、feedback 表、实体关键词匹配。
"""
from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
REPORTS_DIR = SCRIPT_DIR / "reports"

FEEDBACK_LABELS = ("good", "false_push", "miss_push", "wrong_cat")

_STOP = frozenset(
    """
    安全 攻击 入侵 泄露 外泄 勒索 漏洞 黑客 钓鱼 威胁 防护 应对 举措
    银行 金融 公司 企业 机构 系统 数据 用户 客户 服务 网络 信息 事件
    中国 美国 全球 国际 今日 近日 据悉 报道 消息 简报 官方 确认
    the and for with from that this have been were will into after
    attack breach ransomware hack cyber malware security data bank
    company firms firm systems system users news report briefing
    """.split()
)


def db_path() -> Path:
    env = (os.getenv("RSS_PUSH_DB") or "").strip()
    if env:
        return Path(env)
    if os.getenv("CI") and os.getenv("GITHUB_WORKSPACE"):
        return Path(os.getenv("GITHUB_WORKSPACE")) / "rss-wechat-pusher" / "rss_push.db"
    p = Path(os.path.expanduser("~/.rss-wechat-pusher"))
    p.mkdir(parents=True, exist_ok=True)
    return p / "rss_push.db"


def connect_db(path: Optional[Path] = None) -> sqlite3.Connection:
    p = path or db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    ensure_feedback_table(conn)
    return conn


def ensure_feedback_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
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
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_feedback_link ON feedback(link)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_feedback_created ON feedback(created_at)"
    )
    conn.commit()


def beijing_now_iso() -> str:
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def extract_entity_keys(title: str, limit: int = 12) -> List[str]:
    """从标题抽实体词：中文片段 / 英文专名 / 带数字短语；过滤过宽词。"""
    t = (title or "").strip()
    if not t:
        return []
    keys: List[str] = []
    seen = set()

    def _add(s: str) -> None:
        s = (s or "").strip()
        if len(s) < 2:
            return
        low = s.lower()
        if low in _STOP or s in _STOP:
            return
        if s in seen:
            return
        seen.add(s)
        keys.append(s)

    for m in re.finditer(r"[\u4e00-\u9fff]{2,12}", t):
        frag = m.group(0)
        if frag in _STOP:
            continue
        # 去掉过宽单段
        if frag in ("网络安全", "信息安全", "数据泄露", "勒索软件"):
            continue
        _add(frag)

    for m in re.finditer(r"[A-Za-z][A-Za-z0-9.&'’-]{2,}", t):
        _add(m.group(0))

    for m in re.finditer(r"\d+[\u4e00-\u9fff]{1,6}", t):
        _add(m.group(0))

    # 优先较长词
    keys.sort(key=lambda x: (-len(x), x))
    return keys[:limit]


def _article_blob(row: Any) -> str:
    parts = [
        row["title"] if "title" in row.keys() else "",
        row["title_zh"] if "title_zh" in row.keys() else "",
        row["summary"] if "summary" in row.keys() else "",
        row["summary_zh"] if "summary_zh" in row.keys() else "",
    ]
    return "\n".join(str(p or "") for p in parts)


def match_title_in_articles(
    conn: sqlite3.Connection,
    title: str,
    lookback_days: int = 14,
    min_hits: int = 1,
) -> Optional[Dict[str, Any]]:
    """
    用实体词在近 lookback_days 文章中找最佳命中。
    返回 {link, title, category, push_type, score, keys_hit} 或 None。
    """
    keys = extract_entity_keys(title)
    if not keys:
        return None
    days = max(1, min(int(lookback_days), 60))
    # 兼容缺列的旧库
    cur = conn.execute("PRAGMA table_info(articles)")
    cols = {r[1] for r in cur.fetchall()}
    select = ["a.link", "a.title", "a.category", "a.published_str", "a.first_seen_at", "a.summary"]
    for c in ("title_zh", "summary_zh"):
        if c in cols:
            select.append(f"a.{c}")
    sql = f"""
        SELECT {', '.join(select)},
               (SELECT p.push_type FROM pushed p WHERE p.link = a.link LIMIT 1) AS push_type
        FROM articles a
        WHERE (
            substr(IFNULL(a.published_str,''),1,10) >= date('now', '-{days} days')
            OR substr(IFNULL(a.first_seen_at,''),1,10) >= date('now', '-{days} days')
        )
    """
    rows = conn.execute(sql).fetchall()
    best = None
    best_score = 0
    for row in rows:
        blob = _article_blob(row)
        if not blob.strip():
            continue
        hit = [k for k in keys if k.lower() in blob.lower() or k in blob]
        # 长词加权
        score = sum(2 if len(k) >= 4 else 1 for k in hit)
        # 标题几乎包含
        at = (row["title"] or "")
        if title and (title[:16] in at or at[:16] in title):
            score += 3
        if score < (2 if min_hits <= 1 else min_hits + 1) and len(hit) < min_hits:
            continue
        if len(hit) < min_hits and score < 3:
            continue
        if score > best_score:
            best_score = score
            best = {
                "link": row["link"],
                "title": row["title"],
                "category": row["category"] or "",
                "push_type": row["push_type"] or "",
                "published_str": row["published_str"] or "",
                "score": score,
                "keys_hit": hit[:6],
            }
    # 要求至少命中一个「够长」实体，或 score>=3
    if not best:
        return None
    if best["score"] < 2 and not any(len(k) >= 4 for k in best["keys_hit"]):
        return None
    return best


def classify_gap_bucket(hit: Optional[Dict[str, Any]]) -> str:
    """
    missing | in_db_not_wechat | wechat_pushed | dedup_skip
    """
    if not hit:
        return "missing"
    pt = (hit.get("push_type") or "").strip()
    if pt in ("realtime", "scheduled"):
        return "wechat_pushed"
    if pt == "dedup_skip":
        return "dedup_skip"
    if pt in ("digest_only",) or not pt:
        return "in_db_not_wechat"
    return "in_db_not_wechat"


def snapshot_for_link(conn: sqlite3.Connection, link: str) -> Tuple[str, str, str]:
    """title, category, push_type"""
    row = conn.execute(
        "SELECT title, category FROM articles WHERE link = ? LIMIT 1", (link,)
    ).fetchone()
    title = (row["title"] if row else "") or ""
    cat = (row["category"] if row else "") or ""
    prow = conn.execute(
        "SELECT push_type FROM pushed WHERE link = ? LIMIT 1", (link,)
    ).fetchone()
    pt = (prow["push_type"] if prow else "") or ""
    return title, cat, pt


def add_feedback(
    conn: sqlite3.Connection,
    link: str,
    label: str,
    note: str = "",
    who: str = "",
) -> int:
    label = (label or "").strip().lower()
    if label not in FEEDBACK_LABELS:
        raise ValueError(f"label 须为 {', '.join(FEEDBACK_LABELS)}")
    link = (link or "").strip()
    if not link:
        raise ValueError("link 不能为空")
    title, cat, pt = snapshot_for_link(conn, link)
    cur = conn.execute(
        """
        INSERT INTO feedback
          (link, label, note, who, created_at, title_snap, category_snap, push_type_snap)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            link,
            label,
            (note or "").strip()[:500],
            (who or "").strip()[:64] or "ops",
            beijing_now_iso(),
            title[:300],
            cat[:64],
            pt[:32],
        ),
    )
    conn.commit()
    return int(cur.lastrowid)


def list_feedback(
    conn: sqlite3.Connection,
    days: int = 14,
    label: str = "",
    limit: int = 100,
) -> List[sqlite3.Row]:
    days = max(1, min(int(days), 90))
    limit = max(1, min(int(limit), 500))
    if label:
        return conn.execute(
            """
            SELECT * FROM feedback
            WHERE substr(created_at,1,10) >= date('now', ?)
              AND label = ?
            ORDER BY id DESC LIMIT ?
            """,
            (f"-{days} days", label, limit),
        ).fetchall()
    return conn.execute(
        """
        SELECT * FROM feedback
        WHERE substr(created_at,1,10) >= date('now', ?)
        ORDER BY id DESC LIMIT ?
        """,
        (f"-{days} days", limit),
    ).fetchall()


def feedback_stats(conn: sqlite3.Connection, days: int = 7) -> Dict[str, int]:
    days = max(1, min(int(days), 90))
    rows = conn.execute(
        """
        SELECT label, COUNT(*) AS n FROM feedback
        WHERE substr(created_at,1,10) >= date('now', ?)
        GROUP BY label
        """,
        (f"-{days} days",),
    ).fetchall()
    out = {k: 0 for k in FEEDBACK_LABELS}
    for r in rows:
        out[str(r["label"])] = int(r["n"])
    return out
