"""
重点关注赛道（业务口径，领导强关注 → 必须进企微，不只进日报）：

  - 全球各大银行 / 保险 / 证券 / 支付等金融·类金融 + 网安（事件或举措）【第一优先级，模型可抬升】
  - 全球博彩 / 赌场 / 马会 / 彩票 + 网安（事件或举措）【第一优先级，模型可抬升】
  - 交易/零售/品牌侧支付与交易损失类网安实害（如商超、消费品牌遭勒索影响交易）
  - 港/内地金融仍覆盖（兼容旧口径）

命中后：软推送四类仍发企微；日报「重点关注（金融 / 交易 / 马会 / 博彩福彩）」置顶。

环境变量：
  WATCHLIST_FILTER=0          — 关闭抬升
  WATCHLIST_EXTRA_KEYWORDS    — 逗号分隔追加词（字面匹配）
  WATCHLIST_GLOBAL=0          — 关闭「全球银行」规则口径
  WATCHLIST_LLM=0             — 关闭模型判定全球银行/博彩（默认开）
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Optional, Sequence, Tuple


def _env_flag_off(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in ("0", "false", "no", "off")


def watchlist_enabled() -> bool:
    return not _env_flag_off("WATCHLIST_FILTER")


def _global_bank_mode() -> bool:
    """默认开：全球银行/博彩；=0 时退回偏港/内地。"""
    return not _env_flag_off("WATCHLIST_GLOBAL")


def watchlist_llm_enabled() -> bool:
    return not _env_flag_off("WATCHLIST_LLM")


# 地域（港 / 内地）— 兼容旧规则
_GEO = re.compile(
    r"(?i)("
    r"香港|港股|港交所|HKMA|金管局|私隐署|PCPD|"
    r"\bHK\b|\bHong\s*Kong\b|"
    r"内地|中国大陆|国内|中国(?:银行|人保|人寿|平安|工商|建设|农业|交通|邮储)|"
    r"银保监|国家金融监督管理|证监会|人民银行|央行"
    r")"
)

# 金融 / 类金融主体（全球）— 勿用孤立 payment（勒索「索要 payment」易误伤）
_FINANCE = re.compile(
    r"(?i)("
    r"银行|城商行|农商行|信用社|证券|券商|期货|基金|保险|寿险|财险|再保险|"
    r"信托|银联|网联|清算|信用卡|网银|消费金融|小贷|互联网金融|"
    r"支付宝|微信支付|数字人民币|金融科技|港交所|上交所|深交所|"
    r"宏利|Manulife|汇丰|HSBC|渣打|恒生|中银香港|东亚银行|"
    r"\bbank\b|\bbanks\b|banking|insurer?|insurance|reinsurance|"
    r"securities|broker(?:age)?|fintech|"
    r"(?:payment|payments)\s+(?:firm|provider|processor|network|gateway|company|institution)|"
    r"(?:支付|清算)(?:机构|公司|平台|系统)|"
    r"credit\s*union|lender|mortgage"
    r")"
)

# 具名全球金融机构（有安全词即可，不强制地域）
_NAMED_FINANCE = re.compile(
    r"(?i)("
    r"宏利|Manulife|汇丰|HSBC|渣打|StanChart|恒生|中银香港|东亚银行|"
    r"工商银行|建设银行|农业银行|中国银行|交通银行|邮储|招商银行|平安银行|"
    r"JP\s*Morgan|JPMorgan|Jamie\s*Dimon|Goldman\s*Sachs|Morgan\s*Stanley|"
    r"Bank\s*of\s*America|\bCiti\b|Citigroup|Citibank|Wells\s*Fargo|"
    r"Barclays|Deutsche\s*Bank|UBS|Credit\s*Suisse|BNP\s*Paribas|"
    r"Soci[eé]t[eé]\s*G[eé]n[eé]rale|Santander|\bING\b|Rabobank|"
    r"Standard\s*Chartered|DBS|OCBC|UOB|MUFG|Mizuho|SMBC|Nomura|"
    r"NatWest|Lloyds|RBS|Scotiabank|TD\s*Bank|RBC|BMO|"
    r"现代卡|Hyundai\s*Card|台湾人寿|慕尼黑再保险|Munich\s*Re|"
    r"Allianz|AIG|AXA|Prudential|MetLife|Swiss\s*Re|Lloyd'?s|"
    r"Visa|Mastercard|American\s*Express|\bAmex\b|PayPal|Stripe|"
    r"银联|UnionPay|Swift\b|CHIPS|FedNow"
    r")"
)

# 马会 / 博彩 / 彩票 / 全球博彩业
_GAMING = re.compile(
    r"(?i)("
    r"马会|赛马会|香港赛马|HKJC|Jockey\s*Club|"
    r"博彩|赌场|赌厅|赌业|博彩业|彩票|福利彩票|福彩|体育彩票|体彩|"
    r"casino|casinos|gambling|gaming\s*(?:operator|company|group|industry)|"
    r"wagering|sportsbook|sport\s*bet|iGaming|igaming|online\s*betting|"
    r"lottery|lotteries|bookmaker|betting\s*(?:firm|company|operator)|"
    r"MGM|Las\s*Vegas\s*Sands|\bSands\b|Wynn|Crown\s*Resorts|Gentling?|"
    r"Melco|SJM|银河|金沙|永利|新濠|美高梅|威尼斯人|"
    r"Flutter|FanDuel|DraftKings|Bet365|William\s*Hill|Paddy\s*Power|"
    r"Entain|Tabcorp|Hong\s*Kong\s*Jockey"
    r")"
)

# 交易 / 零售 / 品牌：交易中断、支付收银、客户交易数据（领导口径含「交易」）
_TRANSACTION = re.compile(
    r"(?i)("
    r"交易系统|交易中断|支付系统|收银|POS\b|电商支付|在线支付|"
    r"零售|商超|超市|便利店|连锁|品牌门店|供应链.{0,12}(?:支付|交易|订单)|"
    r"Nestl[eé]|雀巢|Woolworths?|沃尔玛|Walmart|Target\b|Costco|"
    r"Home\s*Depot|Carrefour|Aldi|Tesco|Aeon|永旺|全家|7[\s\-]?Eleven|"
    r"DoorDash|Uber\s*Eats|美团|饿了么|"
    r"customer\s*(?:payment|order|checkout)|point[\s\-]?of[\s\-]?sale|"
    r"checkout\s*(?:system|outage)|payment\s*(?:outage|disruption)"
    r")"
)

# 网安相关：事件 + 防护举措（领导也要看措施）
_SECURITY = re.compile(
    r"(?i)("
    r"安全|网安|信息安全|网络安全|攻击|入侵|泄露|外泄|勒索|漏洞|黑客|钓鱼|威胁|"
    r"防护|防御|应对|举措|措施|加固|整改|应急|通报|预警|合规|监管|"
    r"安全投入|安全建设|安全体系|安全运营|安全策略|零信任|等保|"
    r"breach|ransomware|hack(?:ed|ing)?|cyber|malware|phish|incident|attack|"
    r"vulnerabilit|exploit|threat|defense|defence|hardening|mitigation|"
    r"control(?:s)?|SOC\b|CISO|zero[\s-]?trust|cybersecurity|"
    r"未授权|非法访问|停运|瘫痪|中断|停服|数据外泄|客户数据"
    r")"
)

# 弱信号：规则未命中时，仍值得交给模型做「全球银行/博彩」判定
_P0_LLM_HINT = re.compile(
    r"(?i)("
    r"银行|bank|banking|保险|insurer?|insurance|证券|券商|fintech|"
    r"博彩|赌场|马会|彩票|casino|gambling|lottery|jockey|"
    r"sportsbook|iGaming|lender|mortgage|汇丰|HSBC|渣打|PayPal|Visa|Mastercard"
    r")"
)


def _extra_patterns() -> List[re.Pattern]:
    raw = (os.getenv("WATCHLIST_EXTRA_KEYWORDS") or "").strip()
    if not raw:
        return []
    out: List[re.Pattern] = []
    for part in raw.split(","):
        p = part.strip()
        if not p:
            continue
        try:
            out.append(re.compile(re.escape(p), re.I))
        except re.error:
            continue
    return out


def watchlist_match(title: str, summary: str = "") -> Tuple[bool, str]:
    """
    返回 (是否命中重点赛道, 原因)。仅规则；模型抬升见 watchlist_llm_p0_batch。
    """
    if not watchlist_enabled():
        return False, "关闭"
    blob = f"{title or ''}\n{summary or ''}"[:3000]
    if not blob.strip():
        return False, "空"

    for pat in _extra_patterns():
        if pat.search(blob):
            return True, f"额外关键词:{pat.pattern}"

    has_sec = bool(_SECURITY.search(blob))
    if not has_sec:
        return False, "无安全相关词"

    # 1) 全球博彩 / 马会 / 彩票 + 安全（事件或举措）— 第一优先级
    if _GAMING.search(blob):
        return True, "全球博彩/马会/彩票+安全"

    # 2) 具名金融机构 + 安全 — 第一优先级
    if _NAMED_FINANCE.search(blob):
        return True, "具名金融机构+安全"

    # 3) 全球模式：金融类主体 + 安全
    if _global_bank_mode() and _FINANCE.search(blob):
        return True, "全球金融·类金融+安全"

    # 4) 交易/零售/品牌侧支付与交易损失
    if _TRANSACTION.search(blob):
        return True, "交易/零售支付实害+安全"

    # 5) 兼容：港/内地 + 金融 + 安全
    if _GEO.search(blob) and _FINANCE.search(blob):
        return True, "港/内地金融+安全"

    return False, "未命中"


def is_watchlist_hit(title: str, summary: str = "") -> bool:
    ok, _ = watchlist_match(title, summary)
    return ok


def needs_llm_p0_check(title: str, summary: str = "") -> bool:
    """规则未命中、但有银行/博彩弱信号 → 交给模型。"""
    if not watchlist_enabled() or not watchlist_llm_enabled():
        return False
    if is_watchlist_hit(title, summary):
        return False
    blob = f"{title or ''}\n{summary or ''}"[:2000]
    if not _SECURITY.search(blob):
        return False
    return bool(_P0_LLM_HINT.search(blob))


def watchlist_llm_p0_batch(
    items: Sequence[dict],
) -> Dict[str, str]:
    """
    模型判定全球银行/博彩是否第一优先级。
    items: [{link, title, summary}, ...]
    返回 {link: reason} 仅含应抬升者。
    """
    if not watchlist_llm_enabled() or not items:
        return {}
    from llm_utils import call_llm_with_fallback, get_llm_providers

    if not get_llm_providers():
        return {}

    # 只送有弱信号且规则未命中的
    cands = []
    for it in items:
        title = it.get("title") or ""
        summary = it.get("summary") or ""
        link = (it.get("link") or "").strip() or str(id(it))
        if needs_llm_p0_check(title, summary):
            cands.append(
                {
                    "id": link,
                    "title": title[:140],
                    "summary": (summary or "")[:220],
                }
            )
    if not cands:
        return {}

    lines = []
    ids = []
    for i, c in enumerate(cands[:20], 1):
        ids.append(c["id"])
        lines.append(
            f"{i}. id={c['id']}\n"
            f"   标题: {c['title']}\n"
            f"   摘要: {c['summary']}"
        )
    system = (
        "你是网安情报编辑。判断每条是否属于领导「第一优先级」重点赛道。"
        "只输出 JSON 数组，不要 markdown。\n"
        '每项: {"id":"...","hit":true/false,"lane":"银行金融|博彩福彩|其他|否","reason":"一句中文"}\n'
        "【hit=true】仅当：全球或区域性的银行/保险/证券/支付机构，或博彩/赌场/马会/彩票的"
        "网安事件或防护举措。\n"
        "【hit=false】零售品牌勒索、通用漏洞、科技公司、与银行博彩无关的交易中断等"
        "（交易/零售由规则另管，此处不要抬成银行）。\n"
        "宁可漏抬，也不要把雀巢/商超/纯 IT 厂商判成银行或博彩。"
    )
    user = "请判定：\n" + "\n".join(lines)
    raw = call_llm_with_fallback(
        [{"role": "user", "content": user}],
        max_tokens=900,
        system=system,
    )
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
        import json

        data = json.loads(text)
    except json.JSONDecodeError:
        return {}
    if not isinstance(data, list):
        return {}
    out: Dict[str, str] = {}
    id_set = set(ids)
    for row in data:
        if not isinstance(row, dict):
            continue
        rid = str(row.get("id") or "").strip()
        if rid not in id_set:
            continue
        hit = row.get("hit")
        if hit is True or str(hit).lower() in ("true", "1", "yes"):
            lane = str(row.get("lane") or "").strip() or "银行/博彩"
            reason = str(row.get("reason") or "").strip()[:80]
            out[rid] = f"LLM第一优先级:{lane}" + (f"/{reason}" if reason else "")
    if out:
        print(f"[重点赛道] LLM 抬升 {len(out)}/{len(ids)} 条（全球银行/博彩）", flush=True)
    return out


def is_watchlist_hit_with_llm(title: str, summary: str = "", link: str = "") -> bool:
    """单条：规则命中或 LLM P0。批量场景请用 watchlist_llm_p0_batch。"""
    if is_watchlist_hit(title, summary):
        return True
    if not needs_llm_p0_check(title, summary):
        return False
    boosted = watchlist_llm_p0_batch(
        [{"link": link or title, "title": title, "summary": summary}]
    )
    key = link or title
    return key in boosted


def partition_watchlist(
    items: Sequence[dict],
) -> Tuple[List[dict], List[dict]]:
    """命中重点 / 其余（含批量 LLM 抬升）。"""
    hit: List[dict] = []
    rest: List[dict] = []
    pending_llm: List[dict] = []
    for it in items:
        if is_watchlist_hit(it.get("title") or "", it.get("summary") or ""):
            hit.append(it)
        elif needs_llm_p0_check(it.get("title") or "", it.get("summary") or ""):
            pending_llm.append(it)
        else:
            rest.append(it)
    if pending_llm:
        boosted = watchlist_llm_p0_batch(pending_llm)
        for it in pending_llm:
            lk = (it.get("link") or "").strip() or str(id(it))
            if lk in boosted:
                it = dict(it)
                it["_watchlist_reason"] = boosted[lk]
                hit.append(it)
            else:
                rest.append(it)
    return hit, rest
