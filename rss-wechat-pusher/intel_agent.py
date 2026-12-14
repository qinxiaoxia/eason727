#!/usr/bin/env python3
"""
情报只读 Agent（阶段 1）

给定目标后，模型可循环调用工具：查库 / 缺口报告 / 漏斗体检 / 读报告 / 写结论。
红线：不推企微、不改 FEEDS、不删库、不写 feedback（避免误标）。

用法:
  python3 intel_agent.py
  python3 intel_agent.py "近7天重点赛道相对 Skylance 漏了什么"
  python3 intel_agent.py --offline "对照近7天简报做缺口复盘"
  INTEL_AGENT_MAX_STEPS=8 python3 intel_agent.py "..."

依赖：已有 LLM_API_KEY（与推送相同）；库路径同 ops（RSS_PUSH_DB / ~/.rss-wechat-pusher）。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ops_common import REPORTS_DIR, connect_db, db_path, list_feedback

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_GOAL = "对照 Skylance 近 7 天，梳理重点赛道（金融/交易/马会/博彩福彩；全球银行/博彩优先）库无与库有未推，给出补源/漏斗建议（只分析不改生产）。"

_SYSTEM = """你是网络安全情报只读运维 Agent。根据用户目标，调用工具收集证据，最后给出中文结论。

【红线 — 绝对禁止】
- 不推送企业微信、不改 Webhook
- 不修改 FEEDS / 配置 / 数据库删除
- 不写入 feedback（只读 list_feedback）
- 不要编造库里没有的链接或条数；数字以工具返回为准

【工作方式】
1. 先 run_gap_report（或离线时 offline=true）
2. 用 read_file 读缺口报告（路径以工具返回为准；不要猜旧路径）
3. 有证据后尽快 finish；funnel/search/feedback 最多各用一次
4. finish 的 markdown 须含：总览数字、重点赛道库无要点、库有未推、三条可执行建议
5. 数据不够也要 finish，并写明缺什么（例如本地库为空）
"""

TOOLS_SPEC: List[Dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "run_gap_report",
            "description": "生成 Skylance↔本地库缺口报告，返回摘要与报告文件路径",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "回溯天数，默认7，最大14"},
                    "offline": {
                        "type": "boolean",
                        "description": "true=只用本地 skylance.xml，不访问外网",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_funnel_report",
            "description": "生成近 N 天漏斗体检（入库/推送/噪声/反馈）",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer", "description": "默认7"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_articles",
            "description": "在本地 articles 表按关键词搜索标题/摘要",
            "parameters": {
                "type": "object",
                "properties": {
                    "keywords": {
                        "type": "string",
                        "description": "空格或逗号分隔的关键词，OR 匹配",
                    },
                    "days": {"type": "integer", "description": "默认14"},
                    "limit": {"type": "integer", "description": "默认20"},
                },
                "required": ["keywords"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_feedback",
            "description": "列出近期业务反馈（只读）",
            "parameters": {
                "type": "object",
                "properties": {
                    "days": {"type": "integer"},
                    "limit": {"type": "integer"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取 reports/ 下或仓库内允许的 Markdown/文本（用于读缺口报告）",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "绝对路径或相对 rss-wechat-pusher 的路径"},
                    "max_chars": {"type": "integer", "description": "默认12000"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish",
            "description": "输出最终中文 Markdown 结论并结束",
            "parameters": {
                "type": "object",
                "properties": {
                    "markdown": {"type": "string", "description": "完整结论 Markdown"},
                },
                "required": ["markdown"],
            },
        },
    },
]


def _beijing_stamp() -> str:
    try:
        from zoneinfo import ZoneInfo

        return datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d-%H%M")
    except Exception:
        return datetime.now().strftime("%Y%m%d-%H%M")


def _safe_resolve(path: str) -> Path:
    raw = (path or "").strip()
    p = Path(raw)
    if not p.is_absolute():
        p = (SCRIPT_DIR / raw).resolve()
    else:
        p = p.resolve()
    allowed = [SCRIPT_DIR.resolve(), REPORTS_DIR.resolve(), db_path().parent.resolve()]
    ok = any(str(p).startswith(str(a)) for a in allowed)
    if not ok:
        raise PermissionError(f"路径不在允许目录: {p}")
    return p


def tool_run_gap_report(days: int = 7, offline: bool = False) -> str:
    from ops_gap_report import build_report

    days = max(1, min(int(days or 7), 14))
    md = build_report(days=days, offline=bool(offline))
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORTS_DIR / f"gap-agent-{_beijing_stamp()}.md"
    out.write_text(md, encoding="utf-8")
    # 摘要：总览表几行
    summary_lines = []
    for line in md.splitlines():
        if line.startswith("|") or line.startswith("#") or line.startswith("- 重点"):
            summary_lines.append(line)
        if len(summary_lines) >= 25:
            break
    return json.dumps(
        {
            "ok": True,
            "path": str(out),
            "chars": len(md),
            "preview": "\n".join(summary_lines)[:2500],
            "hint": "请再用 read_file 读取 path 获取全文后再 finish",
        },
        ensure_ascii=False,
    )


def tool_run_funnel_report(days: int = 7) -> str:
    from ops_funnel_report import build_report

    days = max(1, min(int(days or 7), 90))
    md = build_report(days=days)
    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORTS_DIR / f"funnel-agent-{_beijing_stamp()}.md"
    out.write_text(md, encoding="utf-8")
    return json.dumps(
        {"ok": True, "path": str(out), "preview": md[:3000]},
        ensure_ascii=False,
    )


def tool_search_articles(keywords: str, days: int = 14, limit: int = 20) -> str:
    days = max(1, min(int(days or 14), 60))
    limit = max(1, min(int(limit or 20), 50))
    keys = [k.strip() for k in re.split(r"[\s,，]+", keywords or "") if k.strip()]
    if not keys:
        return json.dumps({"ok": False, "error": "keywords 为空"}, ensure_ascii=False)
    conn = connect_db()
    rows = conn.execute(
        f"""
        SELECT link, title, IFNULL(category,''), IFNULL(published_str,''),
               (SELECT push_type FROM pushed p WHERE p.link = a.link LIMIT 1) AS push_type
        FROM articles a
        WHERE (
            substr(IFNULL(a.published_str,''),1,10) >= date('now', ?)
            OR substr(IFNULL(a.first_seen_at,''),1,10) >= date('now', ?)
        )
        ORDER BY IFNULL(a.published_str, a.first_seen_at) DESC
        LIMIT 800
        """,
        (f"-{days} days", f"-{days} days"),
    ).fetchall()
    hits = []
    for r in rows:
        blob = f"{r['title'] or ''}"
        if any(k.lower() in blob.lower() or k in blob for k in keys):
            hits.append(
                {
                    "title": (r["title"] or "")[:80],
                    "category": r["category"],
                    "push_type": r["push_type"] or "",
                    "published_str": (r["published_str"] or "")[:19],
                    "link": r["link"],
                }
            )
        if len(hits) >= limit:
            break
    return json.dumps(
        {"ok": True, "db": str(db_path()), "hit": len(hits), "items": hits},
        ensure_ascii=False,
    )


def tool_list_feedback(days: int = 14, limit: int = 30) -> str:
    conn = connect_db()
    rows = list_feedback(conn, days=days or 14, limit=limit or 30)
    items = [
        {
            "label": r["label"],
            "title": (r["title_snap"] or "")[:60],
            "note": (r["note"] or "")[:80],
            "link": r["link"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]
    return json.dumps({"ok": True, "count": len(items), "items": items}, ensure_ascii=False)


def tool_read_file(path: str, max_chars: int = 12000) -> str:
    max_chars = max(1000, min(int(max_chars or 12000), 30000))
    p = _safe_resolve(path)
    if not p.is_file():
        return json.dumps({"ok": False, "error": f"文件不存在: {p}"}, ensure_ascii=False)
    text = p.read_text(encoding="utf-8", errors="ignore")
    truncated = len(text) > max_chars
    return json.dumps(
        {
            "ok": True,
            "path": str(p),
            "truncated": truncated,
            "content": text[:max_chars],
        },
        ensure_ascii=False,
    )


def dispatch_tool(name: str, args: Dict[str, Any]) -> Tuple[str, Optional[str]]:
    """返回 (tool_result_str, finish_markdown|None)。"""
    name = (name or "").strip()
    args = args or {}
    if name == "run_gap_report":
        return tool_run_gap_report(
            days=int(args.get("days") or 7),
            offline=bool(args.get("offline")),
        ), None
    if name == "run_funnel_report":
        return tool_run_funnel_report(days=int(args.get("days") or 7)), None
    if name == "search_articles":
        return (
            tool_search_articles(
                keywords=str(args.get("keywords") or ""),
                days=int(args.get("days") or 14),
                limit=int(args.get("limit") or 20),
            ),
            None,
        )
    if name == "list_feedback":
        return (
            tool_list_feedback(
                days=int(args.get("days") or 14),
                limit=int(args.get("limit") or 30),
            ),
            None,
        )
    if name == "read_file":
        return tool_read_file(
            path=str(args.get("path") or ""),
            max_chars=int(args.get("max_chars") or 12000),
        ), None
    if name == "finish":
        md = str(args.get("markdown") or "").strip()
        if not md:
            return json.dumps({"ok": False, "error": "markdown 为空"}, ensure_ascii=False), None
        return json.dumps({"ok": True}, ensure_ascii=False), md
    return json.dumps({"ok": False, "error": f"未知工具: {name}"}, ensure_ascii=False), None


def _provider() -> Tuple[str, str, str]:
    from llm_utils import get_llm_providers

    ps = get_llm_providers("default")
    if not ps:
        raise RuntimeError("未配置 LLM（LLM_API_KEY / config）")
    return ps[0]


def _chat(messages: List[Dict[str, Any]], tools: Optional[List[Dict]] = None) -> Dict[str, Any]:
    import requests

    api_key, base_url, model = _provider()
    url = f"{base_url.rstrip('/')}/chat/completions"
    body: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": 0.2,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    r = requests.post(url, headers=headers, json=body, timeout=120)
    if r.status_code >= 400:
        raise RuntimeError(f"LLM HTTP {r.status_code}: {r.text[:400]}")
    data = r.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError(f"LLM 无 choices: {str(data)[:300]}")
    return choices[0].get("message") or {}


def _parse_args(raw: Any) -> Dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw or "{}")
        except json.JSONDecodeError:
            return {}
    return {}


def run_agent(goal: str, *, offline_default: bool = False, max_steps: int = 8) -> str:
    goal = (goal or "").strip() or DEFAULT_GOAL
    max_steps = max(2, min(int(max_steps), 16))
    print(f"[agent] db={db_path()}", flush=True)
    print(f"[agent] goal={goal[:120]}", flush=True)
    if offline_default:
        print("[agent] 默认缺口报告 offline=true（可用工具参数覆盖）", flush=True)

    messages: List[Dict[str, Any]] = [
        {"role": "system", "content": _SYSTEM},
        {
            "role": "user",
            "content": (
                f"目标：{goal}\n"
                f"数据库：{db_path()}\n"
                f"若外网不稳，run_gap_report 请传 offline=true。"
                if offline_default
                else f"目标：{goal}\n数据库：{db_path()}"
            ),
        },
    ]

    final_md = ""
    for step in range(1, max_steps + 1):
        print(f"[agent] step {step}/{max_steps}", flush=True)
        # 最后一步只允许 finish / 纯文本结论
        tools_this = TOOLS_SPEC if step < max_steps else [
            t for t in TOOLS_SPEC if (t.get("function") or {}).get("name") == "finish"
        ]
        if step == max_steps:
            messages.append(
                {
                    "role": "user",
                    "content": "这是最后一步：请立即调用 finish 提交中文 Markdown 结论，不要再跑其它工具。",
                }
            )
        try:
            msg = _chat(messages, tools=tools_this)
        except Exception as e:
            print(f"[agent] LLM 调用失败: {e}", flush=True)
            break

        tool_calls = msg.get("tool_calls") or []
        content = (msg.get("content") or "").strip()
        if content and not tool_calls:
            print(f"[agent] model: {content[:200]}", flush=True)

        if not tool_calls:
            if content and len(content) > 80:
                final_md = content
                break
            print("[agent] 未返回 tool_calls，执行兜底缺口报告", flush=True)
            preview = tool_run_gap_report(days=7, offline=offline_default)
            messages.append({"role": "assistant", "content": content or "(no tool)"})
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "工具已执行 run_gap_report，结果如下 JSON。请直接输出最终中文 Markdown 结论，"
                        "不要再调用工具。\n" + preview
                    ),
                }
            )
            try:
                msg2 = _chat(messages, tools=None)
                final_md = (msg2.get("content") or "").strip()
            except Exception as e2:
                final_md = f"# 结论生成失败\n\n{e2}\n\n## 原始报告预览\n\n```\n{preview[:4000]}\n```"
            break

        messages.append(
            {
                "role": "assistant",
                "content": msg.get("content") or "",
                "tool_calls": tool_calls,
            }
        )

        done = False
        for tc in tool_calls:
            fn = (tc.get("function") or {}) if isinstance(tc, dict) else {}
            name = fn.get("name") or ""
            args = _parse_args(fn.get("arguments"))
            if name == "run_gap_report" and offline_default and "offline" not in args:
                args["offline"] = True
            # 末步若仍乱调其它工具，拒绝并提示
            if step >= max_steps and name != "finish":
                result = json.dumps(
                    {"ok": False, "error": "已到最后一步，只能 finish"},
                    ensure_ascii=False,
                )
            else:
                print(
                    f"[agent] tool → {name} {json.dumps(args, ensure_ascii=False)[:120]}",
                    flush=True,
                )
                result, finish_md = dispatch_tool(name, args)
                if finish_md:
                    final_md = finish_md
                    done = True
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.get("id") or name,
                    "content": result[:20000],
                }
            )
            if done:
                break
        if done:
            break

    if not final_md:
        # 强制收束：用已有对话再要一次纯文本结论
        print("[agent] 强制收束：请求纯文本结论", flush=True)
        messages.append(
            {
                "role": "user",
                "content": "请根据已收集的工具结果，直接输出最终中文 Markdown 结论（不要调用工具）。",
            }
        )
        try:
            msg3 = _chat(messages, tools=None)
            final_md = (msg3.get("content") or "").strip()
        except Exception as e:
            final_md = f"# 情报 Agent 未产出结论\n\n{e}\n"

    REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    out = REPORTS_DIR / f"agent-conclusion-{_beijing_stamp()}.md"
    header = (
        f"<!-- intel_agent goal -->\n"
        f"> 目标：{goal}\n>\n"
        f"> 生成：{_beijing_stamp()} · db=`{db_path()}`\n\n"
    )
    out.write_text(header + final_md.strip() + "\n", encoding="utf-8")
    print(f"[agent] 结论已写入 {out}", flush=True)
    return str(out)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="情报只读 Agent")
    p.add_argument("goal", nargs="*", help="目标描述")
    p.add_argument("--offline", action="store_true", help="缺口报告默认离线")
    p.add_argument("--max-steps", type=int, default=int(os.getenv("INTEL_AGENT_MAX_STEPS") or "8"))
    args = p.parse_args(argv)
    goal = " ".join(args.goal).strip() or DEFAULT_GOAL
    path = run_agent(goal, offline_default=args.offline, max_steps=args.max_steps)
    # 打印结论
    print("\n" + Path(path).read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
