"""
软推送门槛：以下四类默认「入库 + 进每日 PDF」，企微日常不推。

  - 网安新闻资讯
  - 网安赛事资讯
  - AI行业资讯
  - AI与信息安全技术

仅当命中「例外」才发企微（满足其一）：
  A. 国家/部委/央媒等发布的重点新闻
  B. 划时代或重大 AI 事件 / 重大 AI 技术突破
  C. 全国级或国际顶级赛事（校园赛已在噪声层剔除）
  D. 重点赛道（金融 / 交易 / 马会 / 博彩福彩 + 安全），见 watchlist.py
     全球银行/博彩为第一优先级，规则未命中时可由模型抬升

环境变量：
  SOFT_CATEGORY_FILTER=0     — 关闭（四类照常推企微）
  SOFT_PUSH_LLM=0            — 关闭例外的模型终裁（仅规则+重点赛道 LLM）
  SOFT_PUSH_EXTRA_KEYWORDS   — 逗号分隔，追加放行关键词
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Sequence, Tuple

from watchlist import watchlist_match

DIGEST_ONLY_CATEGORIES = frozenset(
    {
        "网安新闻资讯",
        "网安赛事资讯",
        "AI行业资讯",
        "AI与信息安全技术",
    }
)

# 国家发布 / 央媒 / 部委重点
_STATE_OR_OFFICIAL: Tuple[str, ...] = (
    r"新华社",
    r"人民日报",
    r"央视(?:新闻|网)?",
    r"中央广播电视总台",
    r"国务院",
    r"中央网信办",
    r"国家互联网信息办公室",
    r"网信办",
    r"工业和信息化部",
    r"工信部",
    r"公安部",
    r"国家计算机病毒应急处理中心",
    r"CNCERT",
    r"CNVD\s*通报",
    r"国家信息安全",
    r"网络安全周",
    r"全国网络安全宣传周",
    r"部委",
    r"联防联控",
    r"国家级.*发布",
    r"官方通报",
    r"紧急预警",
)

# 划时代 / 重大 AI 事件与技术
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
    r"GPT[\s\-]?4o",
    r"\bo3\b",
    r"\bo1\b",
    r"Claude\s*[4-9]",
    r"Gemini\s*(?:Ultra|2(?:\.\d+)?)",
    r"\bSora\b",
    r"OpenAI\s*(?:正式)?(?:发布|宣布)",
    r"Google\s*(?:正式)?(?:发布|宣布).{0,20}(?:Gemini|模型)",
    r"Meta\s*(?:正式)?(?:发布|开源).{0,20}(?:Llama|模型)",
    r"首个.{0,12}(?:开源)?大模型",
    r"正式发布.{0,16}(?:大模型|基础模型|多模态)",
    r"重大\s*AI\s*(?:安全)?(?:事件|事故|风险)",
    r"AI\s*(?:安全)?(?:重大|国家级).{0,12}(?:标准|法规|治理)",
)

# 全国 / 国际顶级赛事（不含高校校赛）
_NATIONAL_CONTEST: Tuple[str, ...] = (
    r"全国(?:性)?(?:网络安全)?(?:大赛|竞赛|锦标赛|联赛)",
    r"国赛",
    r"国际(?:顶级)?(?:网络安全)?(?:大赛|竞赛|锦标赛)",
    r"世界(?:赛|杯|锦标赛)",
    r"DEF\s*CON",
    r"Black\s*Hat",
    r"HITCON",
    r"Pwn2Own",
    r"CTFTime",
    r"网鼎杯",
    r"强网杯",
    r"护网杯",
    r"中国网络安全(?:竞赛|大赛|锦标赛)",
    r"全国行业赛",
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


def _compile_group(patterns: Sequence[str]) -> List[re.Pattern]:
    return [re.compile(p, re.I) for p in patterns]


_STATE_RE = _compile_group(_STATE_OR_OFFICIAL)
_AI_RE = _compile_group(_MAJOR_AI)
_CONTEST_RE = _compile_group(_NATIONAL_CONTEST)


def should_push_soft_category_rule(
    category: str, title: str, summary: str = ""
) -> Tuple[bool, str]:
    """仅规则 + 重点赛道规则（不含 LLM）。"""
    cat = (category or "").strip()
    if cat not in DIGEST_ONLY_CATEGORIES:
        return True, "非软推送类"
    if not soft_category_filter_enabled():
        return True, "过滤关闭"

    blob = f"{title or ''}\n{summary or ''}"
    for pat in _extra_patterns():
        if pat.search(blob):
            return True, f"命中额外关键词: {pat.pattern}"

    wl_ok, wl_reason = watchlist_match(title or "", summary or "")
    if wl_ok:
        return True, f"重点赛道: {wl_reason}"

    for pat in _STATE_RE:
        if pat.search(blob):
            return True, f"国家/官方重点: {pat.pattern}"

    if cat in ("AI行业资讯", "AI与信息安全技术", "网安新闻资讯"):
        for pat in _AI_RE:
            if pat.search(blob):
                return True, f"重大AI/划时代: {pat.pattern}"

    if cat == "网安赛事资讯":
        for pat in _CONTEST_RE:
            if pat.search(blob):
                return True, f"全国/顶级赛事: {pat.pattern}"
        return False, "非全国/顶级赛事→仅日报"

    return False, "日常资讯→仅日报"


def should_push_soft_category(category: str, title: str, summary: str = "") -> Tuple[bool, str]:
    """
    对四类软推送分类：返回 (是否发企微, 原因)。
    规则未过时，单条场景不强制调 LLM（批量见 filter_*）。
    """
    return should_push_soft_category_rule(category, title, summary)


def soft_exception_llm_batch(items: Sequence[dict]) -> Dict[str, str]:
    """
    规则未放行的软类稿：模型判定是否国家重点 / 重大AI / 顶级赛事。
    返回 {link: reason}。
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
        "你是网安值班编辑，判断「默认只进日报」的稿件是否应例外推到企业微信。"
        "只输出 JSON 数组，不要 markdown。\n"
        '每项: {"id":"...","push":true/false,"lane":"国家重点|重大AI|顶级赛事|否","reason":"一句中文"}\n'
        "【push=true】仅当：\n"
        "  - 国家/部委/央媒重点网安发布或紧急预警；\n"
        "  - 划时代或重大 AI 产业/安全事件（不是日常产品小更新）；\n"
        "  - 全国级或国际顶级网安赛事（不是校园赛、单位内部赛、颁奖喜报）。\n"
        "【push=false】日常资讯、一般厂商通稿、校赛、招聘培训等。\n"
        "银行/博彩重点赛道不在此判（另有通道）。宁可少推。"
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
    非四类一律 keep。
    规则未抬升 → ①重点赛道 LLM（银行/博彩）②软例外 LLM（国家/AI/赛事）。
    """
    keep: List[dict] = []
    skip: List[dict] = []
    for it in items:
        cat = it.get("category") or ""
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

    # 1) 全球银行/博彩第一优先级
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
            if lk in boosted:
                keep.append({**it, "_soft_skip_reason": "", "_watchlist_reason": boosted[lk]})
                print(
                    f"[软推送] LLM第一优先级抬升企微: {(it.get('title') or '')[:48]}",
                    flush=True,
                )
            else:
                still_skip.append(it)
        skip = still_skip

    # 2) 国家重点 / 重大AI / 顶级赛事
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
                if lk in exc:
                    keep.append({**it, "_soft_skip_reason": "", "_soft_llm": exc[lk]})
                    print(
                        f"[软推送] LLM例外抬升企微: {(it.get('title') or '')[:48]}",
                        flush=True,
                    )
                else:
                    still2.append(it)
            skip = still2
    return keep, skip
