#!/usr/bin/env python3
"""
业务反馈写入 rss_push.db.feedback

用法:
  python3 ops_feedback.py add --link URL --label miss_push --note "重点赛道被 soft"
  python3 ops_feedback.py add --link URL --label false_push --who hehe
  python3 ops_feedback.py list --days 14
  python3 ops_feedback.py stats --days 7
  python3 ops_feedback.py labels
"""
from __future__ import annotations

import argparse
import sys

from ops_common import (
    FEEDBACK_LABELS,
    add_feedback,
    connect_db,
    db_path,
    feedback_stats,
    list_feedback,
)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="情报推送业务反馈")
    sub = p.add_subparsers(dest="cmd", required=True)

    a = sub.add_parser("add", help="新增一条反馈")
    a.add_argument("--link", required=True)
    a.add_argument("--label", required=True, choices=FEEDBACK_LABELS)
    a.add_argument("--note", default="")
    a.add_argument("--who", default="ops")

    l = sub.add_parser("list", help="列出近期反馈")
    l.add_argument("--days", type=int, default=14)
    l.add_argument("--label", default="", choices=("",) + FEEDBACK_LABELS)
    l.add_argument("--limit", type=int, default=50)

    s = sub.add_parser("stats", help="按标签汇总")
    s.add_argument("--days", type=int, default=7)

    sub.add_parser("labels", help="打印合法标签")

    args = p.parse_args(argv)
    if args.cmd == "labels":
        for x in FEEDBACK_LABELS:
            print(x)
        return 0

    conn = connect_db()
    print(f"[feedback] db={db_path()}", flush=True)

    if args.cmd == "add":
        fid = add_feedback(conn, args.link, args.label, args.note, args.who)
        print(f"已写入 id={fid} label={args.label}", flush=True)
        return 0

    if args.cmd == "list":
        rows = list_feedback(conn, days=args.days, label=args.label or "", limit=args.limit)
        if not rows:
            print("(无记录)")
            return 0
        for r in rows:
            note = (r["note"] or "")[:40]
            title = (r["title_snap"] or "")[:36]
            print(
                f"#{r['id']} {r['created_at']} [{r['label']}] "
                f"{title} | {r['push_type_snap'] or '-'} | {note}"
            )
            print(f"    {r['link']}")
        return 0

    if args.cmd == "stats":
        st = feedback_stats(conn, days=args.days)
        print(f"近 {args.days} 天反馈:")
        for k, v in st.items():
            print(f"  {k}: {v}")
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
