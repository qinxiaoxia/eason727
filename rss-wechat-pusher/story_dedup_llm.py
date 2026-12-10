"""
跨源去重灰区：批量问 LLM 判定 same_event / followup / distinct。
仅处理规则层无法决断的标题对；失败则调用方按 distinct 保留。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List


_SYSTEM = (
    "你是网络安全资讯去重助手。对每对「新稿 vs 旧稿」判断关系，只输出 JSON 数组，不要 markdown。\n"
    "每项: {\"id\":\"...\",\"verdict\":\"same_event|followup|distinct\"}\n"
    "- same_event: 同一事件的转载/改写/不同语言报道，事实无新进展\n"
    "- followup: 同一事件的后续（恢复、整改、监管处罚、补丁、二次通报、官方更新）\n"
    "- distinct: 不同事件或不同主体\n"
    "宁可 distinct，不要把不同公司的类似泄露判成 same_event。"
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
    # 只保留本次请求的 id
    return {i: out[i] for i in expected_ids if i in out}


def resolve_gray_pairs(pairs: List[Dict[str, Any]]) -> Dict[str, str]:
    """
    pairs: [{id, new_title, new_summary, old_title, old_summary, old_link}, ...]
    返回 {id: verdict}
    """
    if not pairs:
        return {}
    from llm_utils import call_llm_with_fallback, get_llm_providers

    if not get_llm_providers():
        return {}

    # 单次最多 12 对，避免超长
    chunk = pairs[:12]
    lines = []
    ids = []
    for i, p in enumerate(chunk, 1):
        pid = str(p.get("id") or f"p{i}")
        ids.append(pid)
        lines.append(
            f"{i}. id={pid}\n"
            f"   新稿: {(p.get('new_title') or '')[:120]}\n"
            f"   新摘要: {(p.get('new_summary') or '')[:160]}\n"
            f"   旧稿: {(p.get('old_title') or '')[:120]}\n"
            f"   旧摘要: {(p.get('old_summary') or '')[:160]}"
        )
    user = "请判定下列标题对：\n" + "\n".join(lines)
    raw = call_llm_with_fallback(
        [{"role": "user", "content": user}],
        max_tokens=800,
        system=_SYSTEM,
    )
    verdicts = _parse_verdicts(raw or "", ids)
    if verdicts:
        print(f"[去重] LLM 灰区判定 {len(verdicts)}/{len(ids)} 对", flush=True)
    return verdicts
