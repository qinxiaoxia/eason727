#!/usr/bin/env python3
"""
本地运维页：业务反馈录入 + 近期列表。

  python3 ops_web.py          # http://127.0.0.1:8765/
  python3 ops_web.py --port 8765
"""
from __future__ import annotations

import argparse
import html
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from ops_common import (
    FEEDBACK_LABELS,
    add_feedback,
    connect_db,
    db_path,
    feedback_stats,
    list_feedback,
)


def _page(msg: str = "") -> bytes:
    conn = connect_db()
    st = feedback_stats(conn, days=14)
    rows = list_feedback(conn, days=30, limit=40)
    opts = "\n".join(
        f'<option value="{html.escape(x)}">{html.escape(x)}</option>'
        for x in FEEDBACK_LABELS
    )
    stats = " · ".join(f"{k}={v}" for k, v in st.items())
    items = []
    for r in rows:
        items.append(
            "<tr>"
            f"<td>{html.escape(str(r['id']))}</td>"
            f"<td>{html.escape(r['created_at'] or '')}</td>"
            f"<td><b>{html.escape(r['label'] or '')}</b></td>"
            f"<td>{html.escape((r['title_snap'] or '')[:50])}</td>"
            f"<td>{html.escape(r['push_type_snap'] or '-')}</td>"
            f"<td>{html.escape((r['note'] or '')[:80])}</td>"
            f"<td style='max-width:220px;word-break:break-all'>"
            f"<a href='{html.escape(r['link'] or '')}' target='_blank' rel='noopener'>"
            f"{html.escape((r['link'] or '')[:60])}</a></td>"
            "</tr>"
        )
    table = "\n".join(items) or "<tr><td colspan=7>（暂无反馈）</td></tr>"
    banner = f"<p class='ok'>{html.escape(msg)}</p>" if msg else ""
    body = f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8"/>
<meta name="viewport" content="width=device-width, initial-scale=1"/>
<title>情报运维 · 反馈</title>
<style>
body{{font-family:ui-sans-serif,system-ui,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#1a1a1a;background:#f6f7f9}}
h1{{font-size:1.35rem;margin:0 0 8px}}
.card{{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:16px 18px;margin:14px 0}}
label{{display:block;font-size:13px;color:#555;margin:10px 0 4px}}
input,select,textarea{{width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid #d1d5db;border-radius:6px;font-size:14px}}
textarea{{min-height:64px}}
button{{margin-top:12px;background:#111;color:#fff;border:0;border-radius:6px;padding:10px 16px;cursor:pointer}}
button:hover{{background:#333}}
table{{width:100%;border-collapse:collapse;font-size:13px}}
th,td{{border-bottom:1px solid #eee;padding:8px 6px;text-align:left;vertical-align:top}}
th{{color:#666;font-weight:600}}
.meta{{color:#666;font-size:13px}}
.ok{{background:#ecfdf5;color:#065f46;padding:8px 10px;border-radius:6px}}
.hint{{font-size:12px;color:#6b7280;margin-top:6px}}
</style>
</head>
<body>
<h1>情报运维 · 业务反馈</h1>
<p class="meta">DB: {html.escape(str(db_path()))}<br/>近 14 天: {html.escape(stats)}</p>
{banner}
<div class="card">
<form method="POST" action="/feedback">
<label>文章链接 link *</label>
<input name="link" required placeholder="https://..."/>
<label>标签 label *</label>
<select name="label" required>{opts}</select>
<label>说明 note</label>
<textarea name="note" placeholder="例如：重点赛道被 soft 掉了 / 不该推的校园赛"></textarea>
<label>记录人 who</label>
<input name="who" value="ops"/>
<button type="submit">提交反馈</button>
<p class="hint">good / false_push / miss_push / wrong_cat — 提交后写入 feedback 表，漏斗体检会汇总。</p>
</form>
</div>
<div class="card">
<h2 style="font-size:1.05rem;margin:0 0 10px">最近反馈</h2>
<table>
<thead><tr><th>#</th><th>时间</th><th>标签</th><th>标题快照</th><th>推送</th><th>备注</th><th>链接</th></tr></thead>
<tbody>{table}</tbody>
</table>
</div>
</body></html>"""
    return body.encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args) -> None:
        print(f"[ops-web] {self.address_string()} {fmt % args}", flush=True)

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path in ("/", "/feedback"):
            data = _page()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/api/stats":
            conn = connect_db()
            payload = json.dumps(feedback_stats(conn, days=14), ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        self.send_error(404)

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        if path != "/feedback":
            self.send_error(404)
            return
        n = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(n).decode("utf-8", errors="ignore")
        form = parse_qs(raw)
        link = (form.get("link") or [""])[0].strip()
        label = (form.get("label") or [""])[0].strip()
        note = (form.get("note") or [""])[0].strip()
        who = (form.get("who") or ["ops"])[0].strip()
        msg = ""
        try:
            conn = connect_db()
            fid = add_feedback(conn, link, label, note, who)
            msg = f"已保存 feedback #{fid} [{label}]"
        except Exception as e:
            msg = f"失败: {e}"
        data = _page(msg)
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args()
    # 预创建表
    connect_db()
    httpd = ThreadingHTTPServer((args.host, args.port), Handler)
    print(f"[ops-web] http://{args.host}:{args.port}/  db={db_path()}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n[ops-web] stop", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
