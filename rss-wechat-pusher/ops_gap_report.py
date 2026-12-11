#!/usr/bin/env python3
"""
Skylance 近 N 天简报 ↔ 本地库缺口报告。

默认对照近 7 天；输出三桶：库无 / 库有未进企微 / 已推企微。
重点赛道（watchlist）单独标红统计。

用法:
  python3 ops_gap_report.py
  python3 ops_gap_report.py --days 7 --out reports/gap.md
  python3 ops_gap_report.py --offline   # 仅用 generated_feeds/skylance.xml
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ops_common import (
    REPORTS_DIR,
    classify_gap_bucket,
    connect_db,
    db_path,
    match_title_in_articles,
)

SCRIPT_DIR = Path(__file__).resolve().parent


def _beijing_today() -> datetime:
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("Asia/Shanghai"))


def _load_from_local_xml(days: int) -> List[Dict[str, str]]:
    path = SCRIPT_DIR / "generated_feeds" / "skylance.xml"
    if not path.is_file():
        return []
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError:
        return []
    want = set()
    today = _beijing_today().date()
    for i in range(max(1, days)):
        want.add((today - timedelta(days=i)).strftime("%Y-%m-%d"))
    items: List[Dict[str, str]] = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        desc = (item.findtext("description") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        day = ""
        m = re.search(r"(20\d{2}-\d{2}-\d{2})", link or "")
        if m:
            day = m.group(1)
        if day and day not in want:
            continue
        if not title:
            continue
        items.append(
            {
                "title": title,
                "link": link,
                "summary": desc[:400],
                "day": day or "",
                "pub": pub,
            }
        )
    return items


def _fetch_skylance_items(days: int, offline: bool) -> Tuple[List[Dict[str, str]], str]:
    if offline:
        items = _load_from_local_xml(days)
        return items, "offline:skylance.xml"

    # 复用生产抓取模块
    try:
        from generate_skylance_feed import (
            SITEMAP_URL,
            _extract_detail,
            _fetch_url,
            _parse_sitemap_urls,
            _session,
            _slug_title,
        )
    except Exception as e:
        items = _load_from_local_xml(days)
        return items, f"import_fail→xml ({e})"

    os.environ["SKYLANCE_LOOKBACK_DAYS"] = str(max(1, min(days, 14)))
    session = _session()
    try:
        raw = _fetch_url(session, SITEMAP_URL, timeout=35.0)
        text = raw.decode("utf-8", errors="ignore")
        all_urls = _parse_sitemap_urls(text)
    except Exception as e:
        items = _load_from_local_xml(days)
        return items, f"sitemap_fail→xml ({e})"

    today = _beijing_today().date()
    want = {(today - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days)}
    picked = [(u, d) for u, d in all_urls if d in want]
    picked.sort(key=lambda x: x[1], reverse=True)
    max_items = int(os.getenv("GAP_MAX_ITEMS", "80") or "80")
    if max_items > 0:
        picked = picked[:max_items]

    fetch_detail = (os.getenv("SKYLANCE_FETCH_DETAIL", "1") or "1") != "0"
    items: List[Dict[str, str]] = []

    def _one(url: str, day: str) -> Dict[str, str]:
        title = _slug_title(url)
        summary = ""
        if fetch_detail:
            try:
                detail = _extract_detail(_fetch_url(session, url, timeout=20.0), url)
                title = detail.get("title") or title
                summary = (detail.get("summary") or "")[:400]
            except Exception:
                pass
        return {"title": title, "link": url, "summary": summary, "day": day, "pub": day}

    workers = min(8, max(2, len(picked)))
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_one, u, d): (u, d) for u, d in picked}
        for fut in as_completed(futs):
            try:
                items.append(fut.result())
            except Exception:
                u, d = futs[fut]
                items.append(
                    {
                        "title": _slug_title(u),
                        "link": u,
                        "summary": "",
                        "day": d,
                        "pub": d,
                    }
                )
    items.sort(key=lambda x: x.get("day") or "", reverse=True)
    return items, f"sitemap:{len(picked)}"


def _watchlist_hit(title: str, summary: str) -> bool:
    try:
        from watchlist import is_watchlist_hit

        return is_watchlist_hit(title, summary)
    except Exception:
        return False


def build_report(days: int, offline: bool) -> str:
    conn = connect_db()
    gold, src = _fetch_skylance_items(days, offline=offline)
    lines: List[str] = []
    now = _beijing_today().strftime("%Y-%m-%d %H:%M")
    lines.append(f"# 情报缺口报告（Skylance 近 {days} 天）")
    lines.append("")
    lines.append(f"- 生成时间（北京）: {now}")
    lines.append(f"- 数据库: `{db_path()}`")
    lines.append(f"- 金标准来源: {src}，条目 {len(gold)}")
    lines.append(f"- 覆盖合同: `coverage_contract.yaml`")
    lines.append("")

    buckets: Dict[str, List[Dict[str, Any]]] = {
        "missing": [],
        "in_db_not_wechat": [],
        "dedup_skip": [],
        "wechat_pushed": [],
    }
    wl_missing: List[Dict[str, Any]] = []
    wl_not_push: List[Dict[str, Any]] = []

    for g in gold:
        hit = match_title_in_articles(
            conn, g["title"], lookback_days=max(days + 7, 14)
        )
        bucket = classify_gap_bucket(hit)
        row = {"gold": g, "hit": hit, "bucket": bucket}
        buckets[bucket].append(row)
        if _watchlist_hit(g["title"], g.get("summary") or ""):
            if bucket == "missing":
                wl_missing.append(row)
            elif bucket in ("in_db_not_wechat", "dedup_skip"):
                wl_not_push.append(row)

    lines.append("## 总览")
    lines.append("")
    lines.append(f"| 桶 | 条数 |")
    lines.append(f"|----|------|")
    lines.append(f"| 库无 (missing) | {len(buckets['missing'])} |")
    lines.append(f"| 库有未进企微 | {len(buckets['in_db_not_wechat'])} |")
    lines.append(f"| 被去重跳过 (dedup_skip) | {len(buckets['dedup_skip'])} |")
    lines.append(f"| 已推企微 | {len(buckets['wechat_pushed'])} |")
    lines.append("")
    lines.append("## 重点赛道（标红关注）")
    lines.append("")
    lines.append(f"- 重点赛道 · 库无: **{len(wl_missing)}**")
    lines.append(f"- 重点赛道 · 库有未推/去重: **{len(wl_not_push)}**")
    lines.append("")

    def _section(title: str, rows: List[Dict[str, Any]], limit: int = 80) -> None:
        lines.append(f"## {title}")
        lines.append("")
        if not rows:
            lines.append("（无）")
            lines.append("")
            return
        lines.append("| 日期 | Skylance 标题 | 库内? | 推送 | 备注 |")
        lines.append("|------|---------------|------|------|------|")
        for row in rows[:limit]:
            g = row["gold"]
            hit = row["hit"]
            day = g.get("day") or ""
            gt = (g.get("title") or "").replace("|", "/")[:60]
            if hit:
                db_ok = "是"
                pt = hit.get("push_type") or "未推"
                note = (hit.get("title") or "")[:28].replace("|", "/")
                keys = ",".join(hit.get("keys_hit") or [])[:24]
                if keys:
                    note = f"{note} / {keys}"
            else:
                db_ok = "**否**"
                pt = "-"
                note = "待补源"
            lines.append(f"| {day} | {gt} | {db_ok} | {pt} | {note} |")
        if len(rows) > limit:
            lines.append(f"| … | 另有 {len(rows) - limit} 条省略 | | | |")
        lines.append("")

    if wl_missing or wl_not_push:
        _section("重点赛道 · 库无", wl_missing)
        _section("重点赛道 · 库有未推/去重", wl_not_push)

    _section("全部 · 库无（补源候选）", buckets["missing"])
    _section("全部 · 库有未进企微（漏斗候选）", buckets["in_db_not_wechat"])
    _section("全部 · dedup_skip", buckets["dedup_skip"])
    _section("全部 · 已推企微", buckets["wechat_pushed"], limit=40)

    lines.append("## 下一步建议")
    lines.append("")
    lines.append("1. 库无 + 重点赛道 → 评估补源或接受缺口")
    lines.append("2. 库有未推 → 用 `ops_feedback.py add --label miss_push` 标记后改漏斗")
    lines.append("3. 误推体感 → `--label false_push`")
    lines.append("")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Skylance ↔ 库缺口报告")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--offline", action="store_true")
    p.add_argument("--out", default="", help="输出 Markdown 路径；默认 reports/gap-YYYYMMDD.md")
    args = p.parse_args(argv)

    md = build_report(days=max(1, min(args.days, 14)), offline=args.offline)
    out = args.out.strip()
    if not out:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        out = str(
            REPORTS_DIR
            / f"gap-{_beijing_today().strftime('%Y%m%d')}.md"
        )
    else:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(md, encoding="utf-8")
    print(md)
    print(f"\n[gap] 已写入 {out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
