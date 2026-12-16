"""
每日要点：汇总北京「当天」已入库资讯 → LLM 提炼要点 → 生成 PDF → 上传 OSS → 可选企微通知。

用法：
  python daily_brief.py              # 今天
  python daily_brief.py --date 2026-03-20
  python main.py --daily-brief       # 由 main 收尾调用
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# 保证同目录可 import
_ROOT = Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _now_beijing_date() -> str:
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")
    except Exception:
        return datetime.utcnow().strftime("%Y-%m-%d")


def _db_path() -> Path:
    try:
        from main import DB_PATH

        return Path(DB_PATH)
    except Exception:
        return _ROOT / "rss_push.db"


def _beijing_day_from_pushed_at(ts: str) -> str:
    """pushed_at → 北京日历日。无时区时按 UTC（GitHub Actions），再转 Asia/Shanghai。"""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo

    raw = (ts or "").strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return raw[:10] if len(raw) >= 10 else ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d")


def _pushed_type_map_on_beijing_day(
    conn: sqlite3.Connection, day: str, *, for_brief: bool = True
) -> Dict[str, str]:
    """
    当天（北京）pushed：link → push_type。
    for_brief=True 时仅日报收录类型（realtime/scheduled/digest_only）。
    """
    try:
        cur = conn.execute("PRAGMA table_info(pushed)")
        cols = {row[1] for row in cur.fetchall()}
        if "push_type" in cols:
            if for_brief:
                cur = conn.execute(
                    "SELECT link, pushed_at, push_type FROM pushed "
                    "WHERE COALESCE(push_type,'') IN ('','realtime','scheduled','digest_only')"
                )
            else:
                cur = conn.execute("SELECT link, pushed_at, push_type FROM pushed")
            rows = cur.fetchall()
        else:
            cur = conn.execute("SELECT link, pushed_at FROM pushed")
            rows = [(a, b, "scheduled") for a, b in cur.fetchall()]
    except Exception:
        return {}
    out: Dict[str, str] = {}
    for link, pushed_at, ptype in rows:
        if not link:
            continue
        if _beijing_day_from_pushed_at(pushed_at or "") != day:
            continue
        pt = (ptype or "").strip() or "scheduled"
        # 同一链接多类型时，企微推送优先于仅日报
        prev = out.get(link) or ""
        rank = {"realtime": 3, "scheduled": 2, "digest_only": 1, "vuln_filtered": 0}
        if rank.get(pt, 0) >= rank.get(prev, -1):
            out[link] = pt
    return out


def _beijing_day_push_counts(conn: sqlite3.Connection, day: str) -> Dict[str, int]:
    """当天各 push_type 计数（含 vuln_filtered，供首页结构数字）。"""
    counts: Dict[str, int] = {}
    try:
        cur = conn.execute("PRAGMA table_info(pushed)")
        cols = {row[1] for row in cur.fetchall()}
        if "push_type" not in cols:
            return counts
        cur = conn.execute("SELECT link, pushed_at, push_type FROM pushed")
        for link, pushed_at, ptype in cur.fetchall():
            if not link:
                continue
            if _beijing_day_from_pushed_at(pushed_at or "") != day:
                continue
            pt = (ptype or "").strip() or "scheduled"
            counts[pt] = counts.get(pt, 0) + 1
    except Exception:
        return counts
    return counts


def _articles_for_day(conn: sqlite3.Connection, day: str) -> List[Dict[str, Any]]:
    """
    日报收录：当天已发企微 + digest_only（四类日常不推、只进 PDF）。
    不含 vuln_filtered 等。
    """
    type_map = _pushed_type_map_on_beijing_day(conn, day, for_brief=True)
    if not type_map:
        return []

    cur = conn.execute("PRAGMA table_info(articles)")
    cols = {row[1] for row in cur.fetchall()}
    has_intel = "title_zh" in cols and "summary_url" in cols
    if has_intel:
        sql = """SELECT link, title, summary, category, incident_priority, author, published_str,
                        title_zh, summary_zh, summary_url
                 FROM articles
                 WHERE link IN ({ph})
                 ORDER BY
                   CASE category
                     WHEN '监管机构预警' THEN 0
                     WHEN '重大安全事件' THEN 1
                     WHEN '漏洞信息' THEN 2
                     WHEN '网安新闻资讯' THEN 3
                     WHEN '网安赛事资讯' THEN 4
                     WHEN 'AI与信息安全技术' THEN 5
                     WHEN 'AI行业资讯' THEN 6
                     ELSE 9
                   END,
                   published_str DESC"""
    else:
        sql = """SELECT link, title, summary, category, incident_priority, author, published_str
                 FROM articles
                 WHERE link IN ({ph})
                 ORDER BY published_str DESC"""
    links = list(type_map.keys())
    ph = ",".join("?" * len(links))
    cur = conn.execute(sql.format(ph=ph), links)
    rows = []
    for row in cur.fetchall():
        if has_intel:
            link, title, summary, category, pri, author, published_str, title_zh, summary_zh, summary_url = row
        else:
            link, title, summary, category, pri, author, published_str = row
            title_zh = summary_zh = summary_url = ""
        display = (title_zh or "").strip() or (title or "")
        rows.append(
            {
                "link": link or "",
                "title": display,
                "title_orig": title or "",
                "summary": ((summary_zh or summary or ""))[:600],
                "category": category or "其他资讯",
                "incident_priority": pri or "",
                "author": author or "",
                "published_str": published_str or "",
                "summary_url": (summary_url or "").strip(),
                "is_english": False,
                "push_type": type_map.get(link or "", "scheduled"),
            }
        )
    return rows


_CAT_ORDER = (
    "监管机构预警",
    "重大安全事件",
    "漏洞信息",
    "网安新闻资讯",
    "网安赛事资讯",
    "AI与信息安全技术",
    "AI行业资讯",
    "其他资讯",
)

_CAT_COLORS = {
    "监管机构预警": "#B91C1C",
    "重大安全事件": "#C2410C",
    "漏洞信息": "#A16207",
    "网安新闻资讯": "#1D4ED8",
    "网安赛事资讯": "#7C3AED",
    "AI与信息安全技术": "#0F766E",
    "AI行业资讯": "#0369A1",
    "其他资讯": "#57534E",
}


# 明显中文媒体域名：这些一般不需要「中文摘要」外链
# 注意：skylancesecurity.com 国内常打不开，不要放这里（需走中文摘要页）
_CN_HOST_HINTS = (
    "weixin.qq.com",
    "mp.weixin",
    "4hou.com",
    "anquanke.com",
    "freebuf.com",
    "secrss.com",
    "cnvd.org.cn",
    "cac.gov.cn",
    "miit.gov.cn",
    "cert.org.cn",
    "hkcert.org",
    "yijinglab",
    "aqniu.com",
    "ithome.com",
    "zhihu.com",
)


def _host_looks_chinese(link: str) -> bool:
    from urllib.parse import urlparse

    host = (urlparse(link or "").netloc or "").lower()
    if not host:
        return False
    if host.endswith(".cn") or host.endswith(".com.cn"):
        return True
    return any(h in host for h in _CN_HOST_HINTS)


def _lookup_existing_summary_url(link: str, published_str: str, extra_days: Optional[List[str]] = None) -> str:
    """若推送时已上传过中文摘要 HTML，直接复用 OSS 链接（多日期兜底）。"""
    try:
        from main import _summary_day_slug
        from oss_utils import object_exists, oss_enabled, oss_object_key, oss_public_url
    except Exception:
        return ""
    if not oss_enabled() or not link:
        return ""
    day0, slug = _summary_day_slug(link, published_str or "")
    days = [day0]
    for d in extra_days or []:
        if d and d not in days:
            days.append(d)
    for day in days:
        key = oss_object_key(day, slug)
        if object_exists(key):
            return oss_public_url(key)
    return ""


def _is_oss_summary_url(url: str) -> bool:
    u = (url or "").strip().lower()
    if not u:
        return False
    return "aliyuncs.com" in u or ".oss-" in u or "/oss-" in u


def _apply_workbuddy_to_summary_urls(articles: List[Dict[str, Any]]) -> None:
    """PDF 内中文摘要链接走 Workbuddy 可读快照（与企微推送一致）；已是快照则跳过。"""
    try:
        from preview_proxy import preview_proxy_enabled, to_readable_urls
    except Exception as e:
        print(f"[每日要点] 无法加载摘要预览: {e}", flush=True)
        return
    if not preview_proxy_enabled():
        return
    oss_urls = []
    for a in articles:
        u = (a.get("summary_url") or "").strip()
        if _is_oss_summary_url(u):
            oss_urls.append(u)
    if not oss_urls:
        return
    mapped = to_readable_urls(oss_urls)
    n = 0
    for a in articles:
        u = (a.get("summary_url") or "").strip()
        readable = mapped.get(u) or ""
        if readable and readable != u:
            a["summary_url"] = readable
            n += 1
    if n:
        print(f"[每日要点] 中文摘要已换 Workbuddy 可读链 {n}/{len(oss_urls)}", flush=True)
    elif oss_urls:
        print(
            f"[每日要点] Workbuddy 未返回可读链，PDF 仍为 OSS 原链 x{len(oss_urls)}",
            flush=True,
        )


def _batch_translate_titles(titles: List[str]) -> Dict[str, str]:
    """批量译标题，返回 {原文: 中文}。Qwen-MT 逐条译；其它模型一次 JSON。"""
    from llm_utils import call_llm_with_fallback, get_llm_providers, is_mt_model

    titles = [t.strip() for t in titles if (t or "").strip()]
    providers = get_llm_providers("translate")
    if not titles or not providers:
        return {}
    titles = titles[:40]
    use_mt = any(is_mt_model(m) for _, _, m in providers)

    if use_mt:
        out: Dict[str, str] = {}
        for src in titles:
            raw = call_llm_with_fallback(
                [{"role": "user", "content": src}],
                max_tokens=256,
                purpose="translate",
            )
            zh = (raw or "").strip()
            if zh and re.search(r"[\u4e00-\u9fff]", zh):
                out[src] = zh
        print(f"[每日要点] 批量译标题成功 {len(out)}/{len(titles)} (mt)", flush=True)
        return out

    numbered = "\n".join(f"{i}. {t}" for i, t in enumerate(titles, 1))
    system = (
        "你是网安资讯标题翻译。用户给出编号的英文标题列表。"
        "只输出 JSON 对象：{\"1\":\"中文标题\",\"2\":\"中文标题\"}，键为编号字符串。"
        "每条译成简洁通顺的简体中文；专有名词可保留英文；不要解释。"
    )
    raw = call_llm_with_fallback(
        [{"role": "user", "content": numbered}],
        max_tokens=min(80 * len(titles) + 200, 2500),
        system=system,
        purpose="translate",
    )
    if not raw:
        print("[每日要点] 批量译标题失败（LLM 无返回，可能额度不足）", flush=True)
        return {}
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
        print("[每日要点] 批量译标题 JSON 解析失败", flush=True)
        return {}
    out = {}
    for i, src in enumerate(titles, 1):
        zh = (data.get(str(i)) or data.get(i) or "").strip()
        if zh and re.search(r"[\u4e00-\u9fff]", zh):
            out[src] = zh
    print(f"[每日要点] 批量译标题成功 {len(out)}/{len(titles)}", flush=True)
    return out


def _enrich_articles_for_brief(
    articles: List[Dict[str, Any]],
    *,
    brief_day: str = "",
    ensure_missing_summary: bool = True,
    ensure_limit: int = 20,
) -> List[Dict[str, Any]]:
    """
    英文标题译成中文；英文稿附「原文 + 中文摘要」链接（优先复用 OSS，缺失时少量补生成）。
    """
    try:
        from main import (
            _ensure_chinese_body_summary,
            _needs_chinese_body_summary,
            _should_translate_title,
        )
    except Exception as e:
        print(f"[每日要点] 无法加载翻译能力: {e}", flush=True)
        return articles

    need_zh_idxs = []
    for i, a in enumerate(articles):
        orig = (a.get("title") or "").strip()
        a["title_orig"] = orig
        need_title_zh = _should_translate_title(orig)
        foreign = need_title_zh or (bool(a.get("link")) and not _host_looks_chinese(a["link"]))
        a["is_english"] = bool(foreign)
        a["_need_title_zh"] = need_title_zh
        if need_title_zh:
            need_zh_idxs.append(i)

    translated = _batch_translate_titles(
        [articles[i]["title_orig"] for i in need_zh_idxs]
    )
    for i in need_zh_idxs:
        src = articles[i]["title_orig"]
        if src in translated:
            articles[i]["title"] = translated[src]

    attempts = 0
    for a in articles:
        if not a.get("is_english"):
            a.pop("_need_title_zh", None)
            continue
        extra = [brief_day] if brief_day else []
        # 库内已有摘要链优先（可能已是 Workbuddy）；否则查 OSS 原链，最后再补生成
        url = (a.get("summary_url") or "").strip()
        if not url:
            url = _lookup_existing_summary_url(
                a.get("link") or "", a.get("published_str") or "", extra_days=extra
            )
        item = {
            "title": a.get("title_orig") or a.get("title") or "",
            "link": a.get("link") or "",
            "summary": a.get("summary") or "",
            "published_str": a.get("published_str") or "",
            "author": a.get("author") or "",
            "source_url": a.get("source_url") or "",
        }
        if (
            not url
            and ensure_missing_summary
            and attempts < ensure_limit
            and _needs_chinese_body_summary(item, item["title"])
        ):
            attempts += 1
            try:
                # _ensure_chinese_body_summary 内部已走 Workbuddy
                url = _ensure_chinese_body_summary(item, a.get("title") or item["title"]) or ""
            except Exception as e:
                print(f"[每日要点] 补摘要失败: {e}", flush=True)
                url = ""
        a["summary_url"] = url or ""
        a.pop("_need_title_zh", None)

    # 复用 OSS 原链时统一换成可读快照（企微推送同逻辑）
    _apply_workbuddy_to_summary_urls(articles)
    return articles


_BRIEF_SYSTEM = (
    "你是面向单位分管领导的网络安全情报参谋（不是标题搬运工）。"
    "根据资讯列表输出 JSON（不要 markdown 围栏）：\n"
    '{"overview":"120-200字态势总览","finance_outlook":"150-280字金融·交易·博彩网安态势",'
    '"bullets":["要点1"],"watch":["需关注1"],'
    '"followups":[{"parent":"须填写真实原事件标题","update":"须填写真实进展标题"}]}\n'
    "【overview】先判断整体温度（平静/偏紧/多发），再点出 1～2 个主线（如勒索蔓延、供应链、监管加压），"
    "最后点到对本单位值班的含义；禁止只写「共收录N条」。\n"
    "【finance_outlook】写「金融 / 交易 / 马会 / 博彩福彩」网安态势（全球银行/博彩为第一优先级）：\n"
    "  - 有相关条目：归纳攻击面（勒索/泄露/供应链/欺诈/核心系统或交易中断）、地域与机构类型、是否跟进升级；"
    "    用「态势判断 + 依据事件（点名机构/类型，勿堆砌标题）+ 值班启示」三段式，要透彻、可汇报；\n"
    "  - 交易/零售品牌遭勒索影响收银或交易，可写入，但须标明属「交易」而非银行；\n"
    "  - 无相关条目：明确写「本期未见金融/交易/博彩实害公开信息」，并补一句外围风险，勿编造事故。\n"
    "【bullets】5到8条。硬性：【重点关注】必须写入；【事件跟进】须写明系此前事件后续；"
    "其次实害、金融支付保险、交易中断、监管、高危漏洞。每条用完整中文句，点出「谁+发生了什么+为何要紧」，禁止整句照抄英文标题。\n"
    "【watch】0到3条，写仍未闭合、需盯防的线索。\n"
    "【followups】0到5条，仅确有实质进展者；parent 与 update **必须逐字抄自列表中的真实标题**"
    "（可含【跟进】前缀），禁止自行改写、概括或写「通报了/通知了」类句子。\n"
    "全文中文；CVE/产品名可英文。严禁编造列表中没有的事实。"
)


def _parse_brief_json(raw: str) -> Optional[Dict[str, Any]]:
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
        return None
    if not isinstance(data, dict):
        return None
    overview = (data.get("overview") or "").strip()
    finance_outlook = (data.get("finance_outlook") or "").strip()
    bullets = [str(x).strip() for x in (data.get("bullets") or []) if str(x).strip()][:8]
    watch = [str(x).strip() for x in (data.get("watch") or []) if str(x).strip()][:3]
    _fu_bad = frozenset(
        {
            "原事件",
            "进展",
            "今日进展",
            "update",
            "parent",
            "须填写真实原事件标题",
            "须填写真实进展标题",
        }
    )
    followups: List[Dict[str, str]] = []
    for row in data.get("followups") or []:
        if not isinstance(row, dict):
            continue
        parent = str(row.get("parent") or "").strip()
        update = str(row.get("update") or "").strip()
        if not parent or not update:
            continue
        if parent in _fu_bad or update in _fu_bad:
            continue
        if len(parent) < 8 or len(update) < 8:
            continue
        followups.append({"parent": parent, "update": update})
        if len(followups) >= 5:
            break
    if not overview and not bullets and not finance_outlook:
        return None
    return {
        "overview": overview,
        "finance_outlook": finance_outlook,
        "bullets": bullets,
        "watch": watch,
        "followups": followups,
    }


def _parent_pool_for_followups(conn: sqlite3.Connection, day: str, days: int = 7) -> List[Dict[str, Any]]:
    """近 N 日重大安全事件 / 高危漏洞，作跟进父事件池。"""
    days = max(1, min(int(days or 7), 30))
    try:
        cur = conn.execute(
            f"""SELECT link, title, IFNULL(summary,''), category, IFNULL(incident_priority,'')
                FROM articles
                WHERE category IN ('重大安全事件', '漏洞信息', '监管机构预警')
                  AND (
                    substr(IFNULL(published_str,''),1,10) >= date('{day}', '-{days} days')
                    OR substr(IFNULL(first_seen_at,''),1,10) >= date('{day}', '-{days} days')
                  )
                ORDER BY published_str DESC
                LIMIT 200"""
        )
    except Exception:
        try:
            cur = conn.execute(
                """SELECT link, title, IFNULL(summary,''), category, IFNULL(incident_priority,'')
                   FROM articles
                   WHERE category IN ('重大安全事件', '漏洞信息', '监管机构预警')
                   ORDER BY published_str DESC LIMIT 120"""
            )
        except Exception:
            return []
    out = []
    for link, title, summary, category, pri in cur.fetchall():
        out.append(
            {
                "link": link or "",
                "title": title or "",
                "summary": (summary or "")[:400],
                "category": category or "",
                "incident_priority": pri or "",
            }
        )
    return out


def _fallback_brief(label: str, articles: List[Dict[str, Any]]) -> Dict[str, Any]:
    from collections import Counter

    c = Counter((a.get("category") or "其他") for a in articles)
    parts = [f"{k}{v}条" for k, v in c.most_common()]
    wl_n = 0
    try:
        from watchlist import is_watchlist_hit

        wl_n = sum(
            1
            for a in articles
            if is_watchlist_hit(a.get("title") or "", a.get("summary") or "")
        )
    except Exception:
        pass
    finance = (
        f"{label} 重点赛道相关公开信息约 {wl_n} 条；其余以通用网安资讯为主。"
        if wl_n
        else f"{label} 未见明显金融/交易/博彩实害公开信息，外围仍需关注勒索与供应链风险外溢。"
    )
    return {
        "overview": f"{label} 共收录 {len(articles)} 条（{'、'.join(parts[:6])}）。",
        "finance_outlook": finance,
        "bullets": [
            f"[{a.get('category') or ''}] {a.get('title') or ''}" for a in articles[:8]
        ],
        "watch": [],
        "followups": [],
    }


def _llm_period_brief(
    label: str,
    articles: List[Dict[str, Any]],
    *,
    period_hint: str = "当日",
) -> Dict[str, Any]:
    """共用：日报 / 周报 LLM 提炼。"""
    from llm_utils import call_llm_with_fallback, get_llm_providers

    if not get_llm_providers() or not articles:
        return _fallback_brief(label, articles)

    def _rank_key(a: dict) -> tuple:
        fu = 0 if a.get("is_followup") else 1
        wl = 1
        try:
            from watchlist import is_watchlist_hit

            if is_watchlist_hit(a.get("title") or "", a.get("summary") or ""):
                wl = 0
        except Exception:
            pass
        return (wl, fu)

    ranked = sorted(articles, key=_rank_key)
    finance_lines = []
    lines = []
    for i, a in enumerate(ranked[:60], 1):
        sum_bit = (a.get("summary") or "").replace("\n", " ").strip()[:100]
        flags = []
        is_wl = False
        try:
            from watchlist import is_watchlist_hit as _wl

            if _wl(a.get("title") or "", a.get("summary") or ""):
                flags.append("【重点关注】")
                is_wl = True
        except Exception:
            pass
        if a.get("is_followup"):
            flags.append("【事件跟进】")
            parent = (a.get("_followup_of_title") or "").strip()
            if parent:
                sum_bit = (
                    f"原事件:{parent[:40]} | {sum_bit}" if sum_bit else f"原事件:{parent[:40]}"
                )
        flag = "".join(flags)
        line = (
            f"{i}. {flag}[{a.get('category') or ''}] {a.get('title') or ''}"
            + (f" | {sum_bit}" if sum_bit else "")
        )
        lines.append(line)
        if is_wl:
            finance_lines.append(line)

    user = (
        f"周期：{label}（{period_hint}）\n"
        f"共 {len(articles)} 条；下列优先摘录 {min(60, len(articles))} 条。\n"
        f"其中【重点关注】（金融/交易/马会/博彩福彩+安全）{len(finance_lines)} 条，"
        f"写 finance_outlook 时务必吃透这些条目"
        + ("；若为 0 条也要按规则写「未见实害」判断。\n" if not finance_lines else "。\n")
        + "【重点关注】必须进 bullets；【事件跟进】须写明系此前后续并填 followups。\n\n"
        + "—— 资讯列表 ——\n"
        + "\n".join(lines)
    )
    if finance_lines:
        user += "\n\n—— 重点赛道子集（写态势时优先）——\n" + "\n".join(finance_lines[:20])
    user += (
        "\n\n请输出 overview、finance_outlook、bullets、watch、followups。"
        "finance_outlook 要达到可直接念给领导听的深度，不要流水账。"
    )
    raw = call_llm_with_fallback(
        [{"role": "user", "content": user}],
        max_tokens=2200,
        system=_BRIEF_SYSTEM,
    )
    parsed = _parse_brief_json(raw or "")
    if parsed:
        if not (parsed.get("finance_outlook") or "").strip():
            parsed["finance_outlook"] = _fallback_brief(label, articles)["finance_outlook"]
        return parsed
    print(f"[要点] LLM 失败，使用兜底（{label}）", flush=True)
    return _fallback_brief(label, articles)


def _llm_daily_brief(day: str, articles: List[Dict[str, Any]]) -> Dict[str, Any]:
    return _llm_period_brief(day, articles, period_hint="每日要点")


def _find_cjk_font() -> Tuple[str, int]:
    """
    返回 (字体路径, ttc_subfontIndex)。
    优先仓库内 TTF（简体），避免 Helvetica 导致中文乱码；
    NotoSansCJK.ttc 的 index 0 常为日文，简体一般用 2。
    """
    home = Path.home()
    candidates: List[Tuple[str, int]] = [
        # 仓库自带（Actions/本地一致）
        (str(_ROOT / "fonts" / "AlibabaPuHuiTi-Regular.ttf"), 0),
        (str(_ROOT / "fonts" / "NotoSansSC-Regular.otf"), 0),
        (str(_ROOT / "fonts" / "NotoSansSC-Regular.ttf"), 0),
        # 本机常见
        (str(home / "Library/Fonts/Alibaba-PuHuiTi-Regular.ttf"), 0),
        ("/Library/Fonts/Arial Unicode.ttf", 0),
        # Ubuntu fonts-noto-cjk：简体通常为 subfontIndex=2
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 2),
        ("/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf", 0),
        ("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc", 2),
        ("/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc", 2),
        # macOS 黑体（多 face）
        ("/System/Library/Fonts/STHeiti Light.ttc", 1),
        ("/System/Library/Fonts/STHeiti Light.ttc", 0),
        ("/System/Library/Fonts/STHeiti Medium.ttc", 0),
    ]
    for path, idx in candidates:
        if Path(path).is_file():
            return path, idx
    raise RuntimeError(
        "未找到可用中文字体。请将 AlibabaPuHuiTi-Regular.ttf 放到 rss-wechat-pusher/fonts/，"
        "或在 CI 安装 fonts-noto-cjk。"
    )


def _register_cjk_font() -> str:
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    if "CJK" in pdfmetrics.getRegisteredFontNames():
        return "CJK"
    font_path, sub = _find_cjk_font()
    last_err = None
    # TTC 多试几个 index，防止简体落在别的 face
    indices = [sub] + [i for i in (0, 1, 2, 3) if i != sub]
    if not font_path.lower().endswith(".ttc"):
        indices = [0]
    for idx in indices:
        try:
            if font_path.lower().endswith(".ttc"):
                pdfmetrics.registerFont(TTFont("CJK", font_path, subfontIndex=idx))
            else:
                pdfmetrics.registerFont(TTFont("CJK", font_path))
            # 冒烟：确保能取到常用汉字宽度
            from reportlab.pdfbase.pdfmetrics import stringWidth

            w = stringWidth("网安银行", "CJK", 10)
            if w <= 0:
                raise RuntimeError("stringWidth=0")
            print(f"[每日要点] 使用字体: {font_path} (ttcIndex={idx})", flush=True)
            return "CJK"
        except Exception as e:
            last_err = e
            continue
    raise RuntimeError(f"中文字体注册失败: {font_path} ({last_err})")


def _hex_color(hex_str: str):
    from reportlab.lib.colors import Color

    h = (hex_str or "#333333").lstrip("#")
    return Color(int(h[0:2], 16) / 255, int(h[2:4], 16) / 255, int(h[4:6], 16) / 255)


def _category_bar_chart(counts: Dict[str, int], font_name: str, width: float):
    """分类条数横向条形图（ReportLab Drawing，无额外依赖）。"""
    from reportlab.graphics.shapes import Drawing, Rect, String, Line

    items = [(c, counts.get(c, 0)) for c in _CAT_ORDER if counts.get(c, 0) > 0]
    extras = [(c, n) for c, n in sorted(counts.items()) if c not in _CAT_ORDER and n > 0]
    items.extend(extras)
    if not items:
        return None
    max_n = max(n for _, n in items) or 1
    row_h = 14
    top = 8
    left_label = 92
    bar_max = max(width - left_label - 36, 80)
    h = top + row_h * len(items) + 6
    d = Drawing(width, h)
    d.add(String(0, h - 10, "当日分类条数", fontName=font_name, fontSize=8, fillColor=_hex_color("#57534E")))
    for i, (cat, n) in enumerate(items):
        y = h - top - (i + 1) * row_h
        color = _hex_color(_CAT_COLORS.get(cat, "#57534E"))
        short = cat if len(cat) <= 8 else cat[:7] + "…"
        d.add(String(0, y + 2, short, fontName=font_name, fontSize=8, fillColor=_hex_color("#292524")))
        bw = max(4.0, bar_max * (n / max_n))
        d.add(Rect(left_label, y, bw, 9, fillColor=color, strokeColor=color, strokeWidth=0.5))
        d.add(String(left_label + bw + 4, y + 1, str(n), fontName=font_name, fontSize=8, fillColor=_hex_color("#44403C")))
    d.add(Line(0, 1, width, 1, strokeColor=_hex_color("#E7E5E4"), strokeWidth=0.5))
    return d


def _stat_blocks(
    *,
    total: int,
    wechat_n: int,
    digest_n: int,
    summary_n: int,
    vuln_skip_n: int,
    font_name: str,
    page_width: float,
):
    from reportlab.lib.colors import HexColor, white
    from reportlab.platypus import Table, TableStyle

    cells = [
        ("收录", str(total), "#1E3A5F"),
        ("企微已推", str(wechat_n), "#166534"),
        ("仅日报", str(digest_n), "#9A3412"),
        ("有中文摘要", str(summary_n), "#1D4ED8"),
    ]
    if vuln_skip_n:
        cells.append(("漏洞未推", str(vuln_skip_n), "#6B7280"))
    col_w = page_width / len(cells)
    data = [[f"{label}\n{val}" for label, val, _c in cells]]
    t = Table(data, colWidths=[col_w] * len(cells))
    style_cmds = [
        ("FONTNAME", (0, 0), (-1, -1), font_name),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("ALIGN", (0, 0), (-1, -1), "CENTER"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TEXTCOLOR", (0, 0), (-1, -1), white),
        ("TOPPADDING", (0, 0), (-1, -1), 8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ]
    for i, (_l, _v, c) in enumerate(cells):
        style_cmds.append(("BACKGROUND", (i, 0), (i, 0), HexColor(c)))
    t.setStyle(TableStyle(style_cmds))
    return t


def build_pdf_bytes(
    day: str,
    brief: Dict[str, Any],
    articles: List[Dict[str, Any]],
    *,
    push_counts: Optional[Dict[str, int]] = None,
    followup_groups: Optional[List[Dict[str, Any]]] = None,
    list_articles: Optional[List[Dict[str, Any]]] = None,
    doc_kind: str = "每日要点",
) -> bytes:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        HRFlowable,
        Paragraph,
        SimpleDocTemplate,
        Spacer,
    )

    font_name = _register_cjk_font()
    push_counts = push_counts or {}

    buf = BytesIO()
    page_w = A4[0] - 36 * mm

    def _on_page(canvas, doc):
        canvas.saveState()
        canvas.setFillColor(_hex_color("#78716C"))
        canvas.setFont(font_name, 8)
        canvas.drawString(18 * mm, 10 * mm, f"内部参阅 · 网安情报{doc_kind}")
        canvas.drawRightString(A4[0] - 18 * mm, 10 * mm, f"{day}  ·  第 {doc.page} 页")
        canvas.setStrokeColor(_hex_color("#E7E5E4"))
        canvas.setLineWidth(0.6)
        canvas.line(18 * mm, 14 * mm, A4[0] - 18 * mm, 14 * mm)
        canvas.restoreState()

    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=18 * mm,
        title=f"网安情报{doc_kind} {day}",
    )
    styles = getSampleStyleSheet()
    title_s = ParagraphStyle(
        "T",
        parent=styles["Title"],
        fontName=font_name,
        fontSize=17,
        leading=24,
        textColor=_hex_color("#1C1917"),
        spaceAfter=4,
    )
    h_s = ParagraphStyle(
        "H",
        parent=styles["Heading2"],
        fontName=font_name,
        fontSize=12,
        leading=18,
        textColor=_hex_color("#1E3A5F"),
        spaceBefore=12,
        spaceAfter=6,
    )
    body_s = ParagraphStyle(
        "B",
        parent=styles["Normal"],
        fontName=font_name,
        fontSize=10,
        leading=15,
        textColor=_hex_color("#292524"),
        spaceAfter=4,
    )
    bullet_s = ParagraphStyle(
        "Bullet",
        parent=body_s,
        leftIndent=10,
        bulletIndent=0,
        spaceBefore=2,
        spaceAfter=3,
    )
    small_s = ParagraphStyle(
        "S",
        parent=styles["Normal"],
        fontName=font_name,
        fontSize=8.5,
        leading=12,
        textColor=_hex_color("#57534E"),
        spaceAfter=2,
    )
    cat_s = ParagraphStyle(
        "Cat",
        parent=h_s,
        fontSize=11,
        textColor=_hex_color("#1C1917"),
        spaceBefore=10,
        spaceAfter=4,
    )
    item_s = ParagraphStyle(
        "Item",
        parent=body_s,
        fontSize=9.5,
        leading=14,
        spaceBefore=3,
        spaceAfter=1,
    )

    def _esc(text: str) -> str:
        return (
            (text or "")
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
            .replace("\n", "<br/>")
        )

    def _title_href(a: Dict[str, Any]) -> str:
        """中文 → 原帖；外文/Skylance → 中文摘要（无摘要则退回原帖）。"""
        link = (a.get("link") or "").strip()
        summary_url = (a.get("summary_url") or "").strip()
        title = (a.get("title_orig") or a.get("title") or "").strip()
        is_skylance = "skylancesecurity.com" in (link or "").lower()
        is_foreign = bool(a.get("is_english")) or is_skylance
        if not is_foreign:
            try:
                from main import _should_translate_title

                is_foreign = _should_translate_title(title) or (
                    bool(link) and not _host_looks_chinese(link)
                )
            except Exception:
                is_foreign = bool(link) and not _host_looks_chinese(link)
        if is_foreign and summary_url:
            return summary_url
        return link

    def p(text: str, style=body_s):
        return Paragraph(_esc(text), style)

    def p_linked_title(
        title: str,
        href: str,
        style,
        *,
        prefix: str = "",
        suffix_html: str = "",
    ):
        """标题本身可点：有 href 则蓝字下划线，无则纯文本。"""
        t = _esc((title or "").strip() or "（无标题）")
        u = (href or "").strip()
        if u:
            href_esc = u.replace("&", "&amp;").replace('"', "%22")
            body = f'<link href="{href_esc}" color="blue"><u>{t}</u></link>'
        else:
            body = t
        return Paragraph(f"{_esc(prefix)}{body}{suffix_html}", style)

    def p_links(parts: List[Tuple[str, str]], style=small_s):
        bits = []
        for label, url in parts:
            u = (url or "").strip()
            if not u:
                continue
            href = u.replace("&", "&amp;").replace('"', "%22")
            bits.append(f'<link href="{href}" color="blue"><u>{_esc(label)}</u></link>')
        if not bits:
            return None
        return Paragraph("　".join(bits), style)

    wechat_n = sum(
        1
        for a in articles
        if (a.get("push_type") or "") in ("", "realtime", "scheduled")
    )
    digest_n = sum(1 for a in articles if (a.get("push_type") or "") == "digest_only")
    # 若 articles 未带 push_type，用 push_counts 兜底
    if not any(a.get("push_type") for a in articles) and push_counts:
        wechat_n = int(push_counts.get("realtime", 0) or 0) + int(
            push_counts.get("scheduled", 0) or 0
        )
        digest_n = int(push_counts.get("digest_only", 0) or 0)
    summary_n = sum(1 for a in articles if (a.get("summary_url") or "").strip())
    vuln_skip_n = int(push_counts.get("vuln_filtered", 0) or 0)

    cat_counts: Dict[str, int] = {}
    for a in articles:
        cat = a.get("category") or "其他资讯"
        cat_counts[cat] = cat_counts.get(cat, 0) + 1

    story: List[Any] = [
        p(f"网安情报{doc_kind}（{day}）", title_s),
        p("自动生成 · 内部参阅 · 金融态势与要点供汇报引用；细节以原文与中文摘要为准", small_s),
        Spacer(1, 6),
        _stat_blocks(
            total=len(articles),
            wechat_n=wechat_n,
            digest_n=digest_n,
            summary_n=summary_n,
            vuln_skip_n=vuln_skip_n,
            font_name=font_name,
            page_width=page_w,
        ),
        Spacer(1, 8),
    ]

    chart = _category_bar_chart(cat_counts, font_name, page_w)
    if chart is not None:
        story.append(chart)
        story.append(Spacer(1, 6))

    story.append(HRFlowable(width="100%", thickness=0.6, color=_hex_color("#D6D3D1"), spaceAfter=4))

    sec_n = 0

    def _next_sec(title: str) -> str:
        nonlocal sec_n
        sec_n += 1
        # 一、二、三…
        labels = "一二三四五六七八九十"
        lab = labels[sec_n - 1] if sec_n <= len(labels) else str(sec_n)
        return f"{lab}、{title}"

    # 重点赛道块（金融 / 交易 / 马会 / 博彩福彩；银行/博彩可 LLM 抬升）
    try:
        from watchlist import partition_watchlist

        watch_arts, _ = partition_watchlist(articles)
    except Exception:
        watch_arts = []
    if watch_arts:
        story.append(p(_next_sec("重点关注（金融 / 交易 / 马会 / 博彩福彩）"), h_s))
        for i, a in enumerate(watch_arts[:12], 1):
            cat = (a.get("category") or "").strip()
            prefix = f"{i}. [{cat}] " if cat else f"{i}. "
            story.append(
                p_linked_title(
                    (a.get("title") or "").strip(),
                    _title_href(a),
                    bullet_s,
                    prefix=prefix,
                )
            )
        story.append(Spacer(1, 4))

    # 事件跟进：统一「今日进展 → 原事件」；今日进展必须可点（对不上标题时按原事件反查跟进稿）
    def _norm_title_key(s: str) -> str:
        t = (s or "").strip().lower()
        t = re.sub(r"^【[^】]{0,40}】", "", t)
        t = re.sub(r"（译）|\(译\)|【译】", "", t)
        return re.sub(r"\s+", "", t)

    def _title_overlap_score(a: str, b: str) -> float:
        na, nb = _norm_title_key(a), _norm_title_key(b)
        if not na or not nb:
            return 0.0
        if na == nb or na in nb or nb in na:
            return 1.0
        score = 0.0
        for n in (10, 12, 16, 20, 24):
            if len(na) >= n and len(nb) >= n and na[:n] == nb[:n]:
                score = max(score, n / 24.0)
        # 专名/数字碎片：NemesIIS、Artea、CVE 等
        toks_a = set(re.findall(r"[A-Za-z][A-Za-z0-9\-.]{2,}|\d{4,}", a or ""))
        toks_b = set(re.findall(r"[A-Za-z][A-Za-z0-9\-.]{2,}|\d{4,}", b or ""))
        toks_a = {t.lower() for t in toks_a if t.lower() not in {"the", "and", "for", "with"}}
        toks_b = {t.lower() for t in toks_b if t.lower() not in {"the", "and", "for", "with"}}
        if toks_a and toks_b:
            inter = toks_a & toks_b
            if inter:
                score = max(score, 0.35 + 0.2 * min(len(inter), 3))
        # 中文连续 4 字窗
        cjk_a = re.findall(r"[\u4e00-\u9fff]{4,}", a or "")
        for w in cjk_a:
            if w in (b or ""):
                score = max(score, 0.55)
                break
        return score

    def _resolve_art_by_title(title: str, pool: List[Dict[str, Any]]) -> Dict[str, Any]:
        t = (title or "").strip()
        if not t:
            return {}
        best = None
        best_score = 0.0
        for a in pool:
            at = (a.get("title") or a.get("title_orig") or "").strip()
            if not at:
                continue
            score = _title_overlap_score(t, at)
            if score >= 0.99:
                return dict(a)
            if score > best_score:
                best_score = score
                best = a
        return dict(best) if best and best_score >= 0.45 else {}

    def _enrich_art(base: Dict[str, Any], title_fallback: str = "") -> Dict[str, Any]:
        art = dict(base or {})
        title = (art.get("title") or title_fallback or "").strip()
        if not art.get("title"):
            art["title"] = title
        link = (art.get("link") or "").strip()
        if link:
            for a in articles:
                if (a.get("link") or "") == link:
                    if not art.get("summary_url"):
                        art["summary_url"] = a.get("summary_url") or ""
                    art["is_english"] = bool(a.get("is_english") or art.get("is_english"))
                    art["title_orig"] = (
                        art.get("title_orig")
                        or a.get("title_orig")
                        or a.get("title")
                        or title
                    )
                    if a.get("title") and (
                        not art.get("title")
                        or _title_overlap_score(art.get("title") or "", a.get("title") or "") < 0.45
                    ):
                        # 改写句对不上时，改用库内真实标题，便于展示与点链
                        art["title"] = a.get("title") or title
                    break
            if not art.get("summary_url"):
                art["summary_url"] = _lookup_existing_summary_url(link, "") or ""
        return art

    def _find_update_art_for_parent(
        parent_title: str,
        parent_link: str,
        *,
        prefer_title: str = "",
    ) -> Dict[str, Any]:
        """按原事件反查跟进稿（规则组 / is_followup 标记 / 标题相近）；绝不返回原事件本身。"""
        pl = (parent_link or "").strip()
        pt = (parent_title or "").strip()

        def _not_parent(a: Dict[str, Any]) -> bool:
            lk = (a.get("link") or "").strip()
            if pl and lk and lk == pl:
                return False
            return True

        cands: List[Dict[str, Any]] = []
        for g in followup_groups or []:
            gpl = (g.get("parent_link") or "").strip()
            gpt = (g.get("parent_title") or "").strip()
            if (pl and gpl == pl) or (
                pt and gpt and _title_overlap_score(pt, gpt) >= 0.5
            ):
                for u in g.get("updates") or []:
                    if u and _not_parent(u):
                        cands.append(dict(u))
        for a in articles:
            if not a.get("is_followup"):
                continue
            if not _not_parent(a):
                continue
            of_l = (a.get("_followup_of_link") or "").strip()
            of_t = (a.get("_followup_of_title") or "").strip()
            if (pl and of_l == pl) or (
                pt and of_t and _title_overlap_score(pt, of_t) >= 0.5
            ):
                cands.append(dict(a))
        if not cands and prefer_title:
            hit = _resolve_art_by_title(prefer_title, list(articles))
            if hit and _not_parent(hit):
                # 解析到的须像跟进稿，不能只是原事件改写
                if hit.get("is_followup") or _title_overlap_score(
                    prefer_title, hit.get("title") or ""
                ) >= 0.45:
                    cands.append(hit)
        # 去重
        seen_l = set()
        uniq: List[Dict[str, Any]] = []
        for c in cands:
            lk = (c.get("link") or c.get("title") or "")[:180]
            if lk in seen_l:
                continue
            seen_l.add(lk)
            uniq.append(c)
        cands = uniq
        if not cands:
            return {}
        if prefer_title:
            cands.sort(
                key=lambda x: -_title_overlap_score(
                    prefer_title, (x.get("title") or "")
                )
            )
        for c in cands:
            en = _enrich_art(c, c.get("title") or "")
            if _title_href(en) and _not_parent(en):
                return en
        return {}

    fu_groups = list(followup_groups or [])
    llm_fus = list(brief.get("followups") or [])
    pool_for_resolve = list(articles)
    for g in fu_groups:
        for u in g.get("updates") or []:
            if u not in pool_for_resolve:
                pool_for_resolve.append(u)
    merged_rows: List[Dict[str, Any]] = []
    seen_update_keys = set()

    def _append_followup_row(
        u_art: Dict[str, Any],
        p_art: Dict[str, Any],
        *,
        update_title: str = "",
        parent_title: str = "",
    ) -> None:
        u_art = _enrich_art(u_art, update_title)
        p_art = _enrich_art(p_art, parent_title)
        plink = (p_art.get("link") or "").strip()
        # 误把原事件当成进展时，改按父事件反查
        if plink and (u_art.get("link") or "").strip() == plink:
            u_art = {}
        href_u = _title_href(u_art) if u_art else ""
        href_p = _title_href(p_art)
        if not href_u:
            alt = _find_update_art_for_parent(
                p_art.get("title") or parent_title,
                plink,
                prefer_title=update_title or (u_art.get("title") if u_art else "") or "",
            )
            if alt:
                u_art = alt
                href_u = _title_href(u_art)
        if not href_u or not u_art:
            # 无独立可点进展稿 → 不展示，避免「今日进展」黑字无链或与原事件重复
            return
        if plink and (u_art.get("link") or "").strip() == plink:
            return
        uk = (u_art.get("link") or update_title or u_art.get("title") or "")[:180]
        if not uk or uk in seen_update_keys:
            return
        seen_update_keys.add(uk)
        ut = (u_art.get("title") or update_title or "").strip()
        pt = (p_art.get("title") or parent_title or "（未匹配到原事件）").strip()
        merged_rows.append(
            {
                "update_art": u_art,
                "update_title": ut,
                "parent_art": p_art,
                "parent_title": pt,
                "href_u": href_u,
                "href_p": href_p,
            }
        )

    for g in fu_groups:
        pt = (g.get("parent_title") or "").strip()
        pl = (g.get("parent_link") or "").strip()
        parent_art = _enrich_art(
            {"title": pt, "link": pl, "summary_url": "", "is_english": False}, pt
        )
        if pl:
            for a in articles:
                if (a.get("link") or "") == pl:
                    parent_art = _enrich_art(a, pt)
                    break
        for u in (g.get("updates") or [])[:3]:
            ut = (u.get("title") or "").strip()
            if not ut:
                continue
            _append_followup_row(_enrich_art(u, ut), parent_art, update_title=ut, parent_title=pt)

    for row in llm_fus[:5]:
        parent = (row.get("parent") or "").strip()
        update = (row.get("update") or "").strip()
        if not parent or not update:
            continue
        if parent in ("原事件", "进展", "今日进展") or update in (
            "原事件",
            "进展",
            "今日进展",
        ):
            continue
        if any(
            _title_overlap_score(parent, g.get("parent_title") or "") >= 0.5
            for g in fu_groups
        ):
            continue
        u_art = _resolve_art_by_title(update, pool_for_resolve) or {"title": update}
        p_art = _resolve_art_by_title(parent, pool_for_resolve) or {"title": parent}
        _append_followup_row(u_art, p_art, update_title=update, parent_title=parent)

    if merged_rows:
        story.append(p(_next_sec("事件跟进（进展 / 改进措施）"), h_s))
        for row in merged_rows[:8]:
            story.append(
                p_linked_title(
                    row["update_title"],
                    row.get("href_u") or _title_href(row["update_art"]),
                    bullet_s,
                    prefix="· 今日进展：",
                )
            )
            story.append(
                p_linked_title(
                    row["parent_title"],
                    row.get("href_p") or _title_href(row["parent_art"]),
                    small_s,
                    prefix="　原事件：",
                )
            )
        story.append(Spacer(1, 4))

    story.append(p(_next_sec("态势总览"), h_s))
    story.append(p(brief.get("overview") or "（无）", body_s))

    # 金融/交易/博彩态势（领导汇报重点）
    fin = (brief.get("finance_outlook") or "").strip()
    story.append(p(_next_sec("金融·交易·博彩网络安全态势"), h_s))
    if fin:
        story.append(p(fin, body_s))
    else:
        story.append(
            p(
                "本期未见可归纳的金融/交易/博彩实害公开信息；请结合重点关注条目与外围勒索/供应链风险研判。",
                body_s,
            )
        )

    bullet_title = "本周要点" if "周" in (doc_kind or "") else "今日要点"
    story.append(p(_next_sec(bullet_title), h_s))
    for i, b in enumerate(brief.get("bullets") or [], 1):
        story.append(p(f"{i}. {b}", bullet_s))
    if brief.get("watch"):
        story.append(p(_next_sec("需持续关注"), h_s))
        for i, w in enumerate(brief["watch"], 1):
            story.append(p(f"{i}. {w}", bullet_s))

    display_list = list_articles if list_articles is not None else articles
    list_title = "本周条目一览" if "周" in (doc_kind or "") else "当日条目一览"
    story.append(p(_next_sec(list_title), h_s))
    story.append(p("同事件多源已合并；点标题打开原帖或中文摘要。", small_s))

    by_cat: Dict[str, List[Dict[str, Any]]] = {}
    for a in display_list:
        by_cat.setdefault(a.get("category") or "其他资讯", []).append(a)

    ordered_cats = [c for c in _CAT_ORDER if c in by_cat] + [
        c for c in by_cat if c not in _CAT_ORDER
    ]
    for cat in ordered_cats:
        rows = by_cat[cat]
        color = _CAT_COLORS.get(cat, "#57534E")
        story.append(
            Paragraph(
                f'<font color="{color}">●</font> <b>{_esc(cat)}</b>　{len(rows)} 条',
                cat_s,
            )
        )
        for a in rows[:40]:
            mark = ""
            pt = a.get("push_type") or ""
            if a.get("is_followup"):
                mark += "　<font color=\"#9A3412\" size=\"7\">[跟进]</font>"
            if int(a.get("_dup_count") or 0) > 0:
                mark += (
                    f"　<font color=\"#57534E\" size=\"7\">"
                    f"[另有{int(a['_dup_count'])}源]</font>"
                )
            if pt == "digest_only":
                mark += "　<font color=\"#9A3412\" size=\"7\">[仅日报]</font>"
            # 标题本身超链接：中文→原帖，外文→中文摘要；不再单独列「原文/摘要」
            story.append(
                p_linked_title(
                    (a.get("title") or "").strip(),
                    _title_href(a),
                    item_s,
                    prefix="· ",
                    suffix_html=mark,
                )
            )

    story.append(Spacer(1, 10))
    story.append(HRFlowable(width="100%", thickness=0.5, color=_hex_color("#D6D3D1"), spaceAfter=4))
    story.append(p("— 由 RSS 推送机器人自动生成 —", small_s))
    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return buf.getvalue()


def generate_daily_brief(
    day: Optional[str] = None,
    *,
    conn: Optional[sqlite3.Connection] = None,
    notify_wechat: bool = True,
) -> Dict[str, Any]:
    """生成并上传 PDF；返回 {day, count, pdf_url, json_url}。"""
    from oss_utils import brief_prefix, oss_enabled, upload_json, upload_pdf

    day = day or _now_beijing_date()
    own_conn = conn is None
    if own_conn:
        path = _db_path()
        if not path.is_file():
            print(f"[每日要点] 无数据库: {path}", flush=True)
            return {}
        conn = sqlite3.connect(str(path))

    try:
        articles = _articles_for_day(conn, day)
        if not articles:
            print(f"[每日要点] {day} 无文章，跳过", flush=True)
            return {"day": day, "count": 0}

        articles = _enrich_articles_for_brief(articles, brief_day=day)

        # 事件跟进挂靠 + 同事件列表合并
        from story_dedup import attach_followups_to_parents, merge_articles_for_display

        parent_pool = _parent_pool_for_followups(conn, day, days=7)
        # 父池含当日条目，便于同日首报+跟进
        parent_pool = parent_pool + [
            {
                "link": a.get("link") or "",
                "title": a.get("title") or "",
                "summary": a.get("summary") or "",
                "category": a.get("category") or "",
            }
            for a in articles
        ]
        followup_groups = attach_followups_to_parents(articles, parent_pool)
        # 回写 is_followup 到 articles（供 LLM / PDF）
        for g in followup_groups:
            for u in g.get("updates") or []:
                lk = u.get("link") or ""
                for a in articles:
                    if lk and (a.get("link") or "") == lk:
                        a["is_followup"] = True
                        a["_followup_of_title"] = g.get("parent_title")
                        a["_followup_of_link"] = g.get("parent_link")
        list_articles = merge_articles_for_display(articles)
        print(
            f"[每日要点] 跟进组 {len(followup_groups)}，"
            f"条目合并 {len(articles)}→{len(list_articles)}",
            flush=True,
        )

        brief = _llm_daily_brief(day, articles)
        # 规则挂靠兜底写入 brief.followups（LLM 未覆盖时）
        if followup_groups and not brief.get("followups"):
            brief["followups"] = [
                {
                    "parent": (g.get("parent_title") or "")[:80],
                    "update": ((g.get("updates") or [{}])[0].get("title") or "")[:120],
                }
                for g in followup_groups[:5]
                if (g.get("updates") or [])
            ]

        push_counts = _beijing_day_push_counts(conn, day)
        pdf_bytes = build_pdf_bytes(
            day,
            brief,
            articles,
            push_counts=push_counts,
            followup_groups=followup_groups,
            list_articles=list_articles,
            doc_kind="每日要点",
        )

        result = {
            "day": day,
            "count": len(articles),
            "brief": brief,
            "push_counts": push_counts,
            "followup_groups": len(followup_groups),
            "list_count": len(list_articles),
        }
        if oss_enabled():
            prefix = brief_prefix()
            pdf_url = upload_pdf(f"{prefix}{day}.pdf", pdf_bytes)
            json_url = upload_json(
                f"{prefix}{day}.json",
                {
                    "day": day,
                    "count": len(articles),
                    "brief": brief,
                    "push_counts": push_counts,
                    "articles": articles,
                    "list_articles": list_articles,
                    "followup_groups": followup_groups,
                },
            )
            result["pdf_url"] = pdf_url
            result["json_url"] = json_url
            print(f"[每日要点] 已上传 PDF: {pdf_url}", flush=True)
        else:
            out = _ROOT / "briefs"
            out.mkdir(exist_ok=True)
            local = out / f"{day}.pdf"
            local.write_bytes(pdf_bytes)
            result["pdf_url"] = str(local)
            print(f"[每日要点] 未配置 OSS，已写本地 {local}", flush=True)

        if notify_wechat:
            renotify = (os.getenv("DAILY_BRIEF_RENOTIFY") or "").strip().lower() in (
                "1",
                "true",
                "yes",
                "on",
            )
            if (os.getenv("DAILY_BRIEF_DATE") or "").strip():
                renotify = True
            if _already_notified_brief(conn, day) and not renotify:
                print(f"[每日要点] {day} 今日已推过 PDF，跳过重复发送", flush=True)
            else:
                if renotify and _already_notified_brief(conn, day):
                    print(f"[每日要点] {day} 强制重推 PDF（补发/RENOTIFY）", flush=True)
                _notify_wechat_pdf(day, pdf_bytes)
                _mark_brief_notified(conn, day)

        return result
    finally:
        if own_conn and conn is not None:
            conn.close()


def _brief_notify_meta_key(day: str) -> str:
    return f"daily_brief_notified:{day}"


def _already_notified_brief(conn: sqlite3.Connection, day: str) -> bool:
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        row = conn.execute(
            "SELECT v FROM meta WHERE k = ?", (_brief_notify_meta_key(day),)
        ).fetchone()
        return bool(row and (row[0] or "").strip())
    except Exception:
        return False


def _mark_brief_notified(conn: sqlite3.Connection, day: str) -> None:
    try:
        from datetime import datetime

        conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        conn.execute(
            "INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)",
            (_brief_notify_meta_key(day), datetime.now().isoformat(timespec="seconds")),
        )
        conn.commit()
    except Exception as e:
        print(f"[每日要点] 记录已推送状态失败: {e}", flush=True)


def _webhook_key(webhook: str) -> str:
    from urllib.parse import parse_qs, urlparse

    return (parse_qs(urlparse(webhook or "").query).get("key") or [""])[0].strip()


def _send_wechat_file(webhook: str, filename: str, data: bytes) -> None:
    """企微群机器人：上传并发送文件消息（直接推 PDF，无文字简述）。"""
    import requests

    key = _webhook_key(webhook)
    if not key:
        raise RuntimeError("webhook 缺少 key")
    # 企微文件上限约 20MB
    if len(data) > 19 * 1024 * 1024:
        raise RuntimeError(f"PDF 过大: {len(data)} bytes")
    upload_url = (
        f"https://qyapi.weixin.qq.com/cgi-bin/webhook/upload_media?key={key}&type=file"
    )
    files = {"media": (filename, data, "application/pdf")}
    r = requests.post(upload_url, files=files, timeout=60)
    r.raise_for_status()
    j = r.json()
    if j.get("errcode", 0) != 0 or not j.get("media_id"):
        raise RuntimeError(f"上传媒体失败: {j}")
    media_id = j["media_id"]
    r2 = requests.post(
        webhook,
        json={"msgtype": "file", "file": {"media_id": media_id}},
        timeout=30,
    )
    r2.raise_for_status()
    j2 = r2.json()
    if j2.get("errcode", 0) != 0:
        raise RuntimeError(f"发送文件失败: {j2}")


def _notify_wechat_pdf(day: str, pdf_bytes: bytes) -> None:
    """只推送 PDF 文件，不发文字概述。"""
    try:
        from main import WECHAT_WEBHOOK, _collector_webhook_url
    except Exception as e:
        print(f"[每日要点] 无法加载企微配置: {e}", flush=True)
        return
    filename = f"网安情报每日要点-{day}.pdf"
    hooks = []
    if WECHAT_WEBHOOK:
        hooks.append(("主群", WECHAT_WEBHOOK))
    try:
        collector = _collector_webhook_url()
    except Exception:
        collector = ""
    if collector and collector.rstrip("/") != (WECHAT_WEBHOOK or "").rstrip("/"):
        hooks.append(("采集群", collector))
    if not hooks:
        print("[每日要点] 未配置 WECHAT_WEBHOOK，跳过推送", flush=True)
        return
    for name, hook in hooks:
        try:
            _send_wechat_file(hook, filename, pdf_bytes)
            print(f"[每日要点] 已向{name}推送 PDF 文件", flush=True)
        except Exception as e:
            print(f"[每日要点] {name} PDF 推送失败: {e}", flush=True)


def _iter_beijing_days(end_day: str, days: int) -> List[str]:
    from datetime import datetime, timedelta

    days = max(1, min(int(days), 14))
    end = datetime.strptime(end_day[:10], "%Y-%m-%d").date()
    return [(end - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)]


def _articles_for_day_range(
    conn: sqlite3.Connection, end_day: str, days: int = 7
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """近 N 个北京日：企微已推 + digest_only 去重合并；附 push_counts。"""
    type_map: Dict[str, str] = {}
    push_counts: Dict[str, int] = {}
    for d in _iter_beijing_days(end_day, days):
        tm = _pushed_type_map_on_beijing_day(conn, d, for_brief=True)
        for link, pt in tm.items():
            prev = type_map.get(link) or ""
            rank = {"realtime": 3, "scheduled": 2, "digest_only": 1}
            if rank.get(pt, 0) >= rank.get(prev, -1):
                type_map[link] = pt
        for k, v in _beijing_day_push_counts(conn, d).items():
            push_counts[k] = push_counts.get(k, 0) + int(v or 0)
    if not type_map:
        return [], push_counts

    # 复用单日查询结构
    cur = conn.execute("PRAGMA table_info(articles)")
    cols = {row[1] for row in cur.fetchall()}
    has_intel = "title_zh" in cols and "summary_url" in cols
    links = list(type_map.keys())
    ph = ",".join("?" * len(links))
    if has_intel:
        sql = f"""SELECT link, title, summary, category, incident_priority, author, published_str,
                        title_zh, summary_zh, summary_url
                 FROM articles WHERE link IN ({ph})"""
    else:
        sql = f"""SELECT link, title, summary, category, incident_priority, author, published_str
                 FROM articles WHERE link IN ({ph})"""
    rows = conn.execute(sql, links).fetchall()
    out: List[Dict[str, Any]] = []
    for row in rows:
        if has_intel:
            link, title, summary, category, pri, author, published_str, title_zh, summary_zh, summary_url = row
        else:
            link, title, summary, category, pri, author, published_str = row
            title_zh = summary_zh = summary_url = ""
        display = (title_zh or "").strip() or (title or "")
        out.append(
            {
                "link": link or "",
                "title": display,
                "title_orig": title or "",
                "summary": summary or "",
                "summary_zh": (summary_zh or "").strip(),
                "category": category or "其他资讯",
                "incident_priority": pri or "",
                "author": author or "",
                "published_str": published_str or "",
                "summary_url": (summary_url or "").strip(),
                "push_type": type_map.get(link or "", "scheduled"),
            }
        )
    return out, push_counts


def generate_weekly_brief(
    end_day: Optional[str] = None,
    *,
    days: int = 7,
    conn: Optional[sqlite3.Connection] = None,
    notify_wechat: bool = False,
) -> Dict[str, Any]:
    """
    近 N 日周报 PDF：强化金融·类金融态势话术。
    默认不自动推企微（避免打扰）；需要时 notify_wechat=True 或 CLI 去掉 --no-notify。
    """
    from oss_utils import brief_prefix, oss_enabled, upload_json, upload_pdf

    end_day = end_day or _now_beijing_date()
    days = max(1, min(int(days or 7), 14))
    day_list = _iter_beijing_days(end_day, days)
    start_day = day_list[-1]
    label = f"{start_day}～{end_day}"
    own_conn = conn is None
    if own_conn:
        path = _db_path()
        if not path.is_file():
            print(f"[周报] 无数据库: {path}", flush=True)
            return {}
        conn = sqlite3.connect(str(path))

    try:
        articles, push_counts = _articles_for_day_range(conn, end_day, days=days)
        if not articles:
            print(f"[周报] {label} 无文章，跳过", flush=True)
            return {"day": label, "count": 0}

        articles = _enrich_articles_for_brief(articles, brief_day=end_day)
        from story_dedup import attach_followups_to_parents, merge_articles_for_display

        parent_pool = _parent_pool_for_followups(conn, end_day, days=max(days, 7))
        parent_pool = parent_pool + [
            {
                "link": a.get("link") or "",
                "title": a.get("title") or "",
                "summary": a.get("summary") or "",
                "category": a.get("category") or "",
            }
            for a in articles
        ]
        followup_groups = attach_followups_to_parents(articles, parent_pool)
        for g in followup_groups:
            for u in g.get("updates") or []:
                lk = u.get("link") or ""
                for a in articles:
                    if lk and (a.get("link") or "") == lk:
                        a["is_followup"] = True
                        a["_followup_of_title"] = g.get("parent_title")
                        a["_followup_of_link"] = g.get("parent_link")
        list_articles = merge_articles_for_display(articles)
        brief = _llm_period_brief(label, articles, period_hint=f"近{days}日周报")
        if followup_groups and not brief.get("followups"):
            brief["followups"] = [
                {
                    "parent": (g.get("parent_title") or "")[:80],
                    "update": ((g.get("updates") or [{}])[0].get("title") or "")[:120],
                }
                for g in followup_groups[:5]
            ]

        pdf_bytes = build_pdf_bytes(
            label,
            brief,
            articles,
            push_counts=push_counts,
            followup_groups=followup_groups,
            list_articles=list_articles,
            doc_kind="周报",
        )
        result: Dict[str, Any] = {
            "day": label,
            "count": len(articles),
            "brief": brief,
        }
        slug = f"weekly-{start_day}_{end_day}"
        if oss_enabled():
            prefix = brief_prefix()
            pdf_url = upload_pdf(pdf_bytes, f"{prefix}{slug}.pdf")
            json_url = upload_json(
                {
                    "kind": "weekly",
                    "start": start_day,
                    "end": end_day,
                    "count": len(articles),
                    "brief": brief,
                    "push_counts": push_counts,
                },
                f"{prefix}{slug}.json",
            )
            result["pdf_url"] = pdf_url
            result["json_url"] = json_url
            print(f"[周报] 已上传 PDF: {pdf_url}", flush=True)
        else:
            out = _ROOT / "briefs"
            out.mkdir(exist_ok=True)
            local = out / f"{slug}.pdf"
            local.write_bytes(pdf_bytes)
            result["pdf_url"] = str(local)
            print(f"[周报] 已写本地 {local}", flush=True)

        if notify_wechat:
            _notify_wechat_pdf(f"周报-{label}", pdf_bytes)
        return result
    finally:
        if own_conn and conn is not None:
            conn.close()


def maybe_run_end_of_day_brief(slot, conn: sqlite3.Connection, mode: str = None) -> None:
    """
    北京 18:00 整点跑完后出 PDF（不依赖必须是 poll，避免 FC 误触发 timed 时整天无 PDF）。
    17:30 定时档不自动发。可用 GENERATE_DAILY_BRIEF=1 强制；同日已推过则跳过。
    """
    force = (os.getenv("GENERATE_DAILY_BRIEF") or "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    try:
        from zoneinfo import ZoneInfo
        from datetime import datetime

        hour = datetime.now(ZoneInfo("Asia/Shanghai")).hour
    except Exception:
        hour = -1
    # 18 点无论 poll/scheduled 都出（FC 若把 18:00 打成 timed 也能兜底）
    is_evening_slot = hour == 18
    if not force and not is_evening_slot:
        return
    if (os.getenv("DAILY_BRIEF_ENABLED", "1") or "1").strip().lower() in (
        "0",
        "false",
        "no",
        "off",
    ):
        return
    try:
        day = (os.getenv("DAILY_BRIEF_DATE") or "").strip() or None
        generate_daily_brief(day, conn=conn, notify_wechat=True)
    except Exception as e:
        print(f"[每日要点] 生成失败: {e}", flush=True)


if __name__ == "__main__":
    day = None
    if "--date" in sys.argv:
        i = sys.argv.index("--date")
        if i + 1 < len(sys.argv):
            day = sys.argv[i + 1]
    notify = "--no-notify" not in sys.argv
    if "--weekly" in sys.argv:
        days = 7
        if "--days" in sys.argv:
            j = sys.argv.index("--days")
            if j + 1 < len(sys.argv):
                try:
                    days = int(sys.argv[j + 1])
                except ValueError:
                    days = 7
        # 周报默认不推企微；显式 --notify 才推
        r = generate_weekly_brief(
            day, days=days, notify_wechat=("--notify" in sys.argv)
        )
    else:
        r = generate_daily_brief(day, notify_wechat=notify)
    print(json.dumps({k: v for k, v in r.items() if k != "brief"}, ensure_ascii=False, indent=2))
    if r.get("brief"):
        b = r["brief"]
        print("\n--- finance_outlook ---\n", (b.get("finance_outlook") or "")[:500], flush=True)
        print("\n--- overview ---\n", (b.get("overview") or "")[:400], flush=True)
