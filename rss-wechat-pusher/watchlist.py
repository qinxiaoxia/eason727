"""
重点关注赛道（业务口径）：

  - 香港 / 内地 · 金融（银行、保险、证券、支付等）
  - 香港马会 / 赛马会
  - 博彩 / 福彩 / 体彩

命中后：软推送四类仍发企微；日报要点优先置顶。

环境变量：
  WATCHLIST_FILTER=0          — 关闭抬升
  WATCHLIST_EXTRA_KEYWORDS    — 逗号分隔追加词（字面匹配）
"""
from __future__ import annotations

import os
import re
from typing import List, Sequence, Tuple


def _env_flag_off(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in ("0", "false", "no", "off")


def watchlist_enabled() -> bool:
    return not _env_flag_off("WATCHLIST_FILTER")


# 地域（港 / 内地）
_GEO = re.compile(
    r"(?i)("
    r"香港|港股|港交所|HKMA|金管局|私隐署|PCPD|"
    r"\bHK\b|\bHong\s*Kong\b|"
    r"内地|中国大陆|国内|中国(?:银行|人保|人寿|平安|工商|建设|农业|交通|邮储)|"
    r"银保监|国家金融监督管理|证监会|人民银行|央行"
    r")"
)

# 金融 / 类金融主体
_FINANCE = re.compile(
    r"(?i)("
    r"银行|城商行|农商行|信用社|证券|券商|期货|基金|保险|寿险|财险|再保险|"
    r"信托|银联|网联|支付|清算|信用卡|网银|消费金融|小贷|互联网金融|"
    r"支付宝|微信支付|数字人民币|金融科技|港交所|上交所|深交所|"
    r"宏利|Manulife|汇丰|HSBC|渣打|恒生|中银香港|东亚银行|"
    r"\bbank\b|insurer?|insurance|securities|broker|fintech|payment"
    r")"
)

# 马会 / 博彩 / 彩票（可不叠地域）
_GAMING = re.compile(
    r"(?i)("
    r"马会|赛马会|香港赛马|HKJC|Jockey\s*Club|"
    r"博彩|赌场|赌厅|彩票|福利彩票|福彩|体育彩票|体彩|"
    r"casino|lottery|gambling|wagering"
    r")"
)

# 与安全相关（避免纯业务新闻误抬）
_SECURITY = re.compile(
    r"(?i)("
    r"安全|攻击|入侵|泄露|外泄|勒索|漏洞|黑客|钓鱼|威胁|防护|应对|举措|"
    r"breach|ransomware|hack|cyber|malware|phish|incident|attack|"
    r"未授权|非法访问|停运|瘫痪|中断"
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

    if _GAMING.search(blob) and _SECURITY.search(blob):
        return True, "马会/博彩/彩票+安全"

    if _GEO.search(blob) and _FINANCE.search(blob) and _SECURITY.search(blob):
        return True, "港/内地金融+安全"

    # 金融实体名已含港资行/宏利等，有安全词即可（不强制再写「香港」）
    if re.search(
        r"(?i)("
        r"宏利|Manulife|汇丰|HSBC|渣打|恒生|中银香港|东亚银行|HKJC|赛马会|"
        r"现代卡|Hyundai\s*Card|台湾人寿|慕尼黑再保险|Munich\s*Re"
        r")",
        blob,
    ) and _SECURITY.search(blob):
        return True, "重点机构+安全"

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
