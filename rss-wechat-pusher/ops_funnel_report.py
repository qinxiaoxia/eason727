#!/usr/bin/env python3
"""
周漏斗体检：入库 / 噪声 / 推送类型 / 反馈汇总。

用法:
  python3 ops_funnel_report.py
  python3 ops_funnel_report.py --days 7 --out reports/funnel.md
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from ops_common import (
    REPORTS_DIR,
    connect_db,
    db_path,
    feedback_stats,
    list_feedback,
)


def _beijing_today() -> datetime:
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("Asia/Shanghai"))


def _count(conn, sql: str, args: tuple = ()) -> int:
    row = conn.execute(sql, args).fetchone()
    if row is None:
        return 0
    return int(row[0])


def build_report(days: int) -> str:
    days = max(1, min(int(days), 90))
    conn = connect_db()
    d = f"-{days} days"
    lines: List[str] = []
    now = _beijing_today().strftime("%Y-%m-%d %H:%M")
    lines.append(f"# 漏斗体检（近 {days} 天）")
    lines.append("")
    lines.append(f"- 生成时间（北京）: {now}")
    lines.append(f"- 数据库: `{db_path()}`")
    lines.append("")

    art = _count(
        conn,
        """SELECT COUNT(*) FROM articles
           WHERE substr(IFNULL(first_seen_at,''),1,10) >= date('now', ?)
              OR substr(IFNULL(published_str,''),1,10) >= date('now', ?)""",
        (d, d),
    )
    excl = _count(
        conn,
        """SELECT COUNT(*) FROM excluded
           WHERE substr(IFNULL(excluded_at,''),1,10) >= date('now', ?)""",
        (d,),
    )
    lines.append("## 规模")
    lines.append("")
    lines.append(f"| 指标 | 数量 |")
    lines.append(f"|------|------|")
    lines.append(f"| 入库文章 | {art} |")
    lines.append(f"| 噪声剔除 | {excl} |")

    # pushed by type
    rows = conn.execute(
        """
        SELECT IFNULL(push_type,'(空)'), COUNT(*) FROM pushed
        WHERE substr(IFNULL(pushed_at,''),1,10) >= date('now', ?)
        GROUP BY push_type
        ORDER BY COUNT(*) DESC
        """,
        (d,),
    ).fetchall()
    for pt, n in rows:
        lines.append(f"| pushed:{pt} | {n} |")
    lines.append("")

    # category of wechat pushes
    lines.append("## 企微推送分类分布")
    lines.append("")
    cat_rows = conn.execute(
        """
        SELECT IFNULL(a.category,'(未分类)'), COUNT(*)
        FROM pushed p
        JOIN articles a ON a.link = p.link
        WHERE p.push_type IN ('realtime','scheduled')
          AND substr(IFNULL(p.pushed_at,''),1,10) >= date('now', ?)
        GROUP BY a.category
        ORDER BY COUNT(*) DESC
        """,
        (d,),
    ).fetchall()
    if not cat_rows:
        lines.append("（无 realtime/scheduled）")
    else:
        lines.append("| 分类 | 条数 |")
        lines.append("|------|------|")
        for c, n in cat_rows:
            lines.append(f"| {c} | {n} |")
    lines.append("")

    # top excluded reasons
    lines.append("## 噪声原因 Top")
    lines.append("")
    er = conn.execute(
        """
        SELECT IFNULL(reason,'(空)'), COUNT(*) FROM excluded
        WHERE substr(IFNULL(excluded_at,''),1,10) >= date('now', ?)
        GROUP BY reason ORDER BY COUNT(*) DESC LIMIT 12
        """,
        (d,),
    ).fetchall()
    if not er:
        lines.append("（无）")
    else:
        lines.append("| 原因 | 条数 |")
        lines.append("|------|------|")
        for reason, n in er:
            lines.append(f"| {(reason or '')[:40]} | {n} |")
    lines.append("")

    # feedback
    st = feedback_stats(conn, days=days)
    lines.append("## 业务反馈")
    lines.append("")
    lines.append("| 标签 | 条数 |")
    lines.append("|------|------|")
    for k, v in st.items():
        lines.append(f"| {k} | {v} |")
    lines.append("")
    recent = list_feedback(conn, days=days, limit=20)
    if recent:
        lines.append("### 最近反馈")
        lines.append("")
        for r in recent:
            lines.append(
                f"- `{r['label']}` {(r['title_snap'] or '')[:40]} — {(r['note'] or '')[:60]}"
            )
            lines.append(f"  - {r['link']}")
        lines.append("")

    lines.append("## 解读提示")
    lines.append("")
    lines.append("- 企微很少 + 入库不少 → 看 soft/digest_only/dedup_skip")
    lines.append("- miss_push 多 → 漏斗过紧或去重误杀")
    lines.append("- false_push 多 → 分类/watchlist 过宽")
    lines.append("- 入库少 → 回缺口报告看源覆盖")
    lines.append("")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="漏斗体检")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--out", default="")
    args = p.parse_args(argv)
    md = build_report(args.days)
    out = args.out.strip()
    if not out:
        REPORTS_DIR.mkdir(parents=True, exist_ok=True)
        out = str(REPORTS_DIR / f"funnel-{_beijing_today().strftime('%Y%m%d')}.md")
    else:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(md, encoding="utf-8")
    print(md)
    print(f"\n[funnel] 已写入 {out}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
