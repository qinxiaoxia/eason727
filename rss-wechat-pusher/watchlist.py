"""
重点关注赛道（业务口径，领导强关注 → 必须进企微，不只进日报）：

  - 全球各大银行 / 保险 / 证券 / 支付等金融·类金融 + 网安（事件或举措）
  - 全球博彩 / 赌场 / 马会 / 彩票 + 网安（事件或举措）
  - 港/内地金融仍覆盖（兼容旧口径）

命中后：软推送四类仍发企微；日报要点优先置顶。

环境变量：
  WATCHLIST_FILTER=0          — 关闭抬升
  WATCHLIST_EXTRA_KEYWORDS    — 逗号分隔追加词（字面匹配）
  WATCHLIST_GLOBAL=0          — 关闭「全球银行」口径，仅保留港/内地+具名机构（一般不用）
"""
from __future__ import annotations

import os
import re
from typing import List, Sequence, Tuple


def _env_flag_off(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in ("0", "false", "no", "off")


def watchlist_enabled() -> bool:
    return not _env_flag_off("WATCHLIST_FILTER")


def _global_bank_mode() -> bool:
    """默认开：全球银行/博彩；=0 时退回偏港/内地。"""
    return not _env_flag_off("WATCHLIST_GLOBAL")


# 地域（港 / 内地）— 兼容旧规则
_GEO = re.compile(
    r"(?i)("
    r"香港|港股|港交所|HKMA|金管局|私隐署|PCPD|"
    r"\bHK\b|\bHong\s*Kong\b|"
    r"内地|中国大陆|国内|中国(?:银行|人保|人寿|平安|工商|建设|农业|交通|邮储)|"
    r"银保监|国家金融监督管理|证监会|人民银行|央行"
    r")"
)

# 金融 / 类金融主体（全球）
_FINANCE = re.compile(
    r"(?i)("
    r"银行|城商行|农商行|信用社|证券|券商|期货|基金|保险|寿险|财险|再保险|"
    r"信托|银联|网联|支付|清算|信用卡|网银|消费金融|小贷|互联网金融|"
    r"支付宝|微信支付|数字人民币|金融科技|港交所|上交所|深交所|"
    r"宏利|Manulife|汇丰|HSBC|渣打|恒生|中银香港|东亚银行|"
    r"\bbank\b|\bbanks\b|banking|insurer?|insurance|reinsurance|"
    r"securities|broker(?:age)?|fintech|payment|payments|clearing|"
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
    r"Soci[eé]t[eé]\s*G[eé]n[eé]rale|Santander|ING\b|Rabobank|"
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
    返回 (是否命中重点赛道, 原因)。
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

    # 1) 全球博彩 / 马会 / 彩票 + 安全（事件或举措）
    if _GAMING.search(blob):
        return True, "全球博彩/马会/彩票+安全"

    # 2) 具名金融机构 + 安全
    if _NAMED_FINANCE.search(blob):
        return True, "具名金融机构+安全"

    # 3) 全球模式：金融类主体 + 安全（不强制港/内地）
    if _global_bank_mode() and _FINANCE.search(blob):
        return True, "全球金融·类金融+安全"

    # 4) 兼容：港/内地 + 金融 + 安全
    if _GEO.search(blob) and _FINANCE.search(blob):
        return True, "港/内地金融+安全"

    return False, "未命中"


def is_watchlist_hit(title: str, summary: str = "") -> bool:
    ok, _ = watchlist_match(title, summary)
    return ok


def partition_watchlist(
    items: Sequence[dict],
) -> Tuple[List[dict], List[dict]]:
    """命中重点 / 其余。"""
    hit: List[dict] = []
    rest: List[dict] = []
    for it in items:
        if is_watchlist_hit(it.get("title") or "", it.get("summary") or ""):
            hit.append(it)
        else:
            rest.append(it)
    return hit, rest
