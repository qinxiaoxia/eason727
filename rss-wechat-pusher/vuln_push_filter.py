"""
漏洞信息推送收紧：仍分类/入库，企微推送前再过滤。

放行条件（宁缺毋滥）：
  1) 规则命中「常用开发栈 / 办公套件 / 中间件 / 系统」产品名 → 推
  2) 规则未命中 → LLM 终裁：必须是单位很可能用到的常用组件；
     高危/在野 alone 不够，小众库/插件/边缘工具不推

环境变量：
  VULN_PUSH_FILTER=0          — 关闭过滤（全部漏洞照推）
  VULN_PUSH_LLM=0             — 关闭模型终裁（仅规则）
  VULN_COMPONENT_WHITELIST    — 逗号分隔，追加到常用组件词
  VULN_SEVERITY_EXTRA         — 逗号分隔，追加高危词（仅作 LLM 参考信号，不再单独规则放行）
"""
from __future__ import annotations

import os
import re
from typing import List, Optional, Sequence, Tuple

from common_stack import hits_common_stack

# 高危信号：不再单独规则放行，供日志/LLM 参考
_DEFAULT_SEVERITY: Tuple[str, ...] = (
    r"\bcvss\s*[:=]?\s*(9(\.\d)?|10(\.0)?)\b",
    r"\bcvss\s*[:=]?\s*([789](\.\d)?)\b",
    r"\bcritical\b",
    r"严重",
    r"高危",
    r"超危",
    r"\brce\b",
    r"remote\s+code\s+execution",
    r"远程代码执行",
    r"未授权",
    r"unauthorized",
    r"authentication\s+bypass",
    r"认证绕过",
    r"in[\s-]?the[\s-]?wild",
    r"actively\s+exploited",
    r"在野利用",
    r"0[\s-]?day",
    r"零日",
    r"供应链",
    r"supply[\s-]?chain",
)


def _env_flag_off(name: str) -> bool:
    return (os.getenv(name) or "1").strip().lower() in ("0", "false", "no", "off")


def _split_extra(name: str) -> List[str]:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


def severity_patterns() -> List[re.Pattern]:
    raw: List[str] = list(_DEFAULT_SEVERITY)
    raw.extend(_split_extra("VULN_SEVERITY_EXTRA"))
    try:
        import config as cfg

        cfg_extra = getattr(cfg, "VULN_SEVERITY_EXTRA", None)
        if isinstance(cfg_extra, (list, tuple)):
            raw.extend(str(x) for x in cfg_extra if str(x).strip())
    except ImportError:
        pass
    out = []
    for p in raw:
        try:
            out.append(re.compile(p, re.I))
        except re.error:
            out.append(re.compile(re.escape(p), re.I))
    return out


def has_severity_signal(title: str, summary: str = "") -> bool:
    blob = f"{title or ''}\n{summary or ''}"
    return any(p.search(blob) for p in severity_patterns())


def vuln_push_filter_enabled() -> bool:
    return not _env_flag_off("VULN_PUSH_FILTER")


def vuln_push_llm_enabled() -> bool:
    return (os.getenv("VULN_PUSH_LLM", "1") or "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def should_push_vulnerability_rule(title: str, summary: str = "") -> Tuple[bool, str]:
    """仅规则：必须命中常用栈/办公/中间件产品；高危词 alone 不够。"""
    if not vuln_push_filter_enabled():
        return True, "过滤关闭"
    ok, hit = hits_common_stack(title or "", summary or "")
    if ok:
        sev = "（含高危信号）" if has_severity_signal(title, summary) else ""
        return True, f"命中常用组件: {hit}{sev}"
    return False, "未命中常用开发栈/办公套件/中间件"


def should_push_vulnerability(title: str, summary: str = "") -> Tuple[bool, str]:
    ok, reason = should_push_vulnerability_rule(title, summary)
    if ok or not vuln_push_llm_enabled():
        return ok, reason
    boosted = vuln_llm_push_batch(
        [{"link": title, "title": title, "summary": summary}]
    )
    if title in boosted:
        return True, boosted[title]
    return False, reason


def vuln_llm_push_batch(items: Sequence[dict]) -> dict:
    """规则未放行 → LLM 终裁；小众组件即使高危也不推。"""
    if not vuln_push_llm_enabled() or not items:
        return {}
    from llm_gate import batch_gate, row_truthy

    payload = []
    for it in items:
        lk = (it.get("link") or "").strip() or str(id(it))
        payload.append(
            {
                "id": lk,
                "title": it.get("title") or "",
                "summary": (it.get("summary") or "")[:220],
            }
        )
    system = (
        "你是金融单位网安值班编辑，判断漏洞稿是否推企业微信。宁缺毋滥。"
        "只输出 JSON 数组，不要 markdown。\n"
        '每项: {"id":"...","push":true/false,"reason":"一句中文"}\n'
        "【push=true】必须是单位很可能用到的「超级常用」组件，例如：\n"
        "  Microsoft 365/Exchange/Outlook/Windows、AD/Entra、"
        "Spring/Tomcat/Nginx/IIS、MySQL/PostgreSQL/Redis、"
        "Docker/K8s、Fortinet/VPN/VMware/Cisco 等办公套件或主流中间件/系统；\n"
        "  且最好有高危/在野/RCE/认证绕过等实害信号。\n"
        "【push=false】边角小众：冷门 Python/JS 库、研究工具（如 Zotero）、"
        "小众邮件客户端、显示器固件/HDCP、游戏/消费 App、CAS 等非主流 IAM、"
        "仅标题写「严重」但组件用不到的。\n"
        "高危词 alone 不够。拿不准 → push=false。"
    )
    rows = batch_gate(
        system=system,
        items=payload,
        user_prefix="请判定下列漏洞是否推企微：",
    )
    out = {}
    for it in payload:
        rid = it["id"]
        row = rows.get(rid)
        if row_truthy(row, "push"):
            reason = str((row or {}).get("reason") or "").strip()[:80]
            out[rid] = f"LLM放行:{reason or '常用栈值得关注'}"
    if out:
        print(f"[漏洞过滤] LLM 放行 {len(out)}/{len(payload)} 条", flush=True)
    return out


def filter_timed_items_for_vuln_push(
    items: Sequence[dict],
) -> Tuple[List[dict], List[dict]]:
    """keep 推送；skip 为漏洞但不值得推。非漏洞一律 keep。"""
    keep: List[dict] = []
    skip: List[dict] = []
    for it in items:
        if (it.get("category") or "") != "漏洞信息":
            keep.append(it)
            continue
        ok, reason = should_push_vulnerability_rule(
            it.get("title") or "", it.get("summary") or ""
        )
        if ok:
            keep.append(it)
        else:
            skip.append({**it, "_vuln_skip_reason": reason})

    if skip and vuln_push_llm_enabled():
        try:
            boosted = vuln_llm_push_batch(skip)
        except Exception as e:
            print(f"[漏洞过滤] LLM 终裁失败: {e}", flush=True)
            boosted = {}
        if boosted:
            still: List[dict] = []
            for it in skip:
                lk = (it.get("link") or "").strip() or str(id(it))
                if lk in boosted:
                    keep.append({**it, "_vuln_skip_reason": "", "_vuln_llm": boosted[lk]})
                    print(
                        f"[漏洞过滤] LLM放行: {(it.get('title') or '')[:48]}",
                        flush=True,
                    )
                else:
                    still.append(it)
            skip = still
    return keep, skip
