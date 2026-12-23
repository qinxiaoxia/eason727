"""
跨源同一事件去重 / 跟进挂靠。

架构（LLM 主判）：
  1) 规则只做召回 Top-K + 硬闸（完全同题 / 高置信中文转载 / 专名冲突）
  2) LLM 对候选终裁：same_event | followup | distinct
  3) 同事件保留最先发稿；实质跟进保留并标记 is_followup / _followup_of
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

# 中文标题里 CVE 常紧贴汉字（漏洞CVE-…），不能靠 \b；改写也可能误写成 CVS-
_CVE_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:CVE|CVS)[-_\s]?\d{4}[-_\s]?\d{4,7}(?!\d)"
)
_CVE_ID_TOKEN = re.compile(r"(?i)^(?:cve|cvs)[-_]?\d{4}[-_]?\d{4,7}$")
# 同 CVE 但出现新阶段：公开 PoC / 加入 KEV / 回补旧版本，不当纯转载丢掉
_VULN_STAGE_HINT = re.compile(
    r"(?i)("
    r"\bpoc\b|proof[\s-]?of[\s-]?concept|概念验证|公开(?:了)?(?:利用|exploit)|"
    r"exploit\s+(?:released|published|code)|"
    r"\bkev\b|known exploited|已知被利用|加入已知被利用|纳入已知被利用|"
    r"backport|回补|旧款"
    r")"
)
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
        "macos",
        "wild",  # in the wild 套话
        "previously",
        "undisclosed",
        "testing",
        "reveals",
        "flaws",
        "flaw",
        "script",
        "hardening",
        "revised",
        "release",
        "released",
        "address",
        "actively",
        "microsoft",  # 厂商级不够；须 IIS/Exchange/365 等产品名
        "cisco",
        "apple",
        "google",
        "oracle",
        "authentication",
        "authorize",
        "authorization",
        "bypass",
        "attacker",
        "attackers",
        "spoof",
        "spoofing",
        "phishing",
        "brands",
        "brand",
        "cloud",
        "helps",
        "worldwide",
        "over",
        "lets",
        "allow",
        "allows",
        "forge",
        "forged",
        "identity",
        "credentials",
        "credential",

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
        "认证",
        "绕过",
        "伪造",
        "缺陷",
        "钓鱼",
        "品牌",
        "攻击者",
    }
)

# 产品/组件专名（含空格数字），避免只剩 microsoft 被通配丢掉后无法对齐同漏洞
_PRODUCT_TOKEN = re.compile(
    r"(?i)("
    r"microsoft\s*365|office\s*365|\bm365\b|exchange\s+online|exchange\s+server|"
    r"azure\s+ad|entra\s+id|active\s+directory|"
    r"apereo\s*cas|\bcas\b|zotero|mailbird|fastcore|shai[\s\-]?hulud|"
    r"\biis\b|nginx|apache\s+http|spring\s+boot|wordpress|"
    r"fortinet|pan[\s\-]?os|big[\s\-]?ip|vite\b|orjson|"
    r"cursor|anthropic|openai|claude\b"
    r")"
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
    """
    是否像「实质跟进」表述。展示用前缀【跟进】不计入，
    避免去重后再带前缀反过来污染召回 hint / 规则。
    """
    t = re.sub(r"^\s*【\s*跟进\s*】\s*", "", title or "")
    t = re.sub(r"^\s*\[\s*follow[\s-]?up\s*\]\s*", "", t, flags=re.I)
    blob = f"{t}\n{summary or ''}"[:1200]
    return bool(_FOLLOWUP_HINT.search(blob))


_PROGRESS_DELTA = re.compile(
    r"(?i)("
    r"已恢复|恢复运营|恢复服务|全面恢复|部分恢复|官方确认|官方回应|定责|处罚|整改|"
    r"补丁已发布|已发布补丁|修复完成|影响扩大|最新进展|调查结论|立案|"
    r"restored|services?\s+restored|back\s+online|"
    r"remediat(?:ion|ed)|patch(?:ed)?\s+released"
    r")"
)
# 跟进进展只看标题和摘要开头，避免正文旧闻里的 back online 等套话误判
_DELTA_SUMMARY_LEN = 280


def substantive_followup_delta(
    new_title: str,
    old_title: str,
    new_summary: str = "",
    old_summary: str = "",
) -> bool:
    """新稿相对旧稿是否真有进展表述（无则不得判 followup）。"""
    nt = re.sub(r"^\s*【\s*跟进\s*】\s*", "", new_title or "")
    ot = re.sub(r"^\s*【\s*跟进\s*】\s*", "", old_title or "")
    new_blob = f"{nt}\n{(new_summary or '')[:_DELTA_SUMMARY_LEN]}"
    old_blob = f"{ot}\n{(old_summary or '')[:_DELTA_SUMMARY_LEN]}"
    if _PROGRESS_DELTA.search(new_blob) and not _PROGRESS_DELTA.search(old_blob):
        return True
    # 标题已明显改写且带跟进语义，且与旧题不够像
    if is_followup_title(nt, new_summary) and combined_similarity(
        nt, ot, new_summary, old_summary
    ) < 0.72:
        return True
    return False


def near_duplicate_titles(
    title_a: str,
    title_b: str,
    summary_a: str = "",
    summary_b: str = "",
    *,
    floor: float = 0.78,
) -> bool:
    """标题实质相同（含仅差【跟进】/译标/中英同述）→ 应同事件去重，不得判 followup。"""
    if entities_conflict(title_a, title_b, summary_a, summary_b):
        return False
    na, nb = normalize_title(title_a), normalize_title(title_b)
    if na and nb and (na == nb or na in nb or nb in na):
        return True
    sim = combined_similarity(title_a, title_b, summary_a, summary_b)
    if sim >= floor:
        return True
    fa = story_fingerprint(title_a, summary_a)
    fb = story_fingerprint(title_b, summary_b)
    spec = _specific_tokens(fa.get("tokens") or frozenset()) & _specific_tokens(  # type: ignore
        fb.get("tokens") or frozenset()  # type: ignore
    )
    ov = fingerprint_overlap(fa, fb)
    # 共享具体专名（如 DEUTZ）且整体够像、又无进展差 → 视同转载
    if spec and sim >= 0.55 and ov >= 0.55:
        return True
    if spec and ov >= 0.78 and sim >= 0.48:
        return True
    return False


def extract_cves(text: str) -> frozenset:
    """抽出 CVE 编号；兼容中文紧贴写法，以及标题改写把 CVE 误成 CVS。"""
    out = set()
    for m in _CVE_RE.finditer(text or ""):
        nums = re.findall(r"\d+", m.group(0))
        if len(nums) >= 2:
            out.add(f"CVE-{nums[0]}-{nums[1]}")
    return frozenset(out)


def cves_from_article(title: str, summary: str = "") -> frozenset:
    return extract_cves(f"{title or ''}\n{summary or ''}")


def shared_cve_ids(
    title_a: str,
    title_b: str,
    summary_a: str = "",
    summary_b: str = "",
) -> frozenset:
    return cves_from_article(title_a, summary_a) & cves_from_article(title_b, summary_b)


def vuln_stage_followup(
    new_title: str,
    old_title: str,
    new_summary: str = "",
    old_summary: str = "",
) -> bool:
    """同漏洞后续阶段（标题出现 PoC/KEV/回补），应保留为跟进，不当转载丢掉。"""
    # 只看标题：转载摘要常顺带写公开 PoC / 列入 KEV，不能据此当成新阶段
    return bool(
        _VULN_STAGE_HINT.search(new_title or "")
        and not _VULN_STAGE_HINT.search(old_title or "")
    )


def same_cve_story(
    title_a: str,
    title_b: str,
    summary_a: str = "",
    summary_b: str = "",
) -> bool:
    """
    同一漏洞编号视为同事件。周报/合集若列出很多 CVE，须编号出现在至少一侧标题，避免误并。
    """
    a = cves_from_article(title_a, summary_a)
    b = cves_from_article(title_b, summary_b)
    inter = a & b
    if not inter:
        return False
    if len(a) > 3 or len(b) > 3:
        titled = extract_cves(title_a) | extract_cves(title_b)
        return bool(inter & titled)
    return True


def item_compare_titles(item: dict) -> List[str]:
    """去重比对用标题：中文改写 + 原文都要，避免只拿一侧对不上。"""
    out: List[str] = []
    seen = set()
    for t in (
        (item.get("title_zh") or "").strip(),
        (item.get("_dedupe_title") or "").strip(),
        (item.get("title") or "").strip(),
    ):
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def story_fingerprint(title: str, summary: str = "") -> Dict[str, object]:
    """
    轻量事件指纹：cves / tokens / cn_grams / event_types / norm。
    """
    blob = f"{title or ''}\n{(summary or '')[:1200]}"
    norm = normalize_title(title or "")
    cves = extract_cves(blob)
    types = frozenset(m.group(0).lower() for m in _EVENT_TYPE.finditer(blob))
    tokens: set = set()
    for m in _ENTITY_HINTS.finditer(title or ""):
        tokens.add(m.group(0).lower().replace(" ", ""))
    for m in _PRODUCT_TOKEN.finditer(f"{title or ''} {summary or ''}"):
        tokens.add(re.sub(r"\s+", "", m.group(0).lower()))
    for m in _TOKEN_EN.finditer(title or ""):
        tok = m.group(0).lower()
        # 英文专名至少 4 字符，避免 AI/IT/App 误伤
        if (
            tok in _STOP_TOKENS
            or len(tok) < 4
            or tok.startswith("cve-")
            or tok.startswith("cvs-")
            or _CVE_ID_TOKEN.match(tok)
        ):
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


def entities_conflict(
    title_a: str,
    title_b: str,
    summary_a: str = "",
    summary_b: str = "",
) -> bool:
    """双方都有具体专名且互不重叠 → 不同主体（禁止同事件/跟进）。"""
    if same_cve_story(title_a, title_b, summary_a, summary_b):
        return False
    fa = story_fingerprint(title_a, summary_a)
    fb = story_fingerprint(title_b, summary_b)
    sa = _specific_tokens(fa.get("tokens") or frozenset())  # type: ignore
    sb = _specific_tokens(fb.get("tokens") or frozenset())  # type: ignore
    return bool(sa and sb and not (sa & sb))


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
    # （禁止仅 authentication/bypass/攻击者 等通配抬分；至少 2 个具体 token）
    if ent_hit >= 2 and typ_a and typ_b and (typ_a & typ_b):
        score = max(score, 0.78)

    na, nb = str(fa.get("norm") or ""), str(fb.get("norm") or "")
    if na and nb and (na in nb or nb in na) and min(len(na), len(nb)) >= _MIN_CORE_LEN:
        score = max(score, 0.88)

    return score


def _char_ngrams(s: str, n: int = 2) -> set:
    if len(s) < n:
        return {s} if s else set()
    return {s[i : i + n] for i in range(len(s) - n + 1)}


# 纯英文长子串抬分时忽略的通配词干（避免 vulnerabilities 等把无关稿抬到 0.85）
_EN_GENERIC_SUBSTR = frozenset(
    {
        "vulnerability",
        "vulnerabilities",
        "vulnerabilit",
        "security",
        "cybersecurity",
        "ransomware",
        "activelyexplo",
        "exploitation",
        "zeroday",
        "0day",
        "patch",
        "patches",
        "patched",
        "disclosure",
        "undisclosed",
        "previously",
        "critical",
        "remote",
        "codeexecution",
        "privilege",
        "escalation",
        "authentication",
        "unauthorized",
        "compromise",
        "compromised",
        "malware",
        "phishing",
        "botnet",
        "advisory",
        "released",
        "addressing",
        "addresses",
        "hardeningscript",
        "beforetherelease",
    }
)


def _has_cjk(s: str) -> bool:
    return bool(re.search(r"[\u4e00-\u9fff]", s or ""))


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
    # 长公共子串抬分：中文保留；纯英文须更长且非子串通配词干
    # （否则 vulnerabilities 等 12 字符就会把 Mitel 与 Anthropic 抬到 0.85）
    use_cjk = _has_cjk(na) or _has_cjk(nb)
    need = _LONG_SUBSTR if use_cjk else max(_LONG_SUBSTR + 8, 20)
    if len(na) >= need and len(nb) >= need:
        shorter, longer = (na, nb) if len(na) <= len(nb) else (nb, na)
        for i in range(len(shorter) - need + 1):
            sub = shorter[i : i + need]
            if sub not in longer:
                continue
            if not use_cjk and (
                sub in _EN_GENERIC_SUBSTR
                or any(g in sub for g in _EN_GENERIC_SUBSTR if len(g) >= 8)
            ):
                continue
            ratio = max(ratio, 0.85 if use_cjk else 0.78)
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


# 几乎全文一致才用超高阈值；中文改写转载用稍低阈值 + 字窗重叠（规则快路径）
_RULE_SAME_SIM = float(os.getenv("STORY_DEDUP_RULE_SAME_SIM", "0.95") or "0.95")
_RULE_REPOST_SIM = float(os.getenv("STORY_DEDUP_RULE_REPOST_SIM", "0.82") or "0.82")
_RULE_REPOST_GRAMS = int(os.getenv("STORY_DEDUP_RULE_REPOST_GRAMS", "4") or "4")
# LLM 主判：召回阈值放宽 + Top-K
_RECALL_SIM = float(os.getenv("STORY_DEDUP_RECALL_SIM", "0.35") or "0.35")
_LLM_TOPK = int(os.getenv("STORY_DEDUP_LLM_TOPK", "5") or "5")
_NUM_TOKEN = re.compile(r"\d{2,}")


def rule_fast_same_event(
    title_a: str,
    title_b: str,
    summary_a: str = "",
    summary_b: str = "",
) -> bool:
    """
    规则可直接定案的同事件：归一化全同、超高相似、或高置信中文改写转载。
    专名冲突一律 False。
    """
    if entities_conflict(title_a, title_b, summary_a, summary_b):
        return False
    # 同一 CVE 的通告/转载直接定案；有实质跟进（如公开 PoC）才留给后续
    if same_cve_story(title_a, title_b, summary_a, summary_b):
        if vuln_stage_followup(title_b, title_a, summary_b, summary_a):
            return False
        if is_followup_title(title_b, summary_b) and substantive_followup_delta(
            title_b, title_a, summary_b, summary_a
        ):
            return False
        return True
    sim = combined_similarity(title_a, title_b, summary_a, summary_b)
    fa = story_fingerprint(title_a, summary_a)
    fb = story_fingerprint(title_b, summary_b)
    na, nb = str(fa.get("norm") or ""), str(fb.get("norm") or "")
    if na and nb and na == nb:
        return True
    if sim >= _RULE_SAME_SIM:
        return True
    if is_followup_title(title_b, summary_b):
        return False
    soft_grams = _specific_cn_grams(fa.get("cn_grams") or frozenset()) & _specific_cn_grams(  # type: ignore
        fb.get("cn_grams") or frozenset()  # type: ignore
    )
    shared_nums = set(_NUM_TOKEN.findall(na)) & set(_NUM_TOKEN.findall(nb))
    if sim >= _RULE_REPOST_SIM and len(soft_grams) >= _RULE_REPOST_GRAMS:
        return True
    if (
        sim >= 0.75
        and len(soft_grams) >= _RULE_REPOST_GRAMS
        and shared_nums
    ):
        return True
    return False


def recall_relation_candidates(
    title: str,
    summary: str,
    candidates: Sequence[Tuple[str, str]],
    candidate_summaries: Optional[Dict[str, str]] = None,
    limit: Optional[int] = None,
    recall_sim: Optional[float] = None,
) -> List[Tuple[str, str, float, str]]:
    """
    廉价召回待 LLM 终裁的对照稿。
    返回 [(other_title, other_link, score, hint), ...]，已按 score 降序，最多 limit 条。
    专名冲突的对照稿直接跳过（不进 LLM）。
    """
    sums = candidate_summaries or {}
    top_k = _LLM_TOPK if limit is None else max(1, int(limit))
    floor = _RECALL_SIM if recall_sim is None else float(recall_sim)
    out: List[Tuple[str, str, float, str]] = []
    follow_new = is_followup_title(title, summary)
    for other_title, other_link in candidates:
        if not other_title:
            continue
        other_sum = sums.get(other_link, "")
        if entities_conflict(title, other_title, summary, other_sum):
            continue
        score = combined_similarity(title, other_title, summary, other_sum)
        fa = story_fingerprint(title, summary)
        fb = story_fingerprint(other_title, other_sum)
        ov = fingerprint_overlap(fa, fb)
        # 跟进词 + 弱重叠也召回，避免实质进展因字面分低漏挂
        weak_ok = follow_new and max(score, ov) >= max(0.22, floor - 0.12)
        if score < floor and ov < floor and not weak_ok:
            continue
        # 高相似优先同事件，勿因标题里有「跟进」二字就暗示 followup
        if near_duplicate_titles(title, other_title, summary, other_sum) or max(
            score, ov
        ) >= 0.82:
            hint = "maybe_same"
        elif follow_new and max(score, ov) >= 0.28:
            hint = "maybe_followup"
        elif score >= _SIM_RATIO or ov >= 0.55:
            hint = "maybe_same"
        else:
            hint = "gray"
        out.append((other_title, other_link, max(score, ov), hint))
    # 同一对照稿可能同时有中文标题和原文，按 link 留最高分，避免占满 Top-K
    best: Dict[str, Tuple[str, str, float, str]] = {}
    for row in out:
        prev = best.get(row[1])
        if prev is None or row[2] > prev[2]:
            best[row[1]] = row
    ranked = sorted(best.values(), key=lambda x: -x[2])
    return ranked[:top_k]


def classify_pair(
    title_a: str,
    title_b: str,
    summary_a: str = "",
    summary_b: str = "",
    threshold: float = _SIM_RATIO,
) -> str:
    """
    返回: same_event | maybe_same | maybe_followup | distinct | gray

    - same_event：标题几乎一致，或高相似中文改写转载（规则可定）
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
    shared_nums = set(_NUM_TOKEN.findall(na)) & set(_NUM_TOKEN.findall(nb))
    # 双方都有专名且互不重叠（汇丰 vs 渣打 / Mitel vs Anthropic）→ 不同主体
    conflicting_entities = bool(spec_a and spec_b and not (spec_a & spec_b))

    if same_cve_story(title_a, title_b, summary_a, summary_b):
        if vuln_stage_followup(title_b, title_a, summary_b, summary_a) or (
            follow_b
            and substantive_followup_delta(title_b, title_a, summary_b, summary_a)
        ):
            return "maybe_followup"
        return "same_event"

    # 专名冲突：绝不是同事件/跟进（勿再进 LLM 灰区被误挂「关联此前」）
    if conflicting_entities:
        return "distinct"

    # 几乎同一标题 → 规则同事件（多源转载）
    if na and nb and na == nb:
        return "same_event"
    if na and nb and sim >= _RULE_SAME_SIM:
        return "same_event"

    # 中文改写转载：标题高度相似 + 具体字窗（可选数字锚点）→ 直接同事件
    # 例：「网络攻击」vs「黑客攻击」、「血液机构冷库」vs「血液冷库」
    if (
        not follow_b
        and sim >= _RULE_REPOST_SIM
        and len(soft_grams) >= _RULE_REPOST_GRAMS
    ):
        return "same_event"
    if (
        not follow_b
        and sim >= 0.75
        and len(soft_grams) >= _RULE_REPOST_GRAMS
        and shared_nums
    ):
        return "same_event"

    # 疑似同事件 / 跟进 → 交 LLM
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
    verdict: same_event | maybe_same | maybe_followup | gray；其余 None。
    规则快路径优先；否则返回召回 Top-1（供旧调用方，主流程请用 recall + LLM）。
    """
    sums = candidate_summaries or {}
    for other_title, other_link in candidates:
        other_sum = sums.get(other_link, "")
        if rule_fast_same_event(other_title, title, other_sum, summary):
            return "same_event", other_title, other_link
    recalled = recall_relation_candidates(
        title,
        summary,
        candidates,
        candidate_summaries=sums,
        limit=1,
        recall_sim=min(_RECALL_SIM, float(threshold)) if threshold else _RECALL_SIM,
    )
    if recalled:
        ot, ol, _, hint = recalled[0]
        return hint, ot, ol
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
    兼容旧名：改为召回 Top-K（threshold 仅作下限参考，默认走 STORY_DEDUP_RECALL_SIM）。
    """
    floor = min(float(threshold), _RECALL_SIM) if threshold else _RECALL_SIM
    return recall_relation_candidates(
        title,
        summary,
        candidates,
        candidate_summaries=candidate_summaries,
        limit=limit,
        recall_sim=floor,
    )


def item_publish_sort_key(item: dict) -> str:
    """发稿时间排序键：越早越小；无时间靠后。"""
    pub = (item.get("published_str") or "").strip()[:19]
    if pub:
        return pub
    seen = (item.get("first_seen_at") or "").strip()[:19]
    if seen:
        return seen
    return "9999-99-99 99:99:99"


def _llm_dedup_enabled(use_llm: Optional[bool]) -> bool:
    if use_llm is not None:
        return bool(use_llm)
    return (os.getenv("STORY_DEDUP_LLM", "1") or "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def dedupe_items_keep_first(
    items: List[dict],
    prior_titles: Iterable[Tuple[str, str]] | None = None,
    threshold: float = _SIM_RATIO,
    prior_summaries: Optional[Dict[str, str]] = None,
    prior_published: Optional[Dict[str, str]] = None,
    use_llm: Optional[bool] = None,
) -> Tuple[List[dict], List[dict]]:
    """
    批次内 + 相对已推标题去重（LLM 主判）。

    - 按发稿时间升序；同事件保留最早发稿
    - 规则快路径：完全同题 / 高置信中文转载 → 直接 same_event
    - 其余：召回 Top-K → LLM 终裁 same_event / followup / distinct
    - 专名冲突对照稿不进候选；LLM 误判再硬闸否决
    """
    ordered = sorted(list(items or []), key=item_publish_sort_key)
    prior = list(prior_titles or [])
    sums = dict(prior_summaries or {})
    pubs = dict(prior_published or {})
    for it in ordered:
        lk = it.get("link") or ""
        if lk and it.get("published_str"):
            pubs[lk] = str(it.get("published_str") or "")[:19]
        if lk and it.get("summary"):
            sums[lk] = (it.get("summary") or "")[:1200]

    kept: List[dict] = []
    dropped: List[dict] = []
    seen_local: List[Tuple[str, str]] = []
    # 已进 LLM 队列、尚未定案的本批稿——必须对后续稿可见，否则同批双源会双推
    pending_local: List[Tuple[str, str]] = []
    llm_queue: List[dict] = []
    kept_by_link: Dict[str, dict] = {}
    do_llm = _llm_dedup_enabled(use_llm)

    def _dedupe_title(it: dict) -> str:
        """优先中文标题，避免英原文 vs 译名召回失败。"""
        aliases = item_compare_titles(it)
        return aliases[0] if aliases else ""

    def _all_cands() -> List[Tuple[str, str]]:
        return prior + seen_local + pending_local

    def _remember_titles(bucket: List[Tuple[str, str]], item: dict) -> None:
        lk = item.get("link") or ""
        if not lk:
            return
        for t in item_compare_titles(item):
            bucket.append((t, lk))

    def _keep(item: dict) -> None:
        kept.append(item)
        lk = item.get("link") or ""
        if lk:
            _remember_titles(seen_local, item)
            kept_by_link[lk] = item
            # 已定案保留则从 pending 去掉，避免重复对照
            pending_local[:] = [(pt, pl) for pt, pl in pending_local if pl != lk]

    for item in ordered:
        aliases = item_compare_titles(item)
        title = aliases[0] if aliases else ""
        # 同步写回，供后续 LLM/日志用同一比对标题
        if title and title != (item.get("title") or ""):
            item = dict(item)
            item["_dedupe_title"] = title
        link = item.get("link") or ""
        summary = item.get("summary") or ""
        if link and title:
            sums.setdefault(link, (summary or "")[:1200])
        cands_all = _all_cands()

        # 1) 规则快路径：对任一对照稿直接 same_event
        fast_hit = None
        for nt in aliases or [title]:
            for ot, ol in cands_all:
                if rule_fast_same_event(ot, nt, sums.get(ol, ""), summary):
                    # 优先更早发稿的对照
                    if fast_hit is None:
                        fast_hit = (ot, ol)
                    else:
                        pub_old = pubs.get(ol) or "9999"
                        pub_cur = pubs.get(fast_hit[1]) or "9999"
                        if pub_old < pub_cur:
                            fast_hit = (ot, ol)
        if fast_hit:
            dup = dict(item)
            dup["dedup_of_title"] = fast_hit[0]
            dup["dedup_of_link"] = fast_hit[1]
            dropped.append(dup)
            print(
                f"[去重] 规则同事件，保留先发「{fast_hit[0][:28]}」，去掉「{title[:28]}」",
                flush=True,
            )
            continue

        # 2) 召回 Top-K → 交 LLM（无候选则直接保留）
        recalled_best: Dict[str, Tuple[str, str, float, str]] = {}
        rec_floor = min(_RECALL_SIM, float(threshold)) if threshold else _RECALL_SIM
        for nt in aliases or [title]:
            for gt, gl, sc, hint in recall_relation_candidates(
                nt,
                summary,
                cands_all,
                candidate_summaries=sums,
                limit=_LLM_TOPK,
                recall_sim=rec_floor,
            ):
                prev = recalled_best.get(gl)
                if prev is None or sc > prev[2]:
                    recalled_best[gl] = (gt, gl, sc, hint)
        recalled = sorted(recalled_best.values(), key=lambda x: -x[2])[:_LLM_TOPK]
        if not recalled:
            _keep(item)
            continue

        if title and link:
            _remember_titles(pending_local, item)
        llm_queue.append(
            {
                "item": item,
                "candidates": [
                    {
                        "title": gt,
                        "link": gl,
                        "score": sc,
                        "hint": hint,
                    }
                    for gt, gl, sc, hint in recalled
                ],
            }
        )

    group_verdicts: Dict[str, Dict[str, str]] = {}
    if llm_queue and do_llm:
        try:
            from story_dedup_llm import resolve_relation_groups

            groups = []
            for g in llm_queue:
                it = g["item"]
                gid = it.get("link") or str(id(it))
                cands_payload = []
                for c in g.get("candidates") or []:
                    pl = c.get("link") or ""
                    cands_payload.append(
                        {
                            "id": pl,
                            "link": pl,
                            "title": c.get("title") or "",
                            "summary": (sums.get(pl) or "")[:280],
                            "published": (pubs.get(pl) or "")[:19],
                            "hint": c.get("hint") or "maybe_same",
                            "score": c.get("score"),
                        }
                    )
                groups.append(
                    {
                        "id": gid,
                        "new_title": " / ".join(item_compare_titles(it))
                        or (it.get("title") or ""),
                        "new_summary": (it.get("summary") or "")[:280],
                        "new_published": (it.get("published_str") or "")[:19],
                        "candidates": cands_payload,
                    }
                )
            group_verdicts = resolve_relation_groups(groups)
        except Exception as e:
            print(f"[去重] LLM 关系判定失败，疑似对按独立事件保留: {e}", flush=True)

    llm_queue.sort(key=lambda g: item_publish_sort_key(g.get("item") or {}))

    for g in llm_queue:
        it = dict(g["item"])
        title = _dedupe_title(it) or (it.get("title") or "")
        aliases = item_compare_titles(it) or [title]
        link = it.get("link") or ""
        key = link or str(id(g["item"]))
        cands = list(g.get("candidates") or [])
        by_link = {str(c.get("link") or ""): c for c in cands}

        info = group_verdicts.get(key) or {}
        verdict = (info.get("verdict") or "").strip().lower()
        matched_id = (info.get("matched_id") or "").strip()
        reason = (info.get("reason") or "").strip()

        # LLM 关闭或失灵：不对灰区误杀；仅当唯一高相似候选且规则 classify 为 same_event
        if not verdict:
            if not do_llm and cands:
                top = cands[0]
                mt, ml = top.get("title") or "", top.get("link") or ""
                if any(
                    rule_fast_same_event(
                        mt, nt, sums.get(ml, ""), it.get("summary") or ""
                    )
                    for nt in aliases
                ):
                    verdict, matched_id = "same_event", ml
                else:
                    verdict = "distinct"
            else:
                verdict = "distinct"

        mt = (by_link.get(matched_id) or {}).get("title") or ""
        ml = matched_id
        if verdict in ("same_event", "followup") and not ml and cands:
            # 模型漏填 matched_id → 用最高分候选兜底
            top = cands[0]
            mt, ml = top.get("title") or "", top.get("link") or ""

        parent_sum = (sums.get(ml) or "")[:1200]
        new_sum = it.get("summary") or ""
        conflict_all = bool(aliases) and all(
            entities_conflict(nt, mt, new_sum, parent_sum) for nt in aliases
        )
        if verdict in ("same_event", "followup") and conflict_all:
            print(
                f"[去重] 专名冲突，否决 {verdict}：「{title[:28]}」≠「{mt[:28]}」",
                flush=True,
            )
            verdict = "distinct"

        # 硬闸：近同题转载即使模型说跟进也并成同事件；无实质进展不得跟进
        if verdict == "followup" and ml:
            has_delta = any(
                substantive_followup_delta(nt, mt, new_sum, parent_sum)
                for nt in aliases
            )
            near_dup = any(
                near_duplicate_titles(nt, mt, new_sum, parent_sum) for nt in aliases
            ) or same_cve_story(title, mt, new_sum, parent_sum)
            if near_dup or not has_delta:
                print(
                    f"[去重] 近同题/无实质进展，否决跟进改同事件：「{title[:28]}」≈「{mt[:28]}」",
                    flush=True,
                )
                verdict = "same_event"

        if verdict == "followup" and not (ml and (mt or "").strip()):
            print(
                f"[去重] 跟进缺少原事件，按独立稿保留：「{title[:28]}」",
                flush=True,
            )
            verdict = "distinct"

        if verdict == "same_event" and ml:
            it["dedup_of_title"] = mt
            it["dedup_of_link"] = ml
            dropped.append(it)
            print(
                f"[去重] LLM同事件，保留先发「{mt[:28]}」，去掉「{title[:28]}」"
                + (f"（{reason}）" if reason else ""),
                flush=True,
            )
            continue
        if verdict == "followup" and ml:
            it["is_followup"] = True
            it["_followup_of_title"] = mt
            it["_followup_of_link"] = ml
            if reason:
                it["_followup_reason"] = reason
            _keep(it)
            print(
                f"[去重] LLM跟进：「{title[:28]}」←「{mt[:28]}」"
                + (f"（{reason}）" if reason else ""),
                flush=True,
            )
            continue
        _keep(it)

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
            if rule_fast_same_event(
                primary.get("title") or "",
                title,
                primary.get("summary") or "",
                summary,
            ) or classify_pair(
                primary.get("title") or "",
                title,
                primary.get("summary") or "",
                summary,
                threshold=threshold,
            ) == "same_event":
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
    将跟进稿挂到父事件：召回 Top-K + LLM 终裁（与推送去重同一套）。
    返回 [{"parent_title","parent_link","parent_category","updates":[...]}, ...]
    """
    marked = []
    pending: List[dict] = []

    pool_titles: List[Tuple[str, str]] = []
    pool_sums: Dict[str, str] = {}
    pool_pubs: Dict[str, str] = {}
    for p in parent_pool:
        t, lk = p.get("title") or "", p.get("link") or ""
        if t and lk:
            pool_titles.append((t, lk))
            pool_sums[lk] = (p.get("summary") or "")[:1200]
            if p.get("published_str"):
                pool_pubs[lk] = str(p.get("published_str") or "")[:19]

    for a in day_articles:
        aa = dict(a)
        if aa.get("is_followup") and aa.get("_followup_of_link"):
            marked.append(aa)
            continue
        title = aa.get("title") or ""
        summary = aa.get("summary") or ""
        link = aa.get("link") or ""
        # 排除自身
        cands = [(t, lk) for t, lk in pool_titles if lk != link]
        recalled = recall_relation_candidates(
            title,
            summary,
            cands,
            candidate_summaries=pool_sums,
            limit=_LLM_TOPK,
            recall_sim=min(_RECALL_SIM, float(threshold) - 0.1)
            if threshold
            else _RECALL_SIM,
        )
        if not recalled:
            continue
        pending.append({"item": aa, "candidates": recalled})

    if pending:
        try:
            from story_dedup_llm import resolve_relation_groups

            groups = []
            for row in pending:
                it = row["item"]
                gid = it.get("link") or str(id(it))
                cands_payload = []
                for gt, gl, sc, hint in row["candidates"]:
                    cands_payload.append(
                        {
                            "id": gl,
                            "link": gl,
                            "title": gt,
                            "summary": (pool_sums.get(gl) or "")[:280],
                            "published": (pool_pubs.get(gl) or "")[:19],
                            "hint": hint or ("maybe_same" if sc >= 0.82 else "gray"),
                            "score": sc,
                        }
                    )
                groups.append(
                    {
                        "id": gid,
                        "new_title": " / ".join(item_compare_titles(it))
                        or (it.get("title") or ""),
                        "new_summary": (it.get("summary") or "")[:280],
                        "new_published": (it.get("published_str") or "")[:19],
                        "candidates": cands_payload,
                    }
                )
            verdicts = resolve_relation_groups(groups)
            for row in pending:
                it = row["item"]
                key = it.get("link") or str(id(it))
                info = verdicts.get(key) or {}
                if (info.get("verdict") or "").strip().lower() != "followup":
                    continue
                mid = (info.get("matched_id") or "").strip()
                if not mid:
                    # 兜底最高分候选
                    mid = row["candidates"][0][1]
                parent = next((p for p in parent_pool if (p.get("link") or "") == mid), None)
                pt = (parent or {}).get("title") or next(
                    (t for t, lk in row["candidates"] if lk == mid),
                    "",
                )
                parent_sum = (parent or {}).get("summary") or pool_sums.get(mid, "")
                if entities_conflict(
                    it.get("title") or "",
                    pt,
                    it.get("summary") or "",
                    parent_sum,
                ):
                    print(
                        f"[日报跟进] 专名冲突，跳过误挂：「{(it.get('title') or '')[:28]}」"
                        f"≠「{pt[:28]}」",
                        flush=True,
                    )
                    continue
                # 近同题且无实质进展 → 转载不是跟进
                if (not substantive_followup_delta(
                    it.get("title") or "",
                    pt,
                    it.get("summary") or "",
                    parent_sum,
                )) and near_duplicate_titles(
                    it.get("title") or "",
                    pt,
                    it.get("summary") or "",
                    parent_sum,
                ):
                    print(
                        f"[日报跟进] 近同题，跳过误跟进：「{(it.get('title') or '')[:28]}」"
                        f"≈「{pt[:28]}」",
                        flush=True,
                    )
                    continue
                it["is_followup"] = True
                it["_followup_of_title"] = pt
                it["_followup_of_link"] = mid
                if info.get("reason"):
                    it["_followup_reason"] = info.get("reason")
                marked.append(it)
        except Exception as e:
            print(f"[日报跟进] LLM 确认失败，跳过挂靠: {e}", flush=True)

    groups_out: Dict[str, dict] = {}
    for a in marked:
        pl = a.get("_followup_of_link") or ""
        pt = a.get("_followup_of_title") or ""
        key = pl or pt
        if not key:
            continue
        if key not in groups_out:
            parent = next(
                (p for p in parent_pool if (p.get("link") or "") == pl),
                None,
            )
            groups_out[key] = {
                "parent_title": (parent or {}).get("title") or pt,
                "parent_link": pl,
                "parent_category": (parent or {}).get("category") or "",
                "updates": [],
            }
        groups_out[key]["updates"].append(a)
    return list(groups_out.values())
