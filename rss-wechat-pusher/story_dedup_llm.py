"""
跨源关系 LLM 终裁：same_event / followup / distinct。

规则只负责召回与硬闸；本模块对「一条新稿 × 多个对照稿」做批量裁决。
"""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List


_SYSTEM = (
    "你是网络安全情报编辑，只做事件关系判定。只输出 JSON 数组，不要 markdown。\n"
    "每项对应一条【新稿】，从若干【对照稿】里至多选一个关系：\n"
    '{"id":"新稿id","verdict":"same_event|followup|distinct",'
    '"matched_id":"对照稿id或空串","reason":"一句中文"}\n\n'
    "【same_event】多源同爆、转载、改写、多语言报道，事实点一致且无实质新进展。\n"
    "  例：三家公众号先后写「法国血液机构冷库遭攻击、温度被改到 110°C」→ same_event。\n"
    "  例：英文「Microsoft 365 Flaw … Spoof 100+ Brands … Bypass Email Authentication」"
    "与中文「Microsoft 365邮件认证缺陷被用于大规模钓鱼」→ same_event（同一 SoftSeal/邮件认证绕过）。\n"
    "  系统会保留发稿更早的对照稿；你只需判定是否同一事件，matched_id 填该对照稿 id。\n"
    "【followup】必须同时满足：\n"
    "  1) 与所选对照稿是同一原始事件（同一主体/同一入侵或泄露或同一产品漏洞实例）；\n"
    "  2) 相对对照稿有实质进展：影响扩大、官方定性/定责、恢复运营、厂商针对该事件的加固/补丁响应等。\n"
    "  禁止：标题实质相同/仅差【跟进】前缀或中英译名、无新事实 → 必须 same_event，绝不是 followup。\n"
    "  禁止：同一起诉/逮捕/解封通稿的多源转载、补细节复述 → same_event。\n"
    "  例：「AI 辅助供应链攻击通过 DEUTZ 软件波及数百家组织」与英文同题转载 → same_event。\n"
    "  例：昨日已报「司法部解封 ShinyHunters 起诉书」，今日另一媒体再写同一起诉 → same_event。\n"
    "【distinct】不同事件、不同主体，或只是主题相近——verdict=distinct 且 matched_id 置空。硬性：\n"
    "  - Mitel MiCollab 加固脚本 ≠ Anthropic 测出的 macOS/Linux/Rust 缺陷；\n"
    "  - 汇丰泄露 ≠ 渣打泄露；微软 IIS ≠ 微软 Exchange；\n"
    "  - 仅共有「漏洞/vulnerabilities/补丁/零日」等通配词 → distinct。\n\n"
    "严格：宁可 distinct，也不要把同类新闻判成 followup；"
    "多源同爆/转载/译名用 same_event；不要因为标题含「跟进」二字就判 followup。"
)


def _parse_group_verdicts(raw: str, expected_ids: List[str]) -> Dict[str, Dict[str, str]]:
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
    allowed = {"same_event", "followup", "distinct"}
    out: Dict[str, Dict[str, str]] = {}
    for row in data:
        if not isinstance(row, dict):
            continue
        rid = str(row.get("id") or "").strip()
        v = str(row.get("verdict") or "").strip().lower()
        if not rid or v not in allowed:
            continue
        mid = str(row.get("matched_id") or "").strip()
        if v == "distinct":
            mid = ""
        reason = str(row.get("reason") or "").strip()[:160]
        out[rid] = {"verdict": v, "matched_id": mid, "reason": reason}
    return {i: out[i] for i in expected_ids if i in out}


def _parse_pair_verdicts(raw: str, expected_ids: List[str]) -> Dict[str, str]:
    """兼容旧版按 pair id 返回 verdict 字符串。"""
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


def resolve_relation_groups(groups: List[Dict[str, Any]]) -> Dict[str, Dict[str, str]]:
    """
    一条新稿对多个对照稿的批量终裁。

    groups: [{
      id, new_title, new_summary, new_published,
      candidates: [{id/link, title, summary, published, hint, score}, ...]
    }, ...]

    返回 {new_id: {verdict, matched_id, reason}}
    解析失败的新稿不出现在结果中（调用方按 distinct 处理）。
    """
    if not groups:
        return {}
    from llm_utils import call_llm_with_fallback, get_llm_providers

    if not get_llm_providers():
        return {}

    chunk = groups[:10]
    lines: List[str] = []
    ids: List[str] = []
    for i, g in enumerate(chunk, 1):
        gid = str(g.get("id") or f"g{i}")
        ids.append(gid)
        cands = list(g.get("candidates") or [])[:8]
        if not cands:
            continue
        new_pub = (g.get("new_published") or "").strip()[:19]
        pub_l = f"   新稿发稿: {new_pub}\n" if new_pub else ""
        cand_lines = []
        for j, c in enumerate(cands, 1):
            cid = str(c.get("id") or c.get("link") or f"c{j}")
            hint = (c.get("hint") or "").strip()
            score = c.get("score")
            meta = []
            if hint:
                meta.append(f"hint={hint}")
            if score is not None:
                try:
                    meta.append(f"score={float(score):.2f}")
                except (TypeError, ValueError):
                    pass
            meta_s = f"（{', '.join(meta)}）" if meta else ""
            op = (c.get("published") or "").strip()[:19]
            op_l = f"\n      发稿: {op}" if op else ""
            cand_lines.append(
                f"   对照{j} id={cid}{meta_s}\n"
                f"      标题: {(c.get('title') or '')[:140]}"
                f"{op_l}\n"
                f"      摘要: {(c.get('summary') or '')[:200]}"
            )
        lines.append(
            f"{i}. 新稿 id={gid}\n"
            f"   标题: {(g.get('new_title') or '')[:140]}\n"
            f"{pub_l}"
            f"   摘要: {(g.get('new_summary') or '')[:220]}\n"
            + "\n".join(cand_lines)
        )
    if not lines:
        return {}

    user = (
        "请判定每条新稿相对对照稿列表的关系。"
        "若同事件选 earliest 对照稿的 id 填入 matched_id；"
        "若跟进选真正的父事件 id；若均无关则 distinct。\n"
        + "\n".join(lines)
    )
    raw = call_llm_with_fallback(
        [{"role": "user", "content": user}],
        max_tokens=1200,
        system=_SYSTEM,
    )
    verdicts = _parse_group_verdicts(raw or "", ids)
    if verdicts:
        print(f"[去重] LLM 组裁决 {len(verdicts)}/{len(ids)} 条新稿", flush=True)
        for g in chunk:
            gid = str(g.get("id") or "")
            info = verdicts.get(gid) or {}
            v = info.get("verdict") or ""
            if not v:
                continue
            reason = info.get("reason") or ""
            mid = info.get("matched_id") or ""
            print(
                f"[去重]   {v}: {(g.get('new_title') or '')[:36]} "
                f"← matched={mid[:40] or '-'} {reason[:40]}",
                flush=True,
            )
    return verdicts


def resolve_relation_pairs(pairs: List[Dict[str, Any]]) -> Dict[str, str]:
    """
    兼容旧接口：[{id, new_title, new_summary, old_title, old_summary, old_link, hint?}, ...]
    返回 {id: verdict}。若多对共享同一新稿 id，会拆成组调用后展开。
    """
    if not pairs:
        return {}

    # 若调用方已用「新稿||对照」复合 id，仍按 pair 列表组调用更稳
    groups_map: Dict[str, Dict[str, Any]] = {}
    pair_index: List[tuple] = []  # (pair_id, group_id, old_link)
    for i, p in enumerate(pairs):
        pid = str(p.get("id") or f"p{i}")
        old_link = str(p.get("old_link") or "").strip() or f"old{i}"
        # 组 id：优先显式 group_id，否则用 new 标题+摘要哈希近似；单 pair 时组=pair
        gid = str(p.get("group_id") or "").strip()
        if not gid:
            # 同一 new_title+new_published 归并
            gid = (
                f"g:{(p.get('new_title') or '')[:80]}|"
                f"{(p.get('new_published') or '')[:19]}|"
                f"{(p.get('new_summary') or '')[:40]}"
            )
        pair_index.append((pid, gid, old_link))
        if gid not in groups_map:
            groups_map[gid] = {
                "id": gid,
                "new_title": p.get("new_title") or "",
                "new_summary": p.get("new_summary") or "",
                "new_published": p.get("new_published") or "",
                "candidates": [],
            }
        groups_map[gid]["candidates"].append(
            {
                "id": old_link,
                "link": old_link,
                "title": p.get("old_title") or "",
                "summary": p.get("old_summary") or "",
                "published": p.get("old_published") or "",
                "hint": p.get("hint") or "",
            }
        )

    # 单 pair 且 id 就是业务 id 时，让 group id = pair id，便于调用方
    if len(pairs) == len(groups_map):
        # 重建：每对独立一组，组 id = pair id
        groups = []
        for i, p in enumerate(pairs):
            pid = str(p.get("id") or f"p{i}")
            old_link = str(p.get("old_link") or "").strip() or f"old{i}"
            groups.append(
                {
                    "id": pid,
                    "new_title": p.get("new_title") or "",
                    "new_summary": p.get("new_summary") or "",
                    "new_published": p.get("new_published") or "",
                    "candidates": [
                        {
                            "id": old_link,
                            "link": old_link,
                            "title": p.get("old_title") or "",
                            "summary": p.get("old_summary") or "",
                            "published": p.get("old_published") or "",
                            "hint": p.get("hint") or "",
                        }
                    ],
                }
            )
        gv = resolve_relation_groups(groups)
        out: Dict[str, str] = {}
        for pid, info in gv.items():
            out[pid] = (info.get("verdict") or "distinct").strip().lower()
        return out

    gv = resolve_relation_groups(list(groups_map.values()))
    out = {}
    for pid, gid, old_link in pair_index:
        info = gv.get(gid) or {}
        v = (info.get("verdict") or "").strip().lower()
        mid = (info.get("matched_id") or "").strip()
        if not v:
            continue
        if v == "distinct":
            out[pid] = "distinct"
        elif mid and mid != old_link:
            # 该 pair 不是被选中的对照 → 对本 pair 视为 distinct
            out[pid] = "distinct"
        else:
            out[pid] = v
    return out


# 兼容旧名
def resolve_gray_pairs(pairs: List[Dict[str, Any]]) -> Dict[str, str]:
    return resolve_relation_pairs(pairs)
