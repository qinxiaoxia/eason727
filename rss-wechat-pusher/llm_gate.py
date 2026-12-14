"""
推送门闩共用：规则粗筛后的 LLM 批量终裁（JSON 数组）。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Sequence


def parse_json_array(raw: str) -> List[dict]:
    if not (raw or "").strip():
        return []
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
        return []
    if not isinstance(data, list):
        return []
    return [x for x in data if isinstance(x, dict)]


def batch_gate(
    *,
    system: str,
    items: Sequence[dict],
    user_prefix: str,
    max_items: int = 20,
    max_tokens: int = 900,
) -> Dict[str, dict]:
    """
    items: [{id, title, summary, extra?}, ...]
    返回 {id: row_dict}（解析出的原始行）。
    """
    if not items:
        return {}
    from llm_utils import call_llm_with_fallback, get_llm_providers

    if not get_llm_providers():
        return {}

    chunk = list(items)[: max(1, int(max_items))]
    lines = []
    ids: List[str] = []
    for i, it in enumerate(chunk, 1):
        rid = str(it.get("id") or f"i{i}")
        ids.append(rid)
        extra = (it.get("extra") or "").strip()
        extra_l = f"\n   补充: {extra[:160]}" if extra else ""
        lines.append(
            f"{i}. id={rid}\n"
            f"   标题: {(it.get('title') or '')[:140]}\n"
            f"   摘要: {(it.get('summary') or '')[:220]}"
            f"{extra_l}"
        )
    user = f"{user_prefix.rstrip()}\n" + "\n".join(lines)
    raw = call_llm_with_fallback(
        [{"role": "user", "content": user}],
        max_tokens=max_tokens,
        system=system,
    )
    rows = parse_json_array(raw or "")
    id_set = set(ids)
    out: Dict[str, dict] = {}
    for row in rows:
        rid = str(row.get("id") or "").strip()
        if rid in id_set:
            out[rid] = row
    return out


def row_truthy(row: Optional[dict], key: str = "push") -> bool:
    if not row:
        return False
    v = row.get(key)
    if v is True:
        return True
    if v is False or v is None:
        return False
    return str(v).strip().lower() in ("true", "1", "yes", "y", "是")
