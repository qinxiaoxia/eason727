"""
软推送门槛：以下类别默认「入库 + 进每日 PDF」，企微日常不推。

  - 网安新闻资讯
  - 网安赛事资讯
  - AI行业资讯
  - AI与信息安全技术
  - 其他资讯

企微例外（宁缺毋滥）：
  A. 重点赛道：银行/金融/交易/博彩/港马会（watchlist）
  B. 全球政府部门网安相关
  C. 常用开发栈 / 办公套件 / 中间件 / 系统相关资讯
  D. （仅 AI 两类）划时代重大 AI
  E. （仅赛事）全国/国际顶级赛

环境变量：
  SOFT_CATEGORY_FILTER=0     — 关闭（四类照常推企微）
  SOFT_PUSH_LLM=0            — 关闭例外的模型终裁
  SOFT_PUSH_EXTRA_KEYWORDS   — 逗号分隔，追加放行关键词
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Sequence, Tuple

from common_stack import hits_common_stack, hits_government_cyber
from watchlist import watchlist_match

DIGEST_ONLY_CATEGORIES = frozenset(
    {
        "网安新闻资讯",
        "网安赛事资讯",
        "AI行业资讯",
        "AI与信息安全技术",
        # 「其他」默认不进企微，避免分类失败/边角稿直接推送
        "其他资讯",
    }
)

# 划时代 / 重大 AI（仅 AI 两类）
_MAJOR_AI: Tuple[str, ...] = (
    r"划时代",
    r"里程碑",
    r"重大突破",
    r"颠覆性",
    r"史无前例",
    r"\bAGI\b",
    r"通用人工智能",
    r"世界模型",
    r"GPT[\s\-]?5",
    r"Claude\s*[4-9]",
    r"Gemini\s*(?:Ultra|2(?:\.\d+)?)",
    r"\bSora\b",
    r"OpenAI\s*(?:正式)?(?:发布|宣布)",
    r"重大\s*AI\s*(?:安全)?(?:事件|事故|风险)",
    r"AI\s*(?:安全)?(?:重大|国家级).{0,12}(?:标准|法规|治理)",
)

_NATIONAL_CONTEST: Tuple[str, ...] = (
    r"全国(?:性)?(?:网络安全)?(?:大赛|竞赛|锦标赛|联赛)",
    r"国赛",
    r"国际(?:顶级)?(?:网络安全)?(?:大赛|竞赛|锦标赛)",
    r"DEF\s*CON",
    r"Black\s*Hat",
    r"HITCON",
    r"Pwn2Own",
    r"网鼎杯",
    r"强网杯",
    r"护网杯",
    r"中国网络安全(?:竞赛|大赛|锦标赛)",
    r"国家级.{0,8}(?:赛事|竞赛|大赛)",
)


def _env_flag_off(name: str) -> bool:
    return (os.getenv(name) or "").strip().lower() in ("0", "false", "no", "off")


def soft_category_filter_enabled() -> bool:
    return not _env_flag_off("SOFT_CATEGORY_FILTER")


def soft_push_llm_enabled() -> bool:
    return (os.getenv("SOFT_PUSH_LLM", "1") or "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _extra_patterns() -> List[re.Pattern]:
    raw = (os.getenv("SOFT_PUSH_EXTRA_KEYWORDS") or "").strip()
    if not raw:
        return []
    out = []
    for part in raw.split(","):
        p = part.strip()
        if not p:
            continue
        try:
            out.append(re.compile(re.escape(p), re.I))
        except re.error:
            continue
    return out


_AI_RE = [re.compile(p, re.I) for p in _MAJOR_AI]
_CONTEST_RE = [re.compile(p, re.I) for p in _NATIONAL_CONTEST]


def should_push_soft_category_rule(
    category: str, title: str, summary: str = ""
) -> Tuple[bool, str]:
    """仅规则 + 重点赛道（不含 LLM）。"""
    cat = (category or "").strip()
    if cat not in DIGEST_ONLY_CATEGORIES:
        return True, "非软推送类"
    if not soft_category_filter_enabled():
        return True, "过滤关闭"

    blob = f"{title or ''}\n{summary or ''}"
    try:
        from classifier import is_campus_competition

        if is_campus_competition(title or "", summary or ""):
            return False, "校园/大学生赛事不推"
    except Exception:
        pass
    for pat in _extra_patterns():
        if pat.search(blob):
            return True, f"命中额外关键词: {pat.pattern}"

    wl_ok, wl_reason = watchlist_match(title or "", summary or "")
    if wl_ok:
        return True, f"重点赛道: {wl_reason}"

    gov_ok, gov_hit = hits_government_cyber(title or "", summary or "")
    if gov_ok:
        return True, f"政府部门网安: {gov_hit}"

    stack_ok, stack_hit = hits_common_stack(title or "", summary or "")
    if stack_ok:
        return True, f"常用栈/办公/中间件: {stack_hit}"

    if cat in ("AI行业资讯", "AI与信息安全技术"):
        for pat in _AI_RE:
            if pat.search(blob):
                return True, f"重大AI/划时代: {pat.pattern}"
        return False, "非重点赛道/官方/常用栈/重大AI→仅日报"

    if cat == "网安赛事资讯":
        for pat in _CONTEST_RE:
            if pat.search(blob):
                return True, f"全国/顶级赛事: {pat.pattern}"
        return False, "非全国/顶级赛事→仅日报"

    # 网安新闻资讯：只认赛道 / 官方 / 常用栈
    return False, "日常资讯→仅日报"


def should_push_soft_category(category: str, title: str, summary: str = "") -> Tuple[bool, str]:
    return should_push_soft_category_rule(category, title, summary)


def soft_exception_llm_batch(items: Sequence[dict]) -> Dict[str, str]:
    """
    规则未放行的软类稿：模型终裁是否仍例外推企微。
    网安新闻：银行/金融/交易/博彩/马会、全球政府部门、常用栈/办公/中间件。
    """
    if not soft_push_llm_enabled() or not items:
        return {}
    from llm_gate import batch_gate, row_truthy

    payload = []
    for it in items:
        lk = (it.get("link") or "").strip() or str(id(it))
        cat = (it.get("category") or "").strip()
        payload.append(
            {
                "id": lk,
                "title": it.get("title") or "",
                "summary": (it.get("summary") or "")[:220],
                "extra": f"分类={cat}",
            }
        )
    system = (
        "你是单位网安值班编辑，判断「默认只进日报」的稿是否例外推企业微信。"
        "只输出 JSON 数组，不要 markdown。\n"
        '每项: {"id":"...","push":true/false,"lane":"金融交易博彩|政府部门|常用栈|重大AI|顶级赛事|否","reason":"一句中文"}\n'
        "【push=true】仅当满足其一：\n"
        "  - 银行/金融/证券/支付/交易清算，或博彩/马会/彩票相关网安；\n"
        "  - 各国政府官方部门网安政策、通报、实害；\n"
        "  - 超级常用的开发栈、办公套件、中间件/操作系统（如 M365/Windows/Exchange/"
        "Spring/Nginx/MySQL/AD/VPN 厂商等）相关安全资讯；\n"
        "  - （仅当分类为 AI*）划时代重大 AI 产业或安全事件；\n"
        "  - （仅当分类为网安赛事）全国/国际顶级赛。\n"
        "【push=false】必须降级：高校/大学生/校园相关赛事；游戏/书店/医疗影像等普通企业站库、执法捣毁勒索基础设施、"
        "间谍软件产业链八卦、一般意见文、小众 App/插件、与上述赛道无关的日常资讯。\n"
        "雀巢等零售品牌若明确影响收银/交易可 true（交易口径）；纯娱乐/消费泄密 false。\n"
        "拿不准 → push=false。"
    )
    rows = batch_gate(
        system=system,
        items=payload,
        user_prefix="请判定是否例外推企微：",
    )
    out: Dict[str, str] = {}
    for it in payload:
        rid = it["id"]
        row = rows.get(rid)
        if row_truthy(row, "push"):
            lane = str((row or {}).get("lane") or "").strip() or "例外"
            reason = str((row or {}).get("reason") or "").strip()[:60]
            out[rid] = f"LLM例外:{lane}" + (f"/{reason}" if reason else "")
    if out:
        print(f"[软推送] LLM 例外放行 {len(out)}/{len(payload)} 条", flush=True)
    return out


def filter_timed_items_for_soft_categories(
    items: Sequence[dict],
) -> Tuple[List[dict], List[dict]]:
    """
    keep = 发企微；skip = 四类日常稿，记 digest_only 进 PDF。
    规则未抬升 → ①重点赛道 LLM ②软例外 LLM。
    """
    keep: List[dict] = []
    skip: List[dict] = []
    try:
        from classifier import should_block_campus_contest
    except Exception:
        should_block_campus_contest = None  # type: ignore
    for it in items:
        cat = it.get("category") or ""
        title = it.get("title") or ""
        summary = it.get("summary") or ""
        if should_block_campus_contest and should_block_campus_contest(title, summary, cat):
            skip.append({**it, "_soft_skip_reason": "校园/大学生赛事不推"})
            print(f"[软推送] 校园/大学生赛事不推: {title[:48]}", flush=True)
            continue
        if cat not in DIGEST_ONLY_CATEGORIES:
            keep.append(it)
            continue
        ok, reason = should_push_soft_category_rule(
            cat, it.get("title") or "", it.get("summary") or ""
        )
        if ok:
            keep.append(it)
        else:
            skip.append({**it, "_soft_skip_reason": reason})

    if not skip:
        return keep, skip

    try:
        from watchlist import watchlist_llm_p0_batch

        boosted = watchlist_llm_p0_batch(skip)
    except Exception as e:
        print(f"[软推送] 重点赛道 LLM 判定失败: {e}", flush=True)
        boosted = {}
    if boosted:
        still_skip: List[dict] = []
        for it in skip:
            lk = (it.get("link") or "").strip() or str(id(it))
            campus_blocked = (it.get("_soft_skip_reason") or "") == "校园/大学生赛事不推"
            if (not campus_blocked) and lk in boosted:
                keep.append({**it, "_soft_skip_reason": "", "_watchlist_reason": boosted[lk]})
                print(
                    f"[软推送] LLM第一优先级抬升企微: {(it.get('title') or '')[:48]}",
                    flush=True,
                )
            else:
                still_skip.append(it)
        skip = still_skip

    if skip and soft_push_llm_enabled():
        try:
            exc = soft_exception_llm_batch(skip)
        except Exception as e:
            print(f"[软推送] 例外 LLM 判定失败: {e}", flush=True)
            exc = {}
        if exc:
            still2: List[dict] = []
            for it in skip:
                lk = (it.get("link") or "").strip() or str(id(it))
                campus_blocked = (it.get("_soft_skip_reason") or "") == "校园/大学生赛事不推"
                if (not campus_blocked) and lk in exc:
                    keep.append({**it, "_soft_skip_reason": "", "_soft_llm": exc[lk]})
                    print(
                        f"[软推送] LLM例外抬升企微: {(it.get('title') or '')[:48]}",
                        flush=True,
                    )
                else:
                    still2.append(it)
            skip = still2
    return keep, skip
