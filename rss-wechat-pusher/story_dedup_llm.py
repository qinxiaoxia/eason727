"""
跨源关系 LLM 判定：same_event / followup / distinct。

followup 必须是「同一原始事件」的实质进展，禁止把同类新闻当跟进。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List


_SYSTEM = (
    "你是网络安全情报编辑，只做事件关系判定。只输出 JSON 数组，不要 markdown。\n"
    "每项: {\"id\":\"...\",\"verdict\":\"same_event|followup|distinct\",\"reason\":\"一句中文\"}\n\n"
    "【same_event】多源同爆、转载、改写、多语言报道，或重复陈述已知事实、无新的实质进展。\n"
    "  典型：BBC/路透/安全媒体各自报道「某某银行遭勒索」，事实点一致 → same_event。\n"
    "  注意：系统会保留发稿更早的那条并推送，你只需判定是否同一事件。\n"
    "【followup】必须同时满足：\n"
    "  1) 与对照稿是同一原始事件（同一主体/同一入侵或泄露实例），不是「另一家公司类似出事」；\n"
    "  2) 相对对照稿有实质进展，至少一类：\n"
    "     - 事件进一步扩大（影响面/受害规模/停服范围明显升级，或确认此前未披露的关键事实）；\n"
    "     - 事件有根本性扭转（恢复运营、攻击终止、官方定性、定责处罚、彻底修复关闭漏洞）；\n"
    "     - 因该事件引发的行业/监管/多家厂商的针对性安全防御或应急响应。\n"
    "【distinct】不同事件、不同主体，或只是主题相近——一律 distinct。硬性示例：\n"
    "  - 同一厂商不同产品：微软 IIS ≠ 微软 Exchange；思科邮件网关 ≠ Linux NFS；\n"
    "  - 仅共有结局词/技术词：都提 root、都提零日、都提补丁、都提勒索 → 仍可能是不同事件；\n"
    "  - 同类漏洞战役报道（都是在野利用）但 CVE/产品不同 → distinct。\n\n"
    "严格：多源同事件 → same_event；同类但不同主体/不同产品 → distinct；"
    "宁可 same_event/distinct，也不要把「同类新闻」判成 followup。"
)


def _parse_verdicts(raw: str, expected_ids: List[str]) -> Dict[str, str]:
    if not raw:
        return {}
    text = raw.strip()
    fence = re.search(r"```(?:json)?\s*(\[.*?\])\s*```", text, re.DOTALL)
    if fence:
        text = fence.group(1)
    else:
        m = re.search(r"(\[.*\])", text, re.DOTALL)
        if m:
            text = m.group(1)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, list):
        return {}
    out: Dict[str, str] = {}
    allowed = {"same_event", "followup", "distinct"}
    for row in data:
        if not isinstance(row, dict):
            continue
        rid = str(row.get("id") or "").strip()
        v = str(row.get("verdict") or "").strip().lower()
        if rid and v in allowed:
            out[rid] = v
    return {i: out[i] for i in expected_ids if i in out}


def resolve_relation_pairs(pairs: List[Dict[str, Any]]) -> Dict[str, str]:
    """
    pairs: [{id, new_title, new_summary, old_title, old_summary, old_link, hint?}, ...]
    返回 {id: verdict}
    """
    if not pairs:
        return {}
    from llm_utils import call_llm_with_fallback, get_llm_providers

    if not get_llm_providers():
        return {}

    chunk = pairs[:12]
    lines = []
    ids: List[str] = []
    for i, p in enumerate(chunk, 1):
        pid = str(p.get("id") or f"p{i}")
        ids.append(pid)
        hint = (p.get("hint") or "").strip()
        hint_line = f"   规则初判提示: {hint}\n" if hint else ""
        new_pub = (p.get("new_published") or "").strip()[:19]
        old_pub = (p.get("old_published") or "").strip()[:19]
        new_pub_l = f"   【新稿发稿】{new_pub}\n" if new_pub else ""
        old_pub_l = f"   【对照稿发稿】{old_pub}\n" if old_pub else ""
        lines.append(
            f"{i}. id={pid}\n"
            f"{hint_line}"
            f"   【候选稿】{(p.get('new_title') or '')[:140]}\n"
            f"{new_pub_l}"
            f"   【候选摘要】{(p.get('new_summary') or '')[:220]}\n"
            f"   【对照稿（通常更早或已推送）】{(p.get('old_title') or '')[:140]}\n"
            f"{old_pub_l}"
            f"   【对照摘要】{(p.get('old_summary') or '')[:220]}"
        )
    user = (
        "请判定每对「候选稿」相对「对照稿」的关系。\n"
        "多源头报道同一起事件（事实点一致、无实质新进展）→ same_event；"
        "系统会保留发稿更早的那条。\n"
        "followup 仅当同一原始事件且有实质进展（扩大/根本扭转/因该事件的防御响应）。\n"
        + "\n".join(lines)
    )
    raw = call_llm_with_fallback(
        [{"role": "user", "content": user}],
        max_tokens=900,
        system=_SYSTEM,
    )
    verdicts = _parse_verdicts(raw or "", ids)
    if verdicts:
        print(f"[去重] LLM 关系判定 {len(verdicts)}/{len(ids)} 对", flush=True)
        for p in chunk:
            pid = str(p.get("id") or "")
            v = verdicts.get(pid)
            if v:
                print(
                    f"[去重]   {v}: {(p.get('new_title') or '')[:36]} "
                    f"← {(p.get('old_title') or '')[:28]}",
                    flush=True,
                )
    return verdicts


# 兼容旧名
def resolve_gray_pairs(pairs: List[Dict[str, Any]]) -> Dict[str, str]:
    return resolve_relation_pairs(pairs)
