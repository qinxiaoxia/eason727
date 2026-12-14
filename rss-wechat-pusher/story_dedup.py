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
    r"bleepingcomputer|securityweek|databreaches|darkreading|zdnet|theregister|"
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
# 技术通配词：不能当「同一漏洞/同一事件」锚点
# （否则 Cisco ESA 因 root 挂到 NFS2ROOT；IIS 因「微软+零日」挂到 Exchange）
_GENERIC_TECH_TOKENS = frozenset(
    {
        "root",
        "admin",
        "remote",
        "code",
        "execution",
        "privilege",
        "escalation",
        "zero",
        "zeroday",
        "zero-day",
        "0-day",
        "0day",
        "day",
        "patch",
        "patches",
        "exploit",
        "exploited",
        "vulnerability",
        "vulnerabilities",
        "malware",
        "ransomware",
        "header",
        "headers",
        "email",
        "server",
        "gateway",
        "linux",
        "windows",
        "microsoft",  # 厂商级不够；须 IIS/Exchange 等产品名
        "cisco",
        "apple",
        "google",
        "oracle",
        "漏洞",
        "零日",
        "在野",
        "提权",
        "利用",
        "远程",
        "补丁",
        "修复",
        "攻击",
        "入侵",
        "泄露",
        "劫持",
        "会话",
        "邮件",
        "网关",
        "安全",
        "微软",
        "思科",
        "苹果",
        "谷歌",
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
    return frozenset(
        t
        for t in tokens
        if t not in _GENERIC_ENTITY_TOKENS
        and t not in _GENERIC_TECH_TOKENS
        and t not in _STOP_TOKENS
    )


def _specific_cn_grams(grams: frozenset) -> frozenset:
    """去掉厂商/技术通配字窗，避免「微软零日」把 IIS 挂到 Exchange。"""
    out = set()
    for g in grams or ():
        if g in _STOP_TOKENS or g in _GENERIC_ENTITY_TOKENS or g in _GENERIC_TECH_TOKENS:
            continue
        # 含通配片段的 2/3 字窗也丢（微软、零日、漏洞…）
        if any(t in g for t in ("微软", "思科", "零日", "漏洞", "提权", "利用", "补丁", "在野")):
            continue
        out.add(g)
    return frozenset(out)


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
    # 字窗也要过滤通配，否则「微软+零日」gram 会把不同产品绑在一起
    grams_a = _specific_cn_grams(fa.get("cn_grams") or frozenset())  # type: ignore
    grams_b = _specific_cn_grams(fb.get("cn_grams") or frozenset())  # type: ignore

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

    # 必须有具体产品/机构专名重叠，才能因「同类实害」抬到同事件
    # （禁止仅 root / 零日 / 微软 这类通配抬分）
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


# 仅极高相似才规则直接判同事件；其余疑似同事件 → maybe_same 交 LLM
_RULE_SAME_SIM = float(os.getenv("STORY_DEDUP_RULE_SAME_SIM", "0.95") or "0.95")


def classify_pair(
    title_a: str,
    title_b: str,
    summary_a: str = "",
    summary_b: str = "",
    threshold: float = _SIM_RATIO,
) -> str:
    """
    返回: same_event | maybe_same | maybe_followup | distinct | gray

    - same_event：仅标题几乎一致（规则可定）
    - maybe_same / maybe_followup / gray：须 LLM 判定是否同一事件或实质跟进
    """
    sim = combined_similarity(title_a, title_b, summary_a, summary_b)
    follow_b = is_followup_title(title_b, summary_b)
    fa = story_fingerprint(title_a, summary_a)
    fb = story_fingerprint(title_b, summary_b)
    ov = fingerprint_overlap(fa, fb)
    na, nb = str(fa.get("norm") or ""), str(fb.get("norm") or "")
    spec_a = _specific_tokens(fa.get("tokens") or frozenset())  # type: ignore
    spec_b = _specific_tokens(fb.get("tokens") or frozenset())  # type: ignore
    # 跟进/同事件锚点：必须有「具体产品或机构」专名重叠；通配字窗不算
    strong_anchor = bool(spec_a & spec_b)
    soft_grams = _specific_cn_grams(fa.get("cn_grams") or frozenset()) & _specific_cn_grams(  # type: ignore
        fb.get("cn_grams") or frozenset()  # type: ignore
    )
    shared_anchor = strong_anchor or bool(soft_grams)

    # 几乎同一标题 → 规则同事件（多源转载）
    if na and nb and (na == nb or sim >= _RULE_SAME_SIM):
        return "same_event"

    # 疑似同事件 / 跟进 → 一律交 LLM（不再用规则直接 same_event）
    # 跟进额外要求 strong_anchor，避免「同厂商不同产品 / 仅共有 root」进 LLM 被误判
    if sim >= threshold or ov >= 0.72:
        if follow_b and strong_anchor:
            return "maybe_followup"
        if follow_b and not strong_anchor:
            return "distinct"
        # 标题串相似但无具体产品/机构锚点（如 IIS vs Exchange 共有 zero-day exploited）
        if not strong_anchor and ov < 0.55 and sim < _RULE_SAME_SIM:
            return "gray" if sim >= _GRAY_LOW else "distinct"
        return "maybe_same"

    if follow_b and strong_anchor and max(sim, ov) >= 0.28:
        return "maybe_followup"

    if shared_anchor and max(sim, ov) >= 0.40:
        return "maybe_same"

    if _GRAY_LOW <= max(sim, ov) < threshold:
        # 灰区跟进同样要强锚点
        if follow_b and strong_anchor:
            return "maybe_followup"
        if follow_b:
            return "distinct"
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
    verdict: same_event | maybe_same | maybe_followup；其余 None。
    """
    sums = candidate_summaries or {}
    best: Optional[Tuple[float, str, str, str]] = None
    for other_title, other_link in candidates:
        other_sum = sums.get(other_link, "")
        verdict = classify_pair(
            other_title, title, other_sum, summary, threshold=threshold
        )
        if verdict == "same_event":
            return verdict, other_title, other_link
        if verdict in ("maybe_same", "maybe_followup", "gray"):
            score = combined_similarity(title, other_title, summary, other_sum)
            if best is None or score > best[0]:
                hint = "maybe_same" if verdict == "gray" else verdict
                best = (score, hint, other_title, other_link)
    if best:
        return best[1], best[2], best[3]
    return None


def collect_llm_candidates(
    title: str,
    summary: str,
    candidates: Sequence[Tuple[str, str]],
    threshold: float = _SIM_RATIO,
    candidate_summaries: Optional[Dict[str, str]] = None,
    limit: int = 3,
) -> List[Tuple[str, str, float, str]]:
    """
    待 LLM 判定的候选：[(other_title, other_link, score, hint), ...]
    hint: gray | maybe_same | maybe_followup
    """
    sums = candidate_summaries or {}
    out: List[Tuple[str, str, float, str]] = []
    for other_title, other_link in candidates:
        other_sum = sums.get(other_link, "")
        verdict = classify_pair(
            other_title, title, other_sum, summary, threshold=threshold
        )
        if verdict not in ("gray", "maybe_same", "maybe_followup"):
            continue
        score = combined_similarity(title, other_title, summary, other_sum)
        hint = "maybe_same" if verdict == "gray" else verdict
        out.append((other_title, other_link, score, hint))
    out.sort(key=lambda x: -x[2])
    return out[:limit]


def item_publish_sort_key(item: dict) -> str:
    """发稿时间排序键：越早越小；无时间靠后。"""
    pub = (item.get("published_str") or "").strip()[:19]
    if pub:
        return pub
    seen = (item.get("first_seen_at") or "").strip()[:19]
    if seen:
        return seen
    return "9999-99-99 99:99:99"


def dedupe_items_keep_first(
    items: List[dict],
    prior_titles: Iterable[Tuple[str, str]] | None = None,
    threshold: float = _SIM_RATIO,
    prior_summaries: Optional[Dict[str, str]] = None,
    prior_published: Optional[Dict[str, str]] = None,
    use_llm: Optional[bool] = None,
) -> Tuple[List[dict], List[dict]]:
    """
    批次内 + 相对已推标题去重。
    - 批次按发稿时间升序，同事件保留最早发稿
    - 疑似同事件 / 跟进交 LLM；LLM 判 same_event 则去重
    """
    # 先发先处理 → 后发更容易对上「已保留的最早稿」
    ordered = sorted(list(items or []), key=item_publish_sort_key)
    prior = list(prior_titles or [])
    sums = dict(prior_summaries or {})
    pubs = dict(prior_published or {})
    for it in ordered:
        lk = it.get("link") or ""
        if lk and it.get("published_str"):
            pubs[lk] = str(it.get("published_str") or "")[:19]
        if lk and it.get("summary"):
            sums[lk] = (it.get("summary") or "")[:400]

    kept: List[dict] = []
    dropped: List[dict] = []
    seen_local: List[Tuple[str, str]] = []
    llm_queue: List[dict] = []
    # link → 已保留条目（用于同事件时记录「保留的是哪条」）
    kept_by_link: Dict[str, dict] = {}

    def _all_cands() -> List[Tuple[str, str]]:
        return prior + seen_local

    for item in ordered:
        title = item.get("title") or ""
        link = item.get("link") or ""
        summary = item.get("summary") or ""

        hit = match_against(title, _all_cands(), threshold, summary, sums)
        if hit:
            verdict, mt, ml = hit
            if verdict == "same_event":
                dup = dict(item)
                dup["dedup_of_title"] = mt
                dup["dedup_of_link"] = ml
                dropped.append(dup)
                continue
            llm_queue.append(
                {
                    "item": item,
                    "parent_title": mt,
                    "parent_link": ml,
                    "hint": verdict,
                }
            )
            continue

        cands = collect_llm_candidates(
            title, summary, _all_cands(), threshold, sums, limit=2
        )
        if cands:
            gt, gl, _, hint = cands[0]
            llm_queue.append(
                {
                    "item": item,
                    "parent_title": gt,
                    "parent_link": gl,
                    "hint": hint,
                }
            )
            continue

        kept.append(item)
        if title and link:
            seen_local.append((title, link))
            kept_by_link[link] = item

    if use_llm is None:
        use_llm = (os.getenv("STORY_DEDUP_LLM", "1") or "1").strip().lower() not in (
            "0",
            "false",
            "no",
            "off",
        )

    llm_verdicts: Dict[str, str] = {}
    if llm_queue and use_llm:
        try:
            from story_dedup_llm import resolve_relation_pairs

            pairs = []
            for g in llm_queue:
                it = g["item"]
                pl = g.get("parent_link") or ""
                pairs.append(
                    {
                        "id": it.get("link") or str(id(it)),
                        "new_title": it.get("title") or "",
                        "new_summary": (it.get("summary") or "")[:280],
                        "new_published": (it.get("published_str") or "")[:19],
                        "old_title": g.get("parent_title") or "",
                        "old_summary": (sums.get(pl) or "")[:280],
                        "old_link": pl,
                        "old_published": (pubs.get(pl) or "")[:19],
                        "hint": g.get("hint") or "maybe_same",
                    }
                )
            llm_verdicts = resolve_relation_pairs(pairs)
        except Exception as e:
            print(f"[去重] LLM 关系判定失败，疑似对按独立事件保留: {e}", flush=True)

    # LLM 队列也按发稿时间处理，保证「先发保留」
    llm_queue.sort(key=lambda g: item_publish_sort_key(g.get("item") or {}))

    for g in llm_queue:
        it = dict(g["item"])
        title = it.get("title") or ""
        link = it.get("link") or ""
        mt = g.get("parent_title") or ""
        ml = g.get("parent_link") or ""
        key = link or str(id(g["item"]))
        verdict = (llm_verdicts.get(key) or "distinct").strip().lower()

        # 若 LLM 未开：高置信 maybe_same 仍不当同事件丢掉，避免误杀
        if verdict == "same_event":
            it["dedup_of_title"] = mt
            it["dedup_of_link"] = ml
            dropped.append(it)
            print(
                f"[去重] LLM同事件，保留先发「{mt[:28]}」，去掉「{title[:28]}」",
                flush=True,
            )
            continue
        if verdict == "followup":
            it["is_followup"] = True
            it["_followup_of_title"] = mt
            it["_followup_of_link"] = ml
            kept.append(it)
            if title and link:
                seen_local.append((title, link))
                kept_by_link[link] = it
            continue
        kept.append(it)
        if title and link:
            seen_local.append((title, link))
            kept_by_link[link] = it

    # 输出仍按发稿时间，便于推送顺序稳定
    kept.sort(key=item_publish_sort_key)
    return kept, dropped


def merge_articles_for_display(
    articles: List[dict],
    threshold: float = _SIM_RATIO,
) -> List[dict]:
    """
    日报条目一览：同事件合并，主条保留，附 _dup_count / _dup_titles。
    已确认跟进稿（is_followup）不并进转载桶。
    """
    if not articles:
        return []
    out: List[dict] = []
    for a in articles:
        title = a.get("title") or ""
        summary = a.get("summary") or ""
        if a.get("is_followup"):
            out.append(dict(a))
            continue
        merged = False
        for primary in out:
            if primary.get("is_followup"):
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
        if not merged:
            out.append(dict(a))
    return out


def attach_followups_to_parents(
    day_articles: List[dict],
    parent_pool: List[dict],
    threshold: float = _SIM_RATIO,
) -> List[dict]:
    """
    将「LLM 已确认」或本函数经 LLM 新确认的跟进稿挂到父事件。
    返回 [{"parent_title","parent_link","parent_category","updates":[...]}, ...]
    """
    marked = []
    pending_llm: List[dict] = []

    for a in day_articles:
        aa = dict(a)
        if aa.get("is_followup") and aa.get("_followup_of_link"):
            marked.append(aa)
            continue
        # 候选：标题含进展词，或与父池高相关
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
        hint_fu = is_followup_title(aa.get("title") or "", aa.get("summary") or "")
        if not best or best_score < 0.35:
            continue
        if not hint_fu and best_score < max(0.55, threshold - 0.05):
            continue
        pending_llm.append({"item": aa, "parent": best, "score": best_score})

    if pending_llm:
        try:
            from story_dedup_llm import resolve_relation_pairs

            pairs = []
            for row in pending_llm:
                it = row["item"]
                p = row["parent"]
                pairs.append(
                    {
                        "id": it.get("link") or str(id(it)),
                        "new_title": it.get("title") or "",
                        "new_summary": (it.get("summary") or "")[:280],
                        "old_title": p.get("title") or "",
                        "old_summary": (p.get("summary") or "")[:280],
                        "old_link": p.get("link") or "",
                        "hint": "maybe_followup",
                    }
                )
            verdicts = resolve_relation_pairs(pairs)
            for row in pending_llm:
                it = row["item"]
                p = row["parent"]
                key = it.get("link") or str(id(it))
                if (verdicts.get(key) or "").strip().lower() != "followup":
                    continue
                it["is_followup"] = True
                it["_followup_of_title"] = p.get("title")
                it["_followup_of_link"] = p.get("link")
                marked.append(it)
        except Exception as e:
            print(f"[日报跟进] LLM 确认失败，跳过规则挂靠: {e}", flush=True)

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
