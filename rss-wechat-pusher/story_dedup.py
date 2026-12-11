"""
跨源同一事件去重：不同网站转载/改写同一新闻时，只保留一条推送。

层级：
  1) 标题归一化 + 相似度（SequenceMatcher / ngram / 公共子串）
  2) 事件指纹（实体线索 + CVE + 事件类型词）重叠 → 同事件
  3) 跟进稿识别：实质进展不丢弃，标记 is_followup / _followup_of
  4) 灰区对可由 story_dedup_llm 二次判定
"""
from __future__ import annotations

import os
import re
from difflib import SequenceMatcher
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


# 标题噪音：来源括注、译标、常见前缀
_STRIP_PREFIX = re.compile(
    r"^(?:【[^】]{0,40}】|\[[^\]]{0,40}\]|（[^）]{0,20}）|\([^)]{0,20}\))\s*"
)
_STRIP_MARKERS = re.compile(
    r"（译）|【译】|\(译\)|独家|快讯|详讯|最新|突发|重磅|原创|"
    r"报道称|消息称|据报道|外媒称|外电称"
)
_STRIP_PUNCT = re.compile(
    r"[\s\u3000\-—_·•|｜,，.。!！?？:：;；、\"\'“”‘’（）()\[\]【】<>《》]+"
)
_STRIP_SOURCES = re.compile(
    r"(?i)("
    r"freebuf|安全客|嘶吼|secrss|爱加密|安恒|奇安信|腾讯安全|阿里云|"
    r"cybersecurity\s*news|helpnetsecurity|hacker\s*news|thehackernews|"
    r"bleepingcomputer|securityweek|darkreading|zdnet|theregister|"
    r"securityaffairs|anquanke|4hou|solidot|skylance|yijinglab|蚁景"
    r")"
)

# 字面相似：略降，靠指纹补漏
_SIM_RATIO = float(os.getenv("STORY_DEDUP_SIM_RATIO", "0.68") or "0.68")
_GRAY_LOW = 0.48
_GRAY_HIGH = 0.82
_MIN_CORE_LEN = 8
_LONG_SUBSTR = 12

_CVE_RE = re.compile(r"(?i)\bCVE-\d{4}-\d{4,7}\b")
_EVENT_TYPE = re.compile(
    r"(?i)("
    r"泄露|外泄|脱库|入侵|攻击|勒索|瘫痪|停产|停运|中断|攻陷|未授权|非法访问|"
    r"breach|ransomware|hack(?:ed|ing)?|compromised|leak|outage|deface|"
    r"漏洞|0-?day|rce|远程代码|提权"
    r")"
)
# 跟进 / 实质进展（命中则倾向保留，不当纯转载去重）
_FOLLOWUP_HINT = re.compile(
    r"(?i)("
    r"后续|跟进|进展|更新|最新情况|第二[次轮报]|再次通报|官方回应|回应称|"
    r"已恢复|恢复运营|恢复服务|全面恢复|部分恢复|"
    r"改进措施|整改|加固|补丁已发布|已发布补丁|修复完成|修复进展|"
    r"定责|处罚|罚款|监管(?:处罚|约谈)|立案|调查结论|"
    r"update(?:d)?|follow[\s-]?up|remediat(?:ion|ed)|restored|back\s+online|"
    r"patch(?:ed)?\s+released|mitigation"
    r")"
)
# 英文专名；中文用字窗 + 常见机构碎片（避免整句粘成超长 token）
_TOKEN_EN = re.compile(r"[A-Za-z][A-Za-z0-9\-.]{2,}")
_ENTITY_HINTS = re.compile(
    r"(?:"
    r"国务院|财政部|国防部|移民局|司法部|央行|人民银行|金管局|私隐署|"
    r"宏利|汇丰|渣打|恒生|中银|工行|建行|农行|交行|邮储|平安|人寿|再保险|"
    r"马会|赛马会|福彩|体彩|银联|支付宝|微信|"
    r"新能源|会计师公会|邮政|"
    r"HashiCorp|Fortra|DoorDash|Mixpanel|Transnet|PAYCO|Megaport|"
    r"Manulife|HSBC|Munich\s*Re|Hyundai|LG|Woolworths|Nestl[eé]|Principal"
    r")",
    re.I,
)
_STOP_TOKENS = frozenset(
    {
        "网络安全",
        "信息安全",
        "安全事件",
        "数据泄露",
        "官方",
        "公司",
        "系统",
        "平台",
        "用户",
        "客户",
        "确认",
        "发生",
        "导致",
        "关于",
        "访问",
        "应用",
        "the",
        "and",
        "for",
        "with",
        "from",
        "data",
        "breach",
        "cyber",
        "security",
        "attack",
        "update",
        "news",
        "system",
        "global",
    }
)
# 行业通配词：不能单独当作「同一机构」证据（否则开伯尔≈国民银行）
_GENERIC_ENTITY_TOKENS = frozenset(
    {
        "银行",
        "保险",
        "券商",
        "证券",
        "支付",
        "金融",
        "医院",
        "大学",
        "政府",
        "市政",
        "bank",
        "banks",
        "insurer",
        "insurance",
        "payment",
        "fintech",
        "securities",
        "broker",
        "university",
        "hospital",
        "government",
    }
)


def _cn_char_ngrams(text: str, n: int = 2) -> set:
    chars = re.findall(r"[\u4e00-\u9fff]", text or "")
    if len(chars) < n:
        return set()
    return {"".join(chars[i : i + n]) for i in range(len(chars) - n + 1)}


def normalize_title(title: str) -> str:
    t = (title or "").strip()
    if not t:
        return ""
    for _ in range(3):
        nt = _STRIP_PREFIX.sub("", t)
        if nt == t:
            break
        t = nt
    t = _STRIP_MARKERS.sub("", t)
    t = _STRIP_SOURCES.sub("", t)
    t = _STRIP_PUNCT.sub("", t)
    return t.lower()


def is_followup_title(title: str, summary: str = "") -> bool:
    blob = f"{title or ''}\n{summary or ''}"[:1200]
    return bool(_FOLLOWUP_HINT.search(blob))


def extract_cves(text: str) -> frozenset:
    return frozenset(m.group(0).upper() for m in _CVE_RE.finditer(text or ""))


def story_fingerprint(title: str, summary: str = "") -> Dict[str, object]:
    """
    轻量事件指纹：cves / tokens / cn_grams / event_types / norm。
    """
    blob = f"{title or ''}\n{(summary or '')[:400]}"
    norm = normalize_title(title or "")
    cves = extract_cves(blob)
    types = frozenset(m.group(0).lower() for m in _EVENT_TYPE.finditer(blob))
    tokens: set = set()
    for m in _ENTITY_HINTS.finditer(title or ""):
        tokens.add(m.group(0).lower().replace(" ", ""))
    for m in _TOKEN_EN.finditer(title or ""):
        tok = m.group(0).lower()
        # 英文专名至少 4 字符，避免 AI/IT/App 误伤
        if tok in _STOP_TOKENS or len(tok) < 4 or tok.startswith("cve-"):
            continue
        tokens.add(tok)
    cn_grams = _cn_char_ngrams(title or "", 2) | _cn_char_ngrams(title or "", 3)
    cn_grams = {
        g
        for g in cn_grams
        if g not in _STOP_TOKENS and g not in _GENERIC_ENTITY_TOKENS and len(g) >= 2
    }
    return {
        "norm": norm,
        "cves": cves,
        "types": types,
        "tokens": frozenset(tokens),
        "cn_grams": frozenset(list(cn_grams)[:80]),
    }


def _specific_tokens(tokens: frozenset) -> frozenset:
    return frozenset(t for t in tokens if t not in _GENERIC_ENTITY_TOKENS and t not in _STOP_TOKENS)


def fingerprint_overlap(fa: Dict[str, object], fb: Dict[str, object]) -> float:
    """0~1，越高越像同一事件。通配行业词（银行/保险）不能单独判同事件。"""
    cves_a: frozenset = fa.get("cves") or frozenset()  # type: ignore
    cves_b: frozenset = fb.get("cves") or frozenset()  # type: ignore
    if cves_a and cves_b and cves_a & cves_b:
        return 0.95

    tok_a = _specific_tokens(fa.get("tokens") or frozenset())  # type: ignore
    tok_b = _specific_tokens(fb.get("tokens") or frozenset())  # type: ignore
    typ_a: frozenset = fa.get("types") or frozenset()  # type: ignore
    typ_b: frozenset = fb.get("types") or frozenset()  # type: ignore
    grams_a: frozenset = fa.get("cn_grams") or frozenset()  # type: ignore
    grams_b: frozenset = fb.get("cn_grams") or frozenset()  # type: ignore

    score = 0.0
    ent_hit = len(tok_a & tok_b) if tok_a and tok_b else 0
    if ent_hit >= 1:
        score = max(score, 0.55 + 0.15 * min(ent_hit, 3))

    gram_inter = 0
    if grams_a and grams_b:
        shared_grams = grams_a & grams_b
        gram_inter = len(shared_grams)
        union = len(grams_a | grams_b) or 1
        j = gram_inter / union
        if gram_inter >= 8 and j >= 0.28:
            score = max(score, 0.62 + 0.35 * j)
        elif gram_inter >= 5 and j >= 0.22:
            score = max(score, 0.52 + 0.3 * j)
        elif gram_inter >= 3 and j >= 0.18 and ent_hit >= 1:
            score = max(score, 0.48 + 0.25 * j)

    if typ_a and typ_b and (typ_a & typ_b) and score >= 0.5:
        score = min(1.0, score + 0.1)

    # 必须有具体专名重叠，才能因「同类实害」抬到同事件
    if ent_hit >= 1 and typ_a and typ_b and (typ_a & typ_b):
        score = max(score, 0.78)

    na, nb = str(fa.get("norm") or ""), str(fb.get("norm") or "")
    if na and nb and (na in nb or nb in na) and min(len(na), len(nb)) >= _MIN_CORE_LEN:
        score = max(score, 0.88)

    return score


def _char_ngrams(s: str, n: int = 2) -> set:
    if len(s) < n:
        return {s} if s else set()
    return {s[i : i + n] for i in range(len(s) - n + 1)}


def title_similarity(a: str, b: str) -> float:
    na, nb = normalize_title(a), normalize_title(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    if len(na) >= _MIN_CORE_LEN and len(nb) >= _MIN_CORE_LEN:
        if na in nb or nb in na:
            return 0.92
    ratio = SequenceMatcher(None, na, nb).ratio()
    ga, gb = _char_ngrams(na), _char_ngrams(nb)
    if ga and gb:
        jacc = len(ga & gb) / len(ga | gb)
        ratio = max(ratio, jacc)
    if len(na) >= _LONG_SUBSTR and len(nb) >= _LONG_SUBSTR:
        shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
        for i in range(len(shorter) - _LONG_SUBSTR + 1):
            if shorter[i : i + _LONG_SUBSTR] in longer:
                ratio = max(ratio, 0.85)
                break
    return ratio


def combined_similarity(
    title_a: str,
    title_b: str,
    summary_a: str = "",
    summary_b: str = "",
) -> float:
    sim = title_similarity(title_a, title_b)
    fa = story_fingerprint(title_a, summary_a)
    fb = story_fingerprint(title_b, summary_b)
    ov = fingerprint_overlap(fa, fb)
    return max(sim, ov)


def is_same_story(
    title_a: str,
    title_b: str,
    threshold: float = _SIM_RATIO,
    summary_a: str = "",
    summary_b: str = "",
) -> bool:
    return combined_similarity(title_a, title_b, summary_a, summary_b) >= threshold


def classify_pair(
    title_a: str,
    title_b: str,
    summary_a: str = "",
    summary_b: str = "",
    threshold: float = _SIM_RATIO,
) -> str:
    """
    返回: same_event | followup | distinct | gray
    """
    sim = combined_similarity(title_a, title_b, summary_a, summary_b)
    follow_b = is_followup_title(title_b, summary_b)
    follow_a = is_followup_title(title_a, summary_a)
    fa = story_fingerprint(title_a, summary_a)
    fb = story_fingerprint(title_b, summary_b)
    ov = fingerprint_overlap(fa, fb)
    shared_anchor = bool(
        (fa.get("tokens") or frozenset()) & (fb.get("tokens") or frozenset())  # type: ignore
        or (fa.get("cn_grams") or frozenset()) & (fb.get("cn_grams") or frozenset())  # type: ignore
    )

    if sim >= max(threshold, 0.78):
        if follow_b and not follow_a:
            return "followup"
        if follow_b and sim < 0.93:
            return "followup"
        return "same_event"

    if sim >= threshold:
        if follow_b:
            return "followup"
        return "same_event"

    if ov >= 0.75:
        if follow_b:
            return "followup"
        return "same_event"

    # 明确跟进词 + 共享机构/字窗锚点 → 跟进（阈值放宽）
    if follow_b and shared_anchor and max(sim, ov) >= 0.22:
        return "followup"

    if _GRAY_LOW <= sim < threshold or (0.5 <= ov < 0.75 and sim >= _GRAY_LOW):
        if follow_b and (ov >= 0.4 or shared_anchor):
            return "followup"
        return "gray"

    return "distinct"


def find_duplicate_against(
    title: str,
    candidates: Sequence[Tuple[str, str]],
    threshold: float = _SIM_RATIO,
    summary: str = "",
    candidate_summaries: Optional[Dict[str, str]] = None,
) -> Tuple[str, str] | None:
    """
    candidates: [(title, link), ...]
    命中 same_event 则返回 (matched_title, matched_link)。
    跟进不在此函数里「当重复」——请用 match_against。
    """
    hit = match_against(
        title, candidates, threshold, summary, candidate_summaries
    )
    if hit and hit[0] == "same_event":
        return hit[1], hit[2]
    return None


def match_against(
    title: str,
    candidates: Sequence[Tuple[str, str]],
    threshold: float = _SIM_RATIO,
    summary: str = "",
    candidate_summaries: Optional[Dict[str, str]] = None,
) -> Optional[Tuple[str, str, str]]:
    """
    返回 (verdict, matched_title, matched_link)；
    verdict 为 same_event | followup；无匹配返回 None。
    灰区不在此消化（留给 LLM 批处理）。
    """
    sums = candidate_summaries or {}
    best_gray: Optional[Tuple[float, str, str]] = None
    for other_title, other_link in candidates:
        other_sum = sums.get(other_link, "")
        verdict = classify_pair(
            other_title, title, other_sum, summary, threshold=threshold
        )
        if verdict in ("same_event", "followup"):
            return verdict, other_title, other_link
        if verdict == "gray":
            sim = combined_similarity(title, other_title, summary, other_sum)
            if best_gray is None or sim > best_gray[0]:
                best_gray = (sim, other_title, other_link)
    # 灰区交给调用方收集，这里仍返回 None
    return None


def collect_gray_candidates(
    title: str,
    summary: str,
    candidates: Sequence[Tuple[str, str]],
    threshold: float = _SIM_RATIO,
    candidate_summaries: Optional[Dict[str, str]] = None,
    limit: int = 3,
) -> List[Tuple[str, str, float]]:
    """灰区候选：[(other_title, other_link, score), ...] 按分降序。"""
    sums = candidate_summaries or {}
    out: List[Tuple[str, str, float]] = []
    for other_title, other_link in candidates:
        other_sum = sums.get(other_link, "")
        verdict = classify_pair(
            other_title, title, other_sum, summary, threshold=threshold
        )
        if verdict != "gray":
            continue
        score = combined_similarity(title, other_title, summary, other_sum)
        out.append((other_title, other_link, score))
    out.sort(key=lambda x: -x[2])
    return out[:limit]


def dedupe_items_keep_first(
    items: List[dict],
    prior_titles: Iterable[Tuple[str, str]] | None = None,
    threshold: float = _SIM_RATIO,
    prior_summaries: Optional[Dict[str, str]] = None,
    use_llm: Optional[bool] = None,
) -> Tuple[List[dict], List[dict]]:
    """
    批次内 + 相对已有标题去重。
    保留先出现的；纯转载进 dropped；跟进入 kept 并带 _followup_of_*。
    灰区在启用 LLM 时二次判定。
    """
    prior = list(prior_titles or [])
    sums = dict(prior_summaries or {})
    kept: List[dict] = []
    dropped: List[dict] = []
    seen_local: List[Tuple[str, str]] = []
    gray_queue: List[dict] = []  # 暂存待 LLM 的 item 上下文

    def _all_cands() -> List[Tuple[str, str]]:
        return prior + seen_local

    for item in items:
        title = item.get("title") or ""
        link = item.get("link") or ""
        summary = item.get("summary") or ""
        if summary and link:
            sums[link] = summary

        hit = match_against(
            title, _all_cands(), threshold, summary, sums
        )
        if hit:
            verdict, mt, ml = hit
            if verdict == "same_event":
                dup = dict(item)
                dup["dedup_of_title"] = mt
                dup["dedup_of_link"] = ml
                dropped.append(dup)
                continue
            # followup：保留
            it = dict(item)
            it["is_followup"] = True
            it["_followup_of_title"] = mt
            it["_followup_of_link"] = ml
            kept.append(it)
            if title and link:
                seen_local.append((title, link))
            continue

        grays = collect_gray_candidates(
            title, summary, _all_cands(), threshold, sums, limit=2
        )
        if grays:
            gray_queue.append(
                {
                    "item": item,
                    "grays": grays,
                }
            )
            continue

        kept.append(item)
        if title and link:
            seen_local.append((title, link))

    # 灰区：LLM 或保守按 distinct 保留
    if use_llm is None:
        use_llm = (os.getenv("STORY_DEDUP_LLM", "1") or "1").strip().lower() not in (
            "0",
            "false",
            "no",
            "off",
        )

    llm_verdicts: Dict[str, str] = {}
    if gray_queue and use_llm:
        try:
            from story_dedup_llm import resolve_gray_pairs

            pairs = []
            for g in gray_queue:
                it = g["item"]
                gt, gl, _ = g["grays"][0]
                pairs.append(
                    {
                        "id": it.get("link") or id(it),
                        "new_title": it.get("title") or "",
                        "new_summary": (it.get("summary") or "")[:200],
                        "old_title": gt,
                        "old_summary": (sums.get(gl) or "")[:200],
                        "old_link": gl,
                    }
                )
            llm_verdicts = resolve_gray_pairs(pairs)
        except Exception as e:
            print(f"[去重] LLM 灰区失败，灰区按独立事件保留: {e}", flush=True)

    for g in gray_queue:
        it = dict(g["item"])
        title = it.get("title") or ""
        link = it.get("link") or ""
        gt, gl, _ = g["grays"][0]
        key = link or str(id(g["item"]))
        verdict = (llm_verdicts.get(key) or "distinct").strip().lower()
        if verdict == "same_event":
            it["dedup_of_title"] = gt
            it["dedup_of_link"] = gl
            dropped.append(it)
            continue
        if verdict == "followup":
            it["is_followup"] = True
            it["_followup_of_title"] = gt
            it["_followup_of_link"] = gl
            kept.append(it)
            if title and link:
                seen_local.append((title, link))
            continue
        # distinct / unknown
        kept.append(it)
        if title and link:
            seen_local.append((title, link))

    return kept, dropped


def merge_articles_for_display(
    articles: List[dict],
    threshold: float = _SIM_RATIO,
) -> List[dict]:
    """
    日报条目一览：同事件合并，主条保留，附 _dup_count / _dup_titles。
    跟进稿不合并进主条（单独保留，带 is_followup）。
    """
    if not articles:
        return []
    out: List[dict] = []
    for a in articles:
        title = a.get("title") or ""
        summary = a.get("summary") or ""
        merged = False
        for primary in out:
            if primary.get("is_followup") or a.get("is_followup"):
                # 跟进与其父可能相似，但不并进「转载」桶
                v = classify_pair(
                    primary.get("title") or "",
                    title,
                    primary.get("summary") or "",
                    summary,
                    threshold=threshold,
                )
                if v == "followup":
                    a = dict(a)
                    a["is_followup"] = True
                    a["_followup_of_title"] = primary.get("title")
                    a["_followup_of_link"] = primary.get("link")
                    break
                if v == "same_event":
                    primary["_dup_count"] = int(primary.get("_dup_count") or 0) + 1
                    titles = list(primary.get("_dup_titles") or [])
                    if title:
                        titles.append(title)
                    primary["_dup_titles"] = titles[:5]
                    merged = True
                    break
                continue
            v = classify_pair(
                primary.get("title") or "",
                title,
                primary.get("summary") or "",
                summary,
                threshold=threshold,
            )
            if v == "same_event":
                primary["_dup_count"] = int(primary.get("_dup_count") or 0) + 1
                titles = list(primary.get("_dup_titles") or [])
                if title:
                    titles.append(title)
                primary["_dup_titles"] = titles[:5]
                merged = True
                break
            if v == "followup":
                a = dict(a)
                a["is_followup"] = True
                a["_followup_of_title"] = primary.get("title")
                a["_followup_of_link"] = primary.get("link")
                break
        if not merged:
            out.append(dict(a))
    return out


def attach_followups_to_parents(
    day_articles: List[dict],
    parent_pool: List[dict],
    threshold: float = _SIM_RATIO,
) -> List[dict]:
    """
    将当日跟进稿挂到父事件；返回
    [{"parent_title","parent_link","parent_category","updates":[article,...]}, ...]
    """
    # 先给当日稿打跟进标记
    marked = []
    for a in day_articles:
        aa = dict(a)
        if aa.get("is_followup") and aa.get("_followup_of_link"):
            marked.append(aa)
            continue
        if not is_followup_title(aa.get("title") or "", aa.get("summary") or ""):
            continue
        # 在父池中找
        best = None
        best_score = 0.0
        for p in parent_pool:
            if (p.get("link") or "") == (aa.get("link") or ""):
                continue
            score = combined_similarity(
                p.get("title") or "",
                aa.get("title") or "",
                p.get("summary") or "",
                aa.get("summary") or "",
            )
            if score > best_score:
                best_score = score
                best = p
        # 跟进稿父事件匹配放宽：有共享锚点即可
        min_score = 0.22 if is_followup_title(aa.get("title") or "", aa.get("summary") or "") else max(
            0.5, threshold - 0.12
        )
        if best and best_score >= min_score:
            aa["is_followup"] = True
            aa["_followup_of_title"] = best.get("title")
            aa["_followup_of_link"] = best.get("link")
            marked.append(aa)

    groups: Dict[str, dict] = {}
    for a in marked:
        pl = a.get("_followup_of_link") or ""
        pt = a.get("_followup_of_title") or ""
        key = pl or pt
        if not key:
            continue
        if key not in groups:
            parent = next(
                (p for p in parent_pool if (p.get("link") or "") == pl),
                None,
            )
            groups[key] = {
                "parent_title": (parent or {}).get("title") or pt,
                "parent_link": pl,
                "parent_category": (parent or {}).get("category") or "",
                "updates": [],
            }
        groups[key]["updates"].append(a)
    return list(groups.values())
