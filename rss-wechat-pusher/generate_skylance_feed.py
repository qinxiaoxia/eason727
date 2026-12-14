#!/usr/bin/env python3
"""
抓取 Skylance 中文安全简报，生成本地 RSS 供 main.py 入库/分类/推送。

数据来源（公开页，非官方 API）：
  1) https://skylancesecurity.com/sitemap-briefings-recent.xml  — 近期刊物 URL
  2) 各 /zh/briefings/global-YYYY-MM-DD-* 详情页 — 标题与事件摘要

规则：
  - 默认只收「北京今日」及 lookback 天内的中文 global 简报
  - item.link 指向 Skylance 简报页；来源标注 skylancesecurity.com
  - 抓取失败时退出码 0（不阻断定时推送）；有旧 XML 则保留

环境变量：
  SKYLANCE_FEED_DISABLE=1
  SKYLANCE_FEED_FORCE=1       — 忽略时段/当日已抓限制
  SKYLANCE_LOOKBACK_DAYS=2    — 含今天共回溯天数
  SKYLANCE_MAX_ITEMS=60       — 最多条目，0=不截断
  SKYLANCE_FETCH_DETAIL=1     — 拉详情取中文标题（默认开；=0 仅用 slug）
  SKYLANCE_SITEMAP_URL        — 覆盖 sitemap 地址
  SKYLANCE_HTTP_PROXY         — 可选 HTTP(S) 代理
"""

from __future__ import annotations

import html
import os
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

SCRIPT_DIR = Path(__file__).resolve().parent
OUT_DIR = SCRIPT_DIR / "generated_feeds"
OUT_FILE = OUT_DIR / "skylance.xml"

SITEMAP_URL = (
    os.getenv("SKYLANCE_SITEMAP_URL")
    or "https://skylancesecurity.com/sitemap-briefings-recent.xml"
).strip()
SOURCE_LABEL = "skylancesecurity.com"
LIST_HOME = "https://skylancesecurity.com/zh/briefings"

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

# 中文 / 日文简报页（日文需后续译成中文摘要；国内原站常不可达）
_BRIEFING_RE = re.compile(
    r"^https://skylancesecurity\.com/(zh|ja)/briefings/(global|region)-(\d{4}-\d{2}-\d{2})-",
    re.I,
)


def _db_path() -> Path:
    if os.getenv("CI") and os.getenv("GITHUB_WORKSPACE"):
        return Path(os.getenv("GITHUB_WORKSPACE")) / "rss-wechat-pusher" / "rss_push.db"
    p = Path(os.path.expanduser("~/.rss-wechat-pusher"))
    p.mkdir(parents=True, exist_ok=True)
    return p / "rss_push.db"


def _beijing_now() -> datetime:
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("Asia/Shanghai"))


def _headers(url: str) -> dict:
    p = urlparse(url)
    ref = f"{p.scheme}://{p.netloc}/" if p.scheme and p.netloc else LIST_HOME
    return {
        "User-Agent": UA,
        "Accept": "application/xml,text/xml,text/html;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.7",
        "Referer": ref,
        "Cache-Control": "no-cache",
    }


def _session() -> requests.Session:
    s = requests.Session()
    proxy = (os.getenv("SKYLANCE_HTTP_PROXY") or "").strip()
    if proxy:
        s.proxies.update({"http": proxy, "https": proxy})
    return s


def _should_fetch(conn: sqlite3.Connection, now: datetime) -> tuple[bool, str]:
    if os.getenv("SKYLANCE_FEED_DISABLE") == "1":
        return False, "SKYLANCE_FEED_DISABLE=1"
    if os.getenv("SKYLANCE_FEED_FORCE") == "1":
        return True, "force"
    # 与蚁景一致：下午 15:30 档不重复全量；上午/中午档抓
    if now.hour >= 16:
        return False, "17:30 档不抓取 Skylance"
    if now.hour < 9 or (now.hour == 9 and now.minute < 25):
        return False, "早于北京 9:30 窗口"

    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    # 同一北京日最多抓 2 次（早档+15:30），用 slot 区分
    slot = "am" if now.hour < 14 else "pm"
    key = f"skylance_feed_{now.strftime('%Y-%m-%d')}_{slot}"
    row = conn.execute("SELECT v FROM meta WHERE k = ?", (key,)).fetchone()
    if row:
        return False, f"本档已抓取过 ({key})"
    return True, "ok"


def _mark_fetched(conn: sqlite3.Connection, now: datetime) -> None:
    slot = "am" if now.hour < 14 else "pm"
    key = f"skylance_feed_{now.strftime('%Y-%m-%d')}_{slot}"
    conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
    conn.execute(
        "INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)",
        (key, now.isoformat()),
    )
    conn.commit()


def _lookback_dates(now: datetime) -> set[str]:
    days = int(os.getenv("SKYLANCE_LOOKBACK_DAYS", "2") or "2")
    days = max(1, min(days, 14))
    out = set()
    for i in range(days):
        out.add((now.date() - timedelta(days=i)).strftime("%Y-%m-%d"))
    return out


def _parse_sitemap_urls(xml_text: str) -> list[tuple[str, str]]:
    """返回 [(url, yyyy-mm-dd), ...] 中文+日文 briefings（同 slug 优先中文）。"""
    urls: list[tuple[str, str, str]] = []  # url, day, lang

    def _add(u: str) -> None:
        u = (u or "").rstrip("/")
        m = _BRIEFING_RE.match(u)
        if not m:
            return
        urls.append((u, m.group(3), m.group(1).lower()))

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        for m in re.finditer(
            r"https://skylancesecurity\.com/(?:zh|ja)/briefings/(?:global|region)-\d{4}-\d{2}-\d{2}-[^\s<]+",
            xml_text,
        ):
            _add(m.group(0))
        return _dedupe_briefing_urls(urls)

    ns = ""
    if root.tag.startswith("{"):
        ns = root.tag.split("}")[0] + "}"
    for loc in root.iter(f"{ns}loc"):
        _add((loc.text or "").strip())
    return _dedupe_briefing_urls(urls)


def _dedupe_briefing_urls(rows: list[tuple[str, str, str]]) -> list[tuple[str, str]]:
    """同日期+slug：优先保留 zh，否则 ja。"""
    best: dict[str, tuple[str, str, str]] = {}
    for url, day, lang in rows:
        slug = url.rstrip("/").rsplit("/", 1)[-1]
        # 去掉语言前缀差异，用日期+后缀对齐
        key_body = re.sub(r"^(?:global|region)-", "", slug, flags=re.I)
        key = f"{day}|{key_body.lower()}"
        prev = best.get(key)
        if not prev:
            best[key] = (url, day, lang)
            continue
        # zh 优先于 ja
        if prev[2] != "zh" and lang == "zh":
            best[key] = (url, day, lang)
    return [(u, d) for u, d, _ in best.values()]


def _slug_title(url: str) -> str:
    slug = url.rstrip("/").rsplit("/", 1)[-1]
    # global-2026-12-09-tokyu-community-data-breach
    m = re.match(r"(?:global|region)-\d{4}-\d{2}-\d{2}-(.+)$", slug, re.I)
    body = m.group(1) if m else slug
    return body.replace("-", " ").strip() or slug


def _xml_local(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1]
    return tag


def _extract_detail(html_bytes: bytes, url: str) -> dict[str, Any]:
    soup = BeautifulSoup(html_bytes, "html.parser")
    title = ""
    h1 = soup.find("h1")
    if h1:
        title = h1.get_text(" ", strip=True)
    if not title:
        og = soup.find("meta", property="og:title")
        if og and og.get("content"):
            title = og["content"].split("|")[0].strip()
    if not title and soup.title:
        title = soup.title.get_text(" ", strip=True).split("|")[0].strip()
    if not title:
        title = _slug_title(url)

    summary = ""
    # 事件摘要 / 日文概要 段落后的首段
    for h2 in soup.find_all(["h2", "h3"]):
        ht = h2.get_text(" ", strip=True)
        if (
            "事件摘要" in ht
            or ht in ("摘要", "概要", "サマリー", "Summary", "Event Summary")
            or "事件概要" in ht
            or "概要" == ht
        ):
            bits = []
            for sib in h2.find_all_next(["p", "div"]):
                if sib.name in ("h1", "h2", "h3") and sib is not h2:
                    break
                t = sib.get_text(" ", strip=True)
                if not t or t.startswith("证据级别") or t.startswith("エビデンス"):
                    continue
                bits.append(t)
                if len("".join(bits)) > 280:
                    break
            summary = " ".join(bits)[:800]
            break
    if not summary:
        md = soup.find("meta", attrs={"name": "description"})
        if md and md.get("content"):
            summary = md["content"].strip()[:800]
    if not summary:
        # 正文前几段
        ps = []
        for p in soup.find_all("p"):
            t = p.get_text(" ", strip=True)
            if len(t) < 40:
                continue
            ps.append(t)
            if len(ps) >= 2:
                break
        summary = " ".join(ps)[:800]

    return {"title": title, "summary": summary, "url": url}


def _fetch_url(session: requests.Session, url: str, timeout: float = 20.0) -> bytes:
    r = session.get(url, headers=_headers(url), timeout=timeout)
    r.raise_for_status()
    return r.content or b""


def _pub_rfc(day: str) -> str:
    from zoneinfo import ZoneInfo

    try:
        y, m, d = map(int, day.split("-"))
        dt = datetime(y, m, d, 12, 0, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    except Exception:
        dt = datetime.now(timezone.utc)
    return format_datetime(dt)


def _escape_cdata(s: str) -> str:
    return (s or "").replace("]]>", "]]]]><![CDATA[>")


def _build_rss(items: list[dict]) -> str:
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0">',
        "<channel>",
        "<title>Skylance 安全简报（中文）</title>",
        f"<link>{html.escape(LIST_HOME)}</link>",
        "<description>Skylance 公开简报拆条；来源 skylancesecurity.com</description>",
        "<language>zh-cn</language>",
    ]
    for it in items:
        t = html.escape(it["title"])
        link = html.escape(it["link"])
        guid = html.escape(it["guid"])
        pub = it["pub_rfc"]
        desc = _escape_cdata(it["description"])
        author = html.escape(SOURCE_LABEL)
        parts.extend(
            [
                "<item>",
                f"<title>{t}</title>",
                f"<link>{link}</link>",
                f'<guid isPermaLink="true">{guid}</guid>',
                f"<pubDate>{pub}</pubDate>",
                f"<author>{author}</author>",
                f"<description><![CDATA[{desc}]]></description>",
                "</item>",
            ]
        )
    parts.extend(["</channel>", "</rss>"])
    return "\n".join(parts) + "\n"


def main() -> int:
    now = _beijing_now()
    dbp = _db_path()
    dbp.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(dbp))

    try:
        ok, reason = _should_fetch(conn, now)
        if not ok:
            print(f"[skylance] 跳过: {reason}", flush=True)
            return 0

        session = _session()
        try:
            raw = _fetch_url(session, SITEMAP_URL, timeout=30.0)
        except Exception as e:
            print(f"[skylance] 拉取 sitemap 失败: {e}", flush=True)
            return 0

        text = raw.decode("utf-8", errors="ignore")
        # 若返回的是 jina/markdown 包装，仍可用正则
        all_urls = _parse_sitemap_urls(text)
        want_days = _lookback_dates(now)
        picked = [(u, d) for u, d in all_urls if d in want_days]
        # 新→旧
        picked.sort(key=lambda x: x[1], reverse=True)

        max_items = int(os.getenv("SKYLANCE_MAX_ITEMS", "60") or "60")
        if max_items > 0:
            picked = picked[:max_items]

        print(
            f"[skylance] sitemap 命中 {len(all_urls)} 条简报（zh优先/含ja），"
            f"窗口 {sorted(want_days)} → 选取 {len(picked)}",
            flush=True,
        )
        if not picked:
            print("[skylance] 窗口内无条目，跳过写文件", flush=True)
            return 0

        fetch_detail = (os.getenv("SKYLANCE_FETCH_DETAIL", "1") or "1").strip() not in (
            "0",
            "false",
            "no",
            "off",
        )

        details: dict[str, dict] = {}
        if fetch_detail:
            workers = min(8, max(2, len(picked)))

            def _one(u: str) -> tuple[str, Optional[dict]]:
                try:
                    body = _fetch_url(session, u, timeout=18.0)
                    return u, _extract_detail(body, u)
                except Exception as e:
                    print(f"[skylance] 详情失败 {u[-48:]}: {e}", flush=True)
                    return u, None

            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(_one, u) for u, _ in picked]
                for fut in as_completed(futs):
                    u, data = fut.result()
                    if data:
                        details[u] = data

        rss_items: list[dict] = []
        for url, day in picked:
            det = details.get(url) or {}
            title = (det.get("title") or _slug_title(url)).strip()
            summary = (det.get("summary") or "").strip()
            desc = (
                f"网站来源：{SOURCE_LABEL}\n"
                f"简报日期：{day}\n\n"
                f"{summary or title}"
            )
            rss_items.append(
                {
                    "title": title,
                    "link": url,
                    "guid": url,
                    "pub_rfc": _pub_rfc(day),
                    "description": desc,
                }
            )
            print(f"[skylance] {day} {title[:56]}", flush=True)

        OUT_DIR.mkdir(parents=True, exist_ok=True)
        OUT_FILE.write_text(_build_rss(rss_items), encoding="utf-8")
        print(f"[skylance] 已生成 {OUT_FILE.name}，共 {len(rss_items)} 条", flush=True)
        _mark_fetched(conn, now)
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
