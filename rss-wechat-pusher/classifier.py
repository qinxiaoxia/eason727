"""
文章分类器（共 8 类）

【监管机构预警 | Security Advisory】【漏洞信息 | Vulnerability】【重大安全事件 | Security Incident】
【网安新闻资讯 | Industry News】【网安赛事资讯 | CTF/Competition】【AI行业资讯】【AI与信息安全技术】【其他资讯 | Other】
—— **默认全部由 LLM 分类**；仅当未配置 LLM 或调用失败时，用规则/关键词兜底。

优先级（冲突时）：重大安全事件 > 监管机构预警 > 漏洞信息 > 网安赛事资讯 > AI与信息安全技术 > AI行业资讯 > 网安新闻资讯 > 其他资讯

实时两类仅轮巡；定时档含原四类 + AI 两类。详见 _CLASSIFICATION_CRITERIA。
classify() 返回 (类别, incident_priority)；incident_priority 仅「重大安全事件」为 high/medium/low，其余为 None。
"""
import os
import re
from typing import Optional, Tuple

# 实时推送类别（仅在轮巡 run 中推送，见 main.py _get_run_mode）
REALTIME_CATEGORIES = {"监管机构预警", "重大安全事件"}

# 定时推送类别（9:30 / 12:00 / 15:30 / 17:30 北京汇总推送，不含实时两类）
ALL_CATEGORIES = [
    "监管机构预警",
    "重大安全事件",
    "漏洞信息",
    "网安新闻资讯",
    "网安赛事资讯",
    "AI行业资讯",
    "AI与信息安全技术",
    "其他资讯",
]
TIMED_PUSH_CATEGORIES = {
    "漏洞信息",
    "网安新闻资讯",
    "网安赛事资讯",
    "其他资讯",
    "AI行业资讯",
    "AI与信息安全技术",
}

# 大模型可选分类；长名优先用于解析
LLM_CATEGORIES = [
    "重大安全事件",
    "监管机构预警",
    "漏洞信息",
    "网安赛事资讯",
    "AI与信息安全技术",
    "AI行业资讯",
    "网安新闻资讯",
    "其他资讯",
]

# 监管机构预警：作者子串 + 标题判定（规则优先，不走 LLM）
_NCSC_ALERT_AUTHOR = "国家网络安全通报中心"
_CNCERT_ALERT_AUTHOR = "国家互联网应急中心CNCERT"


def ncsc_regulatory_title(title: str) -> bool:
    """
    国家网络安全通报中心常见预警标题形态（不限「重点防范」）。
    例：重点防范… / 国家通报…恶意网址和IP… / 关于…风险提示…
    """
    t = (title or "").strip()
    if not t:
        return False
    if t.startswith("重点防范"):
        return True
    if t.startswith("国家通报"):
        return True
    if "通报" in t and any(
        k in t for k in ("恶意网址", "恶意地址", "恶意域名", "境外恶意", "恶意IP", "恶意 IP")
    ):
        return True
    if t.startswith("关于") and any(
        k in t for k in ("风险提示", "恶意网址", "恶意地址", "网络安全威胁", "境外恶意")
    ):
        return True
    return False


def cncert_regulatory_title(title: str) -> bool:
    t = (title or "").strip()
    return t.startswith("关于") and "风险提示" in t


def is_regulatory_ioc_alert(author: str, title: str) -> bool:
    """
    宜抓取正文并尝试 IOC 特殊格式推送的监管机构稿件（国家网络安全通报中心）。
    规则命中即尝试提取；无有效 IOC 时 main 会退回基础格式。
    """
    author = (author or "").strip()
    title = (title or "").strip()
    return _NCSC_ALERT_AUTHOR in author and ncsc_regulatory_title(title)


ALERT_RULES = [
    (_NCSC_ALERT_AUTHOR, ncsc_regulatory_title),
    (_CNCERT_ALERT_AUTHOR, cncert_regulatory_title),
]

# ---------- 噪声过滤：规则优先 + 公众号可选 turbo 语义复核 ----------
# exclusion_reason() 返回剔除原因；None 表示保留。监管机构预警规则命中时永不剔除。

_EXCLUDE_PROCUREMENT = re.compile(
    r"(招标|采购公告|公开采购|公开招标|竞争性磋商|询价公告|中标(?:结果)?公告|成交公告|"
    r"政府采购(?:意向)?|采购意向|"
    r"训练咨询(?:服务)?.*招标|攻防对抗.*(?:招标|采购))"
)

_EXCLUDE_COMPETITION_RESULT = re.compile(
    r"(决赛结果|结果公布|获奖名单|光荣榜|"
    r"颁奖仪式|颁奖典礼|"
    r"荣获[^，。]{0,30}(?:一等奖|二等奖|三等奖|特等奖|奖项)|"
    r"(?:一等奖|二等奖|三等奖|特等奖)[^，。]{0,12}(?:荣获|获得)|"
    r"(?:技能竞赛|网信杯|选拔赛|挑战赛|熵密杯).{0,40}(?:一等奖|二等奖|三等奖|获奖|颁奖)|"
    r"CTF(?:竞赛)?项目.*(?:采购|招标|公开采购))"
)

_EXCLUDE_JOB_MARKETING = re.compile(
    r"((?:网络安全|信息安全|渗透|安服).{0,8}岗位.*(?:开放|招聘)|"
    r"(?:诚聘|急聘|招聘启事|诚招|上岗计划|百城上岗))"
)

_EXCLUDE_GENERAL_NEWS = re.compile(
    r"(今日(?:小寒|大寒|立春|雨水|惊蛰|春分|清明|谷雨|立夏|小满|芒种|夏至|小暑|大暑|"
    r"立秋|处暑|白露|秋分|寒露|霜降|立冬|小雪|大雪|冬至)|"
    r"互致贺电|致电祝贺|祝贺.*当选|建交.*周年)"
)

_EXCLUDE_OFF_TOPIC = re.compile(
    r"(中国烟草|边境毒品|传奇人生|隐蔽战线英雄|毒品治理|"
    r"党旗在基层|高高飘扬|冲锋在前|全力救援)"
)

# 赛事语境 + 校园/大学生 → 直接剔除（领导不看高校赛）
# 注意：中文夹英文时 \b 不可靠，CTF/HVV 不用 word boundary
_COMPETITION_CONTEXT = re.compile(
    r"(?i)(ctf|攻防演练|护网|实网攻防|awd|红蓝对抗|安全竞赛|解题赛|赛题|"
    r"write[\s-]?up|技能大赛|极客挑战|强网杯|网鼎杯|hvv|hackathon|competition|contest|"
    r"挑战赛|选拔赛|网络安全赛|信息安全赛|网络安全竞赛|信息安全竞赛|"
    r"网络安全大赛|信息安全大赛|夺旗|解题|校赛|竞赛|锦标赛|"
    r"CISCN|XCTF)"
)
_CAMPUS_CONTEXT = re.compile(
    r"(大学|高校|学院|校园|校赛|校内|大学生|研究生|本科生|本科|专科|高职|中小学|职校|"
    r"院校|学校|师生|在校生|学生团队|学生队伍|学生|校队|院队|研究生院|高校组|学生组|"
    r"university|college|campus|student)"
)

_EXCLUSION_RULES = (
    ("招标采购", _EXCLUDE_PROCUREMENT),
    ("赛事结果/表彰", _EXCLUDE_COMPETITION_RESULT),
    ("招聘营销", _EXCLUDE_JOB_MARKETING),
    ("时政/节日", _EXCLUDE_GENERAL_NEWS),
    ("离题/宣传", _EXCLUDE_OFF_TOPIC),
)


def is_campus_competition(title: str, summary: str = "") -> bool:
    """网安赛事且涉及大学/学校/大学生 → 应屏蔽。"""
    blob = f"{title or ''}\n{summary or ''}"[:2000]
    return bool(_COMPETITION_CONTEXT.search(blob) and _CAMPUS_CONTEXT.search(blob))


def looks_like_competition(title: str, summary: str = "") -> bool:
    blob = f"{title or ''}\n{summary or ''}"[:2000]
    return bool(_COMPETITION_CONTEXT.search(blob))


def campus_contest_llm_enabled() -> bool:
    return (os.getenv("CAMPUS_CONTEST_LLM", "1") or "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def llm_is_campus_contest(title: str, summary: str = "") -> Optional[bool]:
    """
    规则未点名校园，但像赛事时，模型判断是否高校/大学生相关赛。
    True=应屏蔽 / False=不是 / None=未调用或失败（失败时不据此剔除）。
    """
    if not campus_contest_llm_enabled():
        return None
    from llm_gate import batch_gate, row_truthy

    rows = batch_gate(
        system=(
            "你是网安值班编辑。判断稿件是否为「高校/大学生/校园相关的网络安全竞赛或演练」。"
            "只输出 JSON 数组，不要 markdown。\n"
            '每项: {"id":"...","campus":true/false,"reason":"一句中文"}\n'
            "campus=true：参赛或主办主体是大学、学院、大学生、研究生、本科/专科学生、校队、高校组，"
            "或明确面向在校学生的 CTF/夺旗/攻防赛。校名缩写、院系战队也算。\n"
            "campus=false：企业护网、行业演练、国家级/国际职业赛且未突出大学生主体；"
            "或根本不是赛事。\n"
            "拿不准且像高校/学生赛 → true；职业赛或护网拿不准 → false；完全不像赛事 → false。"
        ),
        items=[{"id": "c1", "title": title or "", "summary": (summary or "")[:280]}],
        user_prefix="请判断是否高校/大学生赛事：",
        max_items=1,
        max_tokens=180,
    )
    row = rows.get("c1")
    if not row:
        return None
    return row_truthy(row, "campus")


def should_block_campus_contest(title: str, summary: str = "", category: str = "") -> bool:
    """规则命中或模型兜底：大学生/校园赛事不推、不入库。"""
    if is_campus_competition(title, summary):
        return True
    cat = (category or "").strip()
    if cat != "网安赛事资讯" and not looks_like_competition(title, summary):
        return False
    llm = llm_is_campus_contest(title, summary)
    if llm is True:
        print(f"[分类] LLM剔除校园/大学生赛事: {(title or '')[:40]}", flush=True)
        return True
    return False


# ---------- 重大安全事件：银行/金融/交易/博彩/官方部门 / 超大金额损失 ----------
# 核心金融（含泄露即可）：银行、证券、支付清算、博彩马会、交易系统
_FINANCE_CORE = re.compile(
    r"(?i)("
    r"银行|城商行|信用社|农商行|证券|券商|期货|投行|银保监|证监|央行|人民银行|美联储|ECB|"
    r"支付宝|微信支付|银联|网联|支付机构|第三方支付|清算|交易所|上交所|深交所|港交所|"
    r"彩票|福利彩票|福彩|体育彩票|体彩|博彩|赌场|马会|赛马会|香港赛马|HKJC|Jockey\s*Club|"
    r"消费金融|小额贷款|小贷|融资担保|类金融|互联网金融|信用卡|网银|支付牌照|数字人民币|"
    r"宏利|Manulife|汇丰|HSBC|渣打|恒生|中银香港|东亚银行|现代卡|Hyundai\s*Card|"
    r"证券交易|股票交易|外汇交易|支付系统|收银系统|交易系统|ATM|swift\b|"
    r"\bbank\b|securities|broker(?:age)?|lottery|casino|gambling|fintech|"
    r"stock\s+exchange|nasdaq|nyse|payment\s+(?:processor|provider|system)|"
    r"point[\s-]of[\s-]sale|\bPOS\b"
    r")"
)
# 保险/基金/信托：须勒索/业务中断等，纯客户信息泄露不算重大
_FINANCE_SOFT = re.compile(
    r"(?i)("
    r"保险|寿险|再保险|财险|信托|基金|理财|保险公司|保险协会|"
    r"insurer?|insurance|annuity|pension\s+fund|munich\s*re|台湾人寿|athene\b"
    r")"
)
_GOVERNMENT_ENTITY = re.compile(
    r"(?i)("
    r"国务院|中央政府|联邦政府|国家机关|政府部门|政府机构|部委|内阁|"
    r"外交部|国防部|财政部|法务部|司法部|内政部|公安部|安全部|网信办|工信部|发改委|"
    r"央行|中央银行|税务局|海关|移民局|社保|社会保障|专利局|商标局|"
    r"白宫|国会|五角大楼|克里姆林宫|欧盟委员会|欧州议会|"
    r"ministry|department\s+of\s+(?:state|defense|justice|treasury|homeland|energy|commerce)|"
    r"\b(?:NASA|NSA|CIA|FBI|IRS|SSA|USPTO|DHS|DoD|DoJ|DoE)\b|"
    r"white\s+house|federal\s+(?:agency|government)|government\s+agency|"
    r"社会安全署|社会保障局|航天局|能源部|专利商标"
    r")"
)
_CYBER_HARM = re.compile(
    r"(?i)(遭攻击|遭受.{0,8}攻击|网络攻击|被入侵|入侵|勒索|瘫痪|泄露|外泄|脱库|被盗|攻陷|停摆|中断|"
    r"breach|ransomware|hacked|compromised|data\s+leak|cyber\s+attack|ddos|"
    r"未授权访问|unauthorized\s+access)"
)
_OPERATIONAL_HARM = re.compile(
    r"(?i)("
    r"勒索|瘫痪|停摆|停服|中断|无法访问|业务中断|暂停交易|暂停服务|停止交易|"
    r"收银.{0,8}(停|中断|无法)|支付.{0,8}(停|中断|失败)|"
    r"ransomware|outage|shut\s*down|offline|suspended\s+(?:trading|payments?|services?)"
    r")"
)
# 仅「特别重大」金额/国家级长时间瘫痪；人数级站库 alone 不够
_MEGA_SCALE = re.compile(
    r"(?i)("
    r"(?:超级|特大|史无前例).{0,16}(瘫痪|中断|损失)|"
    r"(?:大规模|大面积).{0,12}(瘫痪|中断|停摆)|"
    r"损失.{0,16}(?:数)?[亿]|(?:上)?亿(?:元|美元|欧元).{0,12}(损失|赎金|赔付|被盗)|"
    r"(?:数)?千万(?:元|美元|欧元).{0,12}(损失|赎金|赔付)|"
    r"\$\s*\d+(?:\.\d+)?\s*(?:billion|million).{0,12}(loss|ransom|stolen)|"
    r"critical\s+infrastructure.{0,24}(outage|shutdown|paralyz|ransomware)|"
    r"(?:电网|供水|核电|民航|空管).{0,16}(瘫痪|停摆|大规模中断)|"
    r"nationwide\s+(?:outage|shutdown)"
    r")"
)
# 兼容旧引用：任意金融相关主体（含保险等软金融）
_FINANCIAL_ENTITY = re.compile(
    r"(?i)("
    r"银行|城商行|信用社|农商行|证券|券商|期货|基金|保险|寿险|再保险|信托|银保监|证监|央行|人民银行|"
    r"支付宝|微信支付|银联|网联|支付机构|第三方支付|清算|交易所|上交所|深交所|港交所|"
    r"彩票|福利彩票|福彩|体育彩票|体彩|博彩|赌场|马会|赛马会|香港赛马|"
    r"消费金融|小额贷款|小贷|融资担保|类金融|互联网金融|"
    r"信用卡|网银|理财|投行|支付牌照|数字人民币|金融科技|"
    r"宏利|Manulife|汇丰|HSBC|渣打|恒生|中银香港|东亚银行|HKJC|Jockey\s*Club|"
    r"现代卡|Hyundai\s*Card|台湾人寿|慕尼黑再保险|Munich\s*Re|athene\b|"
    r"\bbank\b|securities|broker(?:age)?|insurer?|insurance|lottery|casino|gambling|fintech|"
    r"stock\s+exchange|nasdaq|nyse|payment\s+(?:processor|provider)|swift\b"
    r")"
)


def _major_blob(title: str, summary: str = "") -> str:
    return f"{title or ''}\n{summary or ''}"[:2400]


def is_financial_cyber_incident(title: str, summary: str = "") -> bool:
    """
    银行/支付/证券/博彩等核心金融 + 网安实害；
    保险/基金等仅在勒索或业务中断时算（纯客户信息泄露不算）。
    """
    blob = _major_blob(title, summary)
    if not _CYBER_HARM.search(blob):
        return False
    if _FINANCE_CORE.search(blob):
        return True
    if _FINANCE_SOFT.search(blob) and _OPERATIONAL_HARM.search(blob):
        return True
    return False


def looks_like_advisory_or_roundup(title: str, summary: str = "") -> bool:
    """
    官方警示/提醒/普法/总结综述：不是单一突发受害事件。
    例：国家安全部警示全球网络安全事件频发、《网络安全法》解读、
    「多家银行遭袭凸显金融系统漏洞」、「Put Banks on Alert」。
    """
    t = (title or "").strip()
    blob = _major_blob(title, summary)
    if re.search(r"(警示|提醒|提示公众|敲响警钟|防范指南)", t):
        # 标题本身是受害通报时不拦：如「某部委系统遭攻击，官方提醒修复」仍可能是事件
        if not re.search(r"(遭攻击|被入侵|遭勒索|数据泄露|信息外泄|确认泄露)", t):
            return True
    if re.search(r"(事件频发|接连发生|接连遭|周报|速览|盘点|汇总近期|多起重大)", t):
        return True
    # 总结/趋势/复盘：金融相关也不算重大
    if re.search(
        r"(凸显|综述|总结|回顾|地图|再成焦点|题材梳理|汇总|"
        r"多起.{0,20}(攻击|网攻|事件|损失)|"
        r"多家.{0,16}(银行|金融机构|支付).{0,12}(遭|被|受).{0,16}(凸显|暴露|漏洞|挑战|风险)|"
        r"风险与加固|加固建议|防护建议)",
        t,
    ):
        return True
    if re.search(
        r"(?i)("
        r"put .{0,48} on alert|\bon alert as\b|"
        r"highlight(?:s|ed)? the growing|"
        r"raise(?:s|d)? risks for|"
        r"accelerat(?:e|es|ing) threats|"
        r"threats against financial|"
        r"\broundup\b|\brecap\b|\bweekly wrap\b"
        r")",
        t,
    ):
        return True
    if re.search(
        r"(公众号发文|发文称|发文指出).{0,48}(警示|提醒|网络安全无小事|敲响警钟)",
        blob,
    ):
        return True
    if re.search(r"网络安全法", blob) and re.search(
        r"(法治|施行|修改|解读|屏障|普法)", blob
    ):
        return True
    if re.search(r"(文章汇总|这些案例表明|近期多起.{0,12}凸显)", blob):
        return True
    if re.search(
        r"(?i)(these incidents aren.?t isolated|a wider wave of attacks|"
        r"together,? these incidents show)",
        blob,
    ):
        return True
    return False


def is_government_cyber_incident(title: str, summary: str = "") -> bool:
    """各国政府官方部门/机关 + 已确认网安实害（含未授权访问、泄露、攻击）。"""
    blob = _major_blob(title, summary)
    if looks_like_advisory_or_roundup(title, summary):
        return False
    if not (_GOVERNMENT_ENTITY.search(blob) and _CYBER_HARM.search(blob)):
        return False
    # 排除「黑客宣称/声称」无官方确认的弱口径
    if re.search(r"(黑客宣称|黑客声称|自称|据称.{0,8}攻破|声称波及|数据声称)", blob):
        if not re.search(r"(官方确认|已确认|证实|承认遭|证实遭)", blob):
            return False
    # 仅「攻击期间切断连接」类防护响应、未写明失陷/泄露 → 不算重大
    if re.search(r"(切断|中断|断开).{0,16}(连接|接入|网络|系统)", blob) and not re.search(
        r"(泄露|外泄|被盗|遭勒索|确认失陷|未授权访问|数据被|入侵成功|瘫痪)", blob
    ):
        return False
    return True


def is_mega_scale_incident(title: str, summary: str = "") -> bool:
    """特别重大：超大金额损失或关键基础设施长时间瘫痪（人数级站库不够）。"""
    blob = _major_blob(title, summary)
    if not _MEGA_SCALE.search(blob):
        return False
    return bool(
        _CYBER_HARM.search(blob)
        or re.search(r"(已确认|官方确认|证实|遭|被黑|停服)", blob, re.I)
    )


def qualifies_as_major_incident(title: str, summary: str = "") -> bool:
    """
    业务口径（规则粗筛）：重大安全事件只保留——
    ① 银行 / 金融核心 / 交易支付 / 博彩马会 网安实害；
    ② 各国官方部门网安实害；
    ③ 超大金额损失或关键设施长时间瘫痪（特别重大）。
    规则通过后由 LLM 终裁可否降级；规则未过一律降级（不再用模型抬升）。
    """
    blob = _major_blob(title, summary)
    # 官方警示/提醒/普法/旧闻综述 → 不是正在发生的受害事件
    if looks_like_advisory_or_roundup(title, summary):
        return False
    # 执法捣毁勒索基础设施、行业动态 → 非受害主体事件
    if re.search(
        r"(捣毁|摧毁|查获|收缴).{0,24}(勒索|服务器|域名|基础设施)|"
        r"(takedown|dismantl|seize[sd]?|disrupt).{0,40}(ransomware|akira|server|infrastructure)",
        blob,
        re.I,
    ):
        return False
    if is_financial_cyber_incident(title, summary):
        return True
    if is_government_cyber_incident(title, summary):
        return True
    if is_mega_scale_incident(title, summary):
        return True
    return False


def major_incident_llm_enabled() -> bool:
    return (os.getenv("MAJOR_INCIDENT_LLM", "1") or "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def llm_qualify_major_incident(title: str, summary: str = "") -> Optional[bool]:
    """
    规则已认定重大后，模型终裁是否仍属重大（只降不抬）。
    返回 True=保持重大 / False=应降级 / None=调用失败（失败时保留规则结果）。
    """
    if not major_incident_llm_enabled():
        return None
    from llm_gate import batch_gate, row_truthy

    rows = batch_gate(
        system=(
            "你是单位分管领导的网安参谋，对「重大安全事件」做终裁，宁缺毋滥。"
            "只输出 JSON 数组，不要 markdown。\n"
            '每项: {"id":"...","major":true/false,"priority":"high|medium|low","reason":"一句中文"}\n'
            "【major=true】须已确认网安实害，且严格满足其一：\n"
            "  A. 银行、证券、支付清算、交易系统，或博彩/马会/彩票相关实害；\n"
            "  B. 各国政府官方部门/部委/联邦机构**自身**遭入侵、泄露或业务中断；\n"
            "  C. 特别重大：明确超大金额损失（约亿级/数千万美元赎金等）"
            "或国家级关键基础设施长时间瘫痪。\n"
            "【major=false】下列必须降级：\n"
            "  - 零售/电商/品牌/酒店/预订/旅游等普通企业个人信息泄露（不论人数）；\n"
            "  - 保险协会、寿险/年金公司等「仅客户信息泄露、无勒索无业务中断」；\n"
            "  - 黑客宣称接管工控/电站等、无实质损失或官方未证实；\n"
            "  - 执法捣毁勒索团伙服务器/域名等行动报道（非受害主体事件）；\n"
            "  - 「数据声称波及」「黑客声称」类弱口径政府稿；\n"
            "  - 官方警示/提醒/普法/《网络安全法》解读/旧闻综述"
            "（如「国家安全部警示全球网络安全事件频发」），即使举例提到攻击、泄露、金融；\n"
            "  - 总结/综述/趋势分析/多家案例复盘：即使涉及银行金融，也不是单一突发受害事件"
            "（如「AI加速攻击、多家银行遭袭凸显金融系统漏洞」「Banks on Alert」）；\n"
            "  - 纯漏洞通告、传闻、演练、日常网安新闻、加固建议。\n"
            "交易零售品牌收银大面积停摆可 true（归交易口径）；时装电商暂停网站≠金融交易。\n"
            "拿不准 → major=false。"
        ),
        items=[
            {
                "id": "m1",
                "title": title or "",
                "summary": (summary or "")[:280],
            }
        ],
        user_prefix="请终裁是否保持重大安全事件：",
        max_items=1,
        max_tokens=220,
    )
    row = rows.get("m1")
    if not row:
        return None
    return row_truthy(row, "major")


_RESEARCH_NOT_VULN = re.compile(
    r"(?i)("
    r"side[\s-]?channel|侧信道|fingerprint|指纹识别|researchers?|学术|论文|arxiv|"
    r"隔离研究|browser tabs?|标签页|GPUScope|command queue|"
    r"proof[\s-]?of[\s-]?concept study|我们提出|研究人员"
    r")"
)
_VULN_ADVISORY_SIGNAL = re.compile(
    r"(?i)("
    r"CVE-\d{4}-\d{4,8}|CNVD-\d{4,}-\d+|CNNVD-\d{4,}-\d+|CVSS|"
    r"安全公告|安全通告|受影响版本|影响版本|补丁|hotfix|security\s+advisor|"
    r"security\s+update|security\s+patch"
    r")"
)


def _looks_like_research_not_vuln(blob: str) -> bool:
    return bool(_RESEARCH_NOT_VULN.search(blob or ""))


def vuln_classify_llm_enabled() -> bool:
    return (os.getenv("VULN_CLASSIFY_LLM", "1") or "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def llm_qualify_vulnerability(title: str, summary: str = "") -> Optional[bool]:
    """
    已标成漏洞信息后，模型终裁是否仍属漏洞通告（只降不抬）。
    True=保持 / False=应降为网安新闻 / None=失败则保留规则结果。
    """
    if not vuln_classify_llm_enabled():
        return None
    from llm_gate import batch_gate, row_truthy

    rows = batch_gate(
        system=(
            "你是网安值班编辑，终裁一篇稿是否属于「漏洞信息」。只输出 JSON 数组，不要 markdown。\n"
            '每项: {"id":"...","vuln":true/false,"reason":"一句中文"}\n'
            "vuln=true：主体是具体产品/组件的漏洞通告，具备 CVE/CNVD/CNNVD、CVSS、"
            "受影响版本、补丁或厂商安全公告之一。\n"
            "vuln=false：学术研究、侧信道、指纹识别、浏览器隔离、攻防论文、技术科普，"
            "或只是泛泛说 vulnerability/attack，但没有具体编号、版本或厂商通告。\n"
            "拿不准 → vuln=false。"
        ),
        items=[{"id": "v1", "title": title or "", "summary": (summary or "")[:280]}],
        user_prefix="请终裁是否保持漏洞信息：",
        max_items=1,
        max_tokens=180,
    )
    row = rows.get("v1")
    if not row:
        return None
    return row_truthy(row, "vuln")


def demote_non_qualifying_vuln(cat: str, title: str, summary: str = "") -> str:
    """漏洞信息：无通告信号的研究稿先规则降级，再由模型终裁（只降不抬）。"""
    if cat != "漏洞信息":
        return cat
    blob = f"{title or ''}\n{summary or ''}"[:2400]
    if _looks_like_research_not_vuln(blob) and not _VULN_ADVISORY_SIGNAL.search(blob):
        print(f"[分类] 研究/侧信道稿不标漏洞: {(title or '')[:40]}", flush=True)
        return "网安新闻资讯"
    llm = llm_qualify_vulnerability(title, summary)
    if llm is False:
        print(f"[分类] LLM终裁降级漏洞信息: {(title or '')[:40]}", flush=True)
        return "网安新闻资讯"
    return cat


def demote_non_qualifying_major(
    cat: str, title: str, summary: str = "", pri: Optional[str] = None
) -> Tuple[str, Optional[str]]:
    """规则粗筛不过 → 降为网安新闻；规则过了 → LLM 可终裁降级（只降不抬）。"""
    if cat != "重大安全事件":
        return cat, None
    if looks_like_advisory_or_roundup(title, summary) or not qualifies_as_major_incident(
        title, summary
    ):
        print(f"[分类] 非重大口径，降为网安新闻: {(title or '')[:40]}", flush=True)
        return "网安新闻资讯", None
    llm = llm_qualify_major_incident(title, summary)
    if llm is False:
        print(f"[分类] LLM终裁降级重大事件: {(title or '')[:40]}", flush=True)
        return "网安新闻资讯", None
    keep = pri if pri in ("high", "medium", "low") else major_incident_priority(title, summary)
    return cat, keep

_LLM_NOISE_REVIEW_SYSTEM = """你是网络安全与 AI 资讯频道的稿件筛选编辑。频道只推送与「网络安全 / 信息安全 / 人工智能（技术及产业）」相关、且对值班人员有信息价值的稿件。

【应保留】标题/摘要可归入以下任一类，或与之直接相关：
1. 监管机构预警（通报中心/CNCERT 风险提示、恶意 IOC 等）
2. 漏洞信息（CVE、补丁、安全公告、CVSS）
3. 重大安全事件（已确认实害的攻击、泄露、勒索等）
4. 网安新闻资讯（威胁动态、政策解读、行业新闻、攻防技术报道）
5. 网安赛事资讯（CTF/HVV/护网/竞赛报名、赛题、技术 writeup、赛事活动报道——不是采购/颁奖喜报）
6. AI行业资讯、AI与信息安全技术（大模型/AIGC/Agent 产业动态，或 AI 与安全交叉）
7. 其他资讯：仍须在网安/AI/数据安全/隐私合规/威胁情报语境内；不能是无关杂闻

【应剔除】与上述无关或仅有「安全」字样但实质不是情报，例如：
政府采购/招标/采购意向；赛事获奖表彰、颁奖仪式、单位喜报；招聘/培训招生/上岗营销；时政贺电、节气问候；党建宣传、人物传记、社会民生、公安救援宣传等非技术稿。

仅输出一行：保留 —— 或 —— 剔除|原因（5字内中文，如招标采购、颁奖表彰、离题宣传）"""


def _noise_llm_review_enabled(source_type: str) -> bool:
    flag = os.getenv("NOISE_LLM_REVIEW", "").strip().lower()
    if flag in ("0", "false", "no", "off"):
        return False
    if flag in ("1", "true", "yes", "on", "all"):
        return True
    try:
        from config import NOISE_LLM_REVIEW
        if NOISE_LLM_REVIEW is False:
            return False
        if NOISE_LLM_REVIEW is True:
            return True
    except ImportError:
        pass
    # 默认：仅公众号源做语义复核（噪声主要从此处混入）
    return (source_type or "").strip().lower() == "wewe_rss"


def _parse_llm_noise_response(content: str) -> Optional[str]:
    if not content:
        return None
    line = content.strip().split("\n")[0].strip()
    if line.startswith("保留"):
        return None
    if line.startswith("剔除"):
        if "|" in line:
            return line.split("|", 1)[1].strip()[:32] or "LLM噪声"
        return "LLM噪声"
    if "剔除" in line[:12]:
        return "LLM噪声"
    return None


def _llm_exclusion_reason(author: str, title: str, summary: str) -> Optional[str]:
    from llm_utils import call_llm_with_fallback, get_llm_providers

    if not get_llm_providers():
        return None
    text = f"作者：{author or '未知'}\n标题：{title}\n摘要：{(summary or '')[:400]}"
    raw = call_llm_with_fallback(
        [{"role": "user", "content": text}],
        max_tokens=32,
        system=_LLM_NOISE_REVIEW_SYSTEM,
        purpose="default",
    )
    reason = _parse_llm_noise_response(raw or "")
    if reason:
        print(f"[LLM] 噪声复核剔除: {reason} | {title[:40]}", flush=True)
    return reason


def exclusion_reason(
    author: str,
    title: str,
    summary: str = "",
    source_type: str = "",
    llm_review: Optional[bool] = None,
) -> Optional[str]:
    """
    判断是否应剔除。顺序：监管预警保留 → 规则 →（可选）turbo 语义复核。
    llm_review=None 时按配置/来源类型决定；公众号默认开启语义复核。
    """
    title = (title or "").strip()
    if not title:
        return None
    st = (source_type or "wewe_rss").strip().lower()
    if classify_by_rules(author, title, st):
        return None
    blob = f"{title}\n{summary or ''}"[:2000]
    for label, pattern in _EXCLUSION_RULES:
        if pattern.search(blob):
            return label
    if is_campus_competition(title, summary):
        return "校园赛事"
    # 规则没写出「大学/学生」，但像赛事 → 模型兜底（全源，不只公众号）
    if looks_like_competition(title, summary) and llm_is_campus_contest(title, summary) is True:
        print(f"[分类] LLM剔除校园/大学生赛事: {title[:40]}", flush=True)
        return "校园赛事"
    do_llm = _noise_llm_review_enabled(st) if llm_review is None else llm_review
    if do_llm:
        return _llm_exclusion_reason(author, title, summary)
    return None

# LLM 输出英文标签 → 中文类名（用于解析；不含 other，避免匹配 another 等）
_EN_LABEL_TO_CN = (
    ("security advisory", "监管机构预警"),
    ("security incident", "重大安全事件"),
    ("ai & information security", "AI与信息安全技术"),
    ("ai and information security", "AI与信息安全技术"),
    ("ai infosec", "AI与信息安全技术"),
    ("ai industry news", "AI行业资讯"),
    ("ai industry", "AI行业资讯"),
    ("vulnerability", "漏洞信息"),
    ("industry news", "网安新闻资讯"),
    ("ctf/competition", "网安赛事资讯"),
    ("competition", "网安赛事资讯"),
    ("ctf", "网安赛事资讯"),
)


# ---------- AI 两类：关键词兜底（无 LLM 时）----------

_AI_INDUSTRY_TIER1 = re.compile(
    r"(发布|上线|开源|公测|商用|突破|SOTA|超越|替代|暂停|下线|封禁|"
    r"监管|立法|合规|禁令|指南|行政令|白宫|国会|网信办|发改委|欧盟|"
    r"\blaunch\b|\brelease\b|open[\s-]?source|general\s+availability|\bGA\b|"
    r"breakthrough|benchmark|\bSOTA\b|deprecate|\bban\b|"
    r"regulation|legislation|compliance|executive\s+order|white\s+house|\bEU\b|\bFTC\b)",
    re.I,
)

_AI_INDUSTRY_TIER2 = re.compile(
    r"(GPT-?5|GPT-?4|Claude|Gemini|Llama|多模态|大模型|基座模型|Scaling\s*Law|AGI|"
    r"Agent|智能体|Copilot|\bRAG\b|具身智能|自动驾驶|AIGC|文生图|视频生成|"
    r"算力|芯片|英伟达|\bH100\b|ASIC|数据中心|液冷|云计算)",
    re.I,
)

_AI_INDUSTRY_INTERFERE = re.compile(
    r"(赋能|重塑|颠覆|机遇|挑战|沙龙|峰会|圆满落幕|干货满满|诚邀|报名|白皮书下载|"
    r"入门|教程|十分钟看懂|小白必看|是什么|有哪些|(?<!年度)盘点|"
    r"回顾|总结|展望|"
    r"融资|IPO|上市|并购|收购|独角兽|投资|估值|财报|营收|亏损|裁员|重组|"
    r"\bfunding\b|\bIPO\b|\bM&A\b|\bacquisition\b|\bunicorn\b|\bvaluation\b|\brevenue\b|\blayoff\b)",
    re.I,
)

_AI_AUTHORITY = re.compile(
    r"(人民日报|新华社|新华网|央视新闻|人民网|澎湃新闻|财新|第一财经|经济观察报|"
    r"36氪|钛媒体|品玩|机器之心|量子位|InfoQ|华尔街见闻|中国新闻网|光明日报|"
    r"经济参考报|中国日报|欧盟委员会|白宫|美国国会|"
    r"TechCrunch|Reuters|Bloomberg|The\s+Verge|Ars\s+Technica|MIT\s+Technology\s+Review|"
    r"Wall\s+Street\s+Journal|\bWSJ\b|Financial\s+Times|\bFT\b|"
    r"The\s+Information|Wired|Nature|Science\b)",
    re.I,
)


def _ai_industry_interfere_dominant(blob: str) -> bool:
    """干扰词密集且缺少一级触发 → 不作为 AI 行业资讯兜底。"""
    if _AI_INDUSTRY_TIER1.search(blob):
        return False
    hits = len(_AI_INDUSTRY_INTERFERE.findall(blob))
    return hits >= 3


def _classify_ai_industry_keywords(author: str, blob: str) -> bool:
    """
    【AI行业资讯】兜底：须至少一级触发词 + 权威媒体/机构来源线索；
    若全文主要由干扰词构成且无一级触发，不命中。
    """
    if _ai_industry_interfere_dominant(blob):
        return False
    if not _AI_INDUSTRY_TIER1.search(blob):
        return False
    head = f"{author or ''}\n{blob}"[:2400]
    if not _AI_AUTHORITY.search(head):
        return False
    return True


_AI_TECH_MARK = re.compile(
    r"(GPT|Claude|Gemini|Llama|\bLLM\b|大模型|多模态|生成式|AIGC|Agent|智能体|"
    r"\bRAG\b|Copilot|基座模型|Scaling|AGI|文生图|视频生成|Sora|OpenAI|Anthropic|"
    r"DeepSeek|通义|文心|豆包|向量数据库|embedding|Transformers|"
    r"提示词|Prompt\s*Injection|Jailbreak|越狱|对抗样本|Deepfake|深伪|"
    r"语音克隆|人脸伪造|数据投毒|Model\s*Stealing|Model\s*Extraction|"
    r"Membership\s*Inference|后门攻击|RLHF|幻觉|对齐|宪法AI|Guardrails|水印|"
    r"OWASP.*LLM|CVE-\d{4}-\d{4,8}.*\b(LLM|GPT|model|AI)\b)",
    re.I,
)

_SEC_MARK = re.compile(
    r"(安全|信息安全|网络安全|攻击|漏洞|威胁|恶意|勒索|钓鱼|入侵|渗透|红队|"
    r"后门|泄露|隐私|合规|GDPR|CCPA|病毒|木马|杀毒|攻防|"
    r"malware|ransomware|phishing|breach|vulnerability|exploit|"
    r"Threat\s*Detection|Anomaly\s*Detection|SOAR|\bSOC\b|\bXDR\b|"
    r"Fuzzing|供应链安全|态势感知|代码审计)",
    re.I,
)

_AI_SEC_ANCHOR = re.compile(
    r"(生成恶意代码|编写病毒|绕过杀毒|制作钓鱼邮件|深伪|Deepfake|语音克隆|人脸伪造|验证码破解|"
    r"提示词注入|Prompt\s*Injection|越狱攻击|\bJailbreak\b|数据投毒|Data\s*Poisoning|"
    r"对抗样本|Adversarial|模型窃取|Model\s*Stealing|Model\s*Extraction|成员推断|Membership\s*Inference|"
    r"后门攻击|威胁检测|异常行为分析|\bSOAR\b|自动化响应|\bSOC\b|\bXDR\b|态势感知|"
    r"AI辅助代码审计|漏洞挖掘|模糊测试|供应链安全扫描|"
    r"红队|Red\s*Teaming|渗透测试|幻觉.*利用|RLHF攻击|梯度泄露|模型反演|Model\s*Inversion|"
    r"对齐|RLHF|宪法AI|Constitutional\s*AI|水印|Watermarking|护栏|Guardrails|RAG安全|向量数据库泄露|"
    r"隐私计算|联邦学习安全|差分隐私|数据脱敏|"
    r"DEFCON\s+AI|AI\s+Village|Black\s+Hat|RSA\s+Conference|OWASP\s+Top\s*10\s+for\s+LLM|"
    r"WormGPT|FraudGPT|Palo\s+Alto|CrowdStrike|Mandiant)",
    re.I,
)

_AI_SEC_EXCLUDE = re.compile(
    r"(SQL注入|XSS(跨站)?|跨站脚本|\bDDoS\b|防火墙配置|VPN漏洞)(?!.{0,80}(GPT|LLM|大模型|生成式|AI|模型|智能体))",
    re.I,
)

_AI_ENTERTAIN = re.compile(
    r"(AI画画|AI绘画|AI写小说|换脸娱乐|AI换脸(?!.{0,40}(隐私|泄露|诈骗|安全)))",
    re.I,
)


def _classify_ai_security_keywords(blob: str, low: str) -> bool:
    """【AI与信息安全技术】：须 AI 与安全的直接交集，排除纯传统安全或纯娱乐。"""
    if _AI_ENTERTAIN.search(blob) and not _SEC_MARK.search(blob):
        return False
    if _AI_SEC_EXCLUDE.search(blob) and not _AI_TECH_MARK.search(blob):
        return False
    if _AI_SEC_ANCHOR.search(blob):
        return True
    if _AI_TECH_MARK.search(blob) and _SEC_MARK.search(blob):
        return True
    return False


def _blob_excludes_confirmed_major_incident(blob: str) -> bool:
    """
    排除：未遂、纯潜在风险、各类演练/演习、仅预警/理论分析、未证实传闻等。
    与「已发生且已确认 + 实质影响」标准对齐；若为 True，则关键词层不判「重大安全事件」。
    """
    if any(
        x in blob
        for x in (
            "未遂",
            "未遂攻击",
            "攻击未遂",
            "潜在风险",
            "或然风险",
            "理论分析",
            "理论漏洞",
            "漏洞理论",
            "应急演练",
            "桌面演练",
            "模拟攻击",
            "勒索演练",
            "钓鱼演练",
            "开展演练",
            "组织演练",
            "演练活动",
            "演练圆满",
            "演习圆满",
            "演习活动",
            "红蓝对抗演练",
            "护网演练",
            "仅预警",
            "发布预警",
            "安全预警",
            "风险预警",
            "事件频发",
            "接连发生",
        )
    ):
        return True
    if looks_like_advisory_or_roundup(blob, ""):
        return True
    if "演练" in blob or "演习" in blob:
        return True
    return False


def _blob_suggests_unconfirmed_or_rumor(blob: str) -> bool:
    """未证实、网传口径 → 关键词层不抬升到「重大安全事件」（交给 LLM 或归资讯）。"""
    low = blob.lower()
    if re.search(
        r"(未经证实|尚无法证实|有待核实|待证实|网传|传闻|传言|rumou?r|unconfirmed|alleged(ly)?\s+)",
        blob,
        re.I,
    ):
        return True
    if re.search(r"声称.{0,12}(入侵|泄露|攻击).{0,16}(未|尚|待)", blob):
        return True
    if "claimed responsibility" in low and "unconfirmed" in low:
        return True
    return False


def _blob_looks_like_industry_news_not_incident(blob: str, low: str) -> bool:
    """
    明显是行业新闻/分析/科普/厂商建议/综述，不宜用关键词判「重大安全事件」。
    （边界案例交给 LLM。）
    """
    if re.search(
        r"(职场观察|观察[：:]|行业观察|趋势分析|市场分析|深度解读|专访|综述|"
        r"安全简报|简报第|国际版\s*\(|译\)|newsletter|briefing|international edition|"
        r"安全动态\s*[｜|]|辟谣|匪夷所思|杰克·伦敦|"
        r"邮件安全网关|企业邮箱防|核心技术|如何防范|科普|教程|指南[：:：]|"
        r"窃密技术预警|新技术预警|防范钓鱼|防钓鱼攻击|"
        r"敦促.{0,6}更新|建议.{0,6}更新|建议用户|尽快更新|"
        r"urges?\s+\w+\s+to\s+update|urge\s+users?\s+to\s+update|"
        r"apple\s+urges|vendor\s+advisory)",
        blob,
        re.I,
    ):
        return True
    # 「新型攻击工具曝光」类威胁情报稿，无明确受害方与规模 → 当新闻
    if re.search(r"(新型|全新).{0,12}(攻击工具|exploit).{0,8}(曝光|现身|emerges?)", blob, re.I):
        if not re.search(r"(入侵|遭攻击|数据泄露|百万|million|breached|ransomware\s+group)", blob, re.I):
            return True
    return False


def _strong_major_incident_evidence(blob: str, low: str) -> bool:
    """
    重大安全事件（关键词层）：须体现「已发生/已确认」类实害，且通常有规模、
    关键设施/政府/大型组织受害，或符合「数百万级」泄露等强信号；
    与《安全事件分级》中高/中优先级中**已确认的实害**情形对齐（关键词仅覆盖明显稿）。
    """
    # 规模：≥约百万量级（条/人/用户/记录）与泄露/影响
    if re.search(
        r"(100\s*万|百万|数百万|千万|百[余]?万|[\d\.]+\s*万\s*(条|人|用户|账户|记录|条记录))",
        blob,
    ) and re.search(r"(泄露|外泄|被盗|脱库|数据泄露|信息泄露|breach)", blob, re.I):
        return True
    if re.search(
        r"(数据泄露|信息泄露|数据外泄).{0,48}(100\s*万|百万|数百万|千万|万\s*条|万\s*人|records|million)",
        blob,
        re.I,
    ):
        return True
    if re.search(
        r"(数百万|千万|百[余]?万|近\s*[\d\.]+\s*万|[\d\.]+\s*万\s*人).{0,48}(数据泄露|信息泄露|影响|用户|记录)",
        blob,
    ):
        return True
    if re.search(
        r"(数据泄露|信息泄露).{0,36}(数百万|千万|近\s*[\d\.]+\s*万|[\d\.]+\s*万|万人)",
        blob,
    ):
        return True
    # 勒索软件组织 + 入侵实锤
    if re.search(r"(勒索软件|勒索病毒).{0,16}(组织)?.{0,12}(入侵|攻陷|瘫痪)", blob):
        return True
    if re.search(r"(市|州|县|政府|地铁|医院|大学).{0,12}遭.{0,8}(入侵|勒索|攻击)", blob):
        return True
    if re.search(
        r"(已入侵|已遭攻击|证实.{0,8}泄露|确认.{0,8}泄露|官方确认|已证实|证实的.{0,8}攻击)",
        blob,
    ):
        return True
    # 国内龙头/关键主体遭实害（简体常见报道用语）
    if re.search(
        r"(华为|腾讯|阿里|字节|百度|京东|美团|工商银行|建设银行|国家电网|中国石油|中石化)"
        r".{0,24}(遭攻击|被入侵|数据泄露|确认泄露|瘫痪|赎金)",
        blob,
    ):
        return True
    # 英文：大规模泄露 / 市政遭勒索等
    if re.search(r"data\s+breach.{0,96}(million|records|people|impacts?|individuals)", low):
        return True
    if re.search(r"(ransomware|ransomware\s+group).{0,48}(breach|breached|hit\s+\w+|invad|attack\s+on)", low):
        return True
    if re.search(r"\b(breached|hacked)\b.{0,40}(city|government|metro|million|ransomware)", low):
        return True
    if re.search(r"city\s+of\s+\w+.{0,60}(breach|ransomware|ransomware\s+group)", low):
        return True
    if re.search(r"\b(hit\s+by|struck\s+by)\b.{0,24}ransomware", low):
        return True
    if re.search(r"ransomware\s+group.{0,40}\b(breached|hit)\b", low):
        return True
    # 关键基础设施 / 大中断
    if re.search(
        r"(电网|供水|轨道交通|地铁|政务系统|政府网站|关键信息基础设施|通信运营商).{0,24}"
        r"(遭攻击|被黑|瘫痪|停摆|大规模|中断)",
        blob,
    ) or re.search(
        r"(大规模攻击|业务全面中断|全国性.{0,6}停摆|服务中断.{0,12}(小时|万用户))",
        blob,
    ):
        return True
    return False


def _major_incident_blob_heuristic(blob: str, low: str) -> bool:
    """重大安全事件：关键词层仅在有强证据且非「纯新闻稿 / 未经证实传闻」时命中。"""
    if _blob_looks_like_industry_news_not_incident(blob, low):
        return False
    if _blob_suggests_unconfirmed_or_rumor(blob):
        return False
    return _strong_major_incident_evidence(blob, low)


def _major_incident_priority_high(blob: str, low: str) -> bool:
    """对齐分级标准中的「高优先级」：关键主体或大规模/高影响已确认实害。"""
    if re.search(
        r"(100\s*万|1[0-9]{2}\s*万|[2-9]\d{2}\s*万|一百万|两百万|三百万|数百万|千万|"
        r"百万\s*(余|多|级)?|million)",
        blob,
        re.I,
    ) and re.search(r"(泄露|外泄|被盗|脱库|数据泄露|信息泄露|breach|records|impacts?)", blob, re.I):
        return True
    if re.search(
        r"(电网|供水|轨道交通|地铁|关键信息基础设施|通信运营商|国家电网)"
        r".{0,24}(遭攻击|被黑|瘫痪|停摆|大规模|中断|入侵|勒索)",
        blob,
    ):
        return True
    if re.search(
        r"(华为|腾讯|阿里|字节|百度|京东|美团|工商银行|建设银行|国家电网|中国石油|中石化)"
        r".{0,24}(遭攻击|被入侵|数据泄露|确认泄露|瘫痪|赎金|勒索)",
        blob,
    ):
        return True
    if re.search(r"(市政府|省政府|国务院|政务系统).{0,20}(瘫痪|全面中断|大规模|停摆|核心系统)", blob):
        return True
    if re.search(r"data\s+breach.{0,96}(million|records|people|individuals)", low):
        return True
    if re.search(
        r"(ransomware|勒索).{0,40}(city|government|市政|省政府|市政府|州政府|department)",
        blob,
        re.I,
    ) or re.search(
        r"(市政府|市政|省政府|city\s+of).{0,50}(ransomware|勒索病毒)",
        blob,
        re.I,
    ):
        return True
    if re.search(r"(大规模攻击|业务全面中断|全国性.{0,6}停摆|服务中断.{0,12}(小时|[\d\.]+\s*万\s*用户))", blob):
        return True
    if re.search(
        r"(市|州|县|政府|地铁).{0,12}遭.{0,8}(入侵|勒索|攻击).{0,40}"
        r"(数百?万|千万|million|全面瘫痪|核心)",
        blob,
        re.I,
    ):
        return True
    if re.search(r"(勒索软件|勒索病毒).{0,16}(组织)?.{0,12}(入侵|攻陷|瘫痪)", blob) and re.search(
        r"(政府|市政|医院|大学|交通|能源|金融|银行)", blob
    ):
        return True
    return False


def _major_incident_priority_medium(blob: str, low: str) -> bool:
    """对齐「中优先级」：一定规模或次级关键主体，但未达到高优先级门槛。"""
    if re.search(r"(?:10|[12]\d|[3-9]\d)\s*万", blob) and re.search(
        r"(泄露|外泄|条|记录|用户|影响|账户|信息)",
        blob,
    ):
        return True
    if re.search(r"(十万余|数十万|近\s*99\s*万|[\d\.]+\s*万\s*余\s*条)", blob) and re.search(
        r"(泄露|外泄|用户|记录)",
        blob,
    ):
        return True
    if re.search(r"(大学|高校|学院).{0,16}(遭攻击|勒索|入侵|泄露|停摆)", blob):
        return True
    if re.search(r"(医院|卫生院|三甲医院).{0,14}(遭勒索|被勒索|勒索病毒|入侵|泄露|系统瘫痪)", blob):
        return True
    if re.search(
        r"(地级市|区县政府|县政府|区政府|县委|市局|县公安局)"
        r".{0,22}(入侵|勒索|攻击|泄露|系统|网站|被黑|攻陷)",
        blob,
    ):
        return True
    if re.search(r"(中小企业|民营企业).{0,20}(勒索|入侵|泄露|遭攻击)", blob):
        return True
    if re.search(r"\b(100,000|200,000|300,000|400,000|500,000|600,000|700,000|800,000|900,000)\b", low) and re.search(
        r"breach|leak|stolen|ransomware",
        low,
    ):
        return True
    return False


def major_incident_priority(title: str, summary: Optional[str] = None) -> str:
    """
    已归类为「重大安全事件」的条目，用于推送展示：🔴高 / 🟡中 / 🟢低。
    基于标题+摘要的启发式，与业务分级文档大致对齐；边界情况可能偏保守为「低」。
    """
    blob = f"{title or ''}\n{summary or ''}"[:2400]
    low = blob.lower()
    if _major_incident_priority_high(blob, low):
        return "high"
    if _major_incident_priority_medium(blob, low):
        return "medium"
    return "low"


# 写入 Prompt：八类定义 + 流程 + 输出格式
_CLASSIFICATION_CRITERIA = """
你必须在下列八类中**只选一个**（以你本行输出为准）：
监管机构预警、漏洞信息、重大安全事件、网安新闻资讯、网安赛事资讯、AI行业资讯、AI与信息安全技术、其他资讯

【八类定义摘要】
1. 【监管机构预警 | Security Advisory】：国家网络安全通报中心 / CNCERT 等官方通报预警，如「重点防范」「国家通报」恶意网址/恶意IP/境外恶意，或「关于…风险提示」。普通媒体转述监管新闻、国家安全部/公安部宣传提醒，都不要标本类。
2. 【重大安全事件 | Security Incident】（门槛极高，宁缺毋滥）：仅当满足下列**之一**才可标为本类：
   - **银行/金融/交易/博彩**：银行、证券、支付清算、交易系统、博彩/马会/彩票等主体的网安实害；保险/基金仅在勒索或业务中断时；
   - **各国官方部门**：中央/联邦/部委等政府机关**自身**已确认遭入侵、泄露或业务中断；
   - **特别重大**：明确超大金额损失（约亿级）或国家级关键基础设施长时间瘫痪——**人数级站库 alone 不够**。
   零售/电商/品牌/酒店预订等普通企业信息泄露、执法捣毁勒索基础设施、黑客宣称无实害，**一律**归「网安新闻资讯」。排除未遂/演练/仅预警/传闻。
   **禁止**把官方警示/提醒/普法/旧闻综述标成重大：如「国家安全部警示全球网络安全事件频发」「《网络安全法》解读」。即使摘要举例法国超市被攻击、机场护照外泄、金融领域，那也是宣传提醒，不是本条正在报道的新发受害事件。
   **重大必须是单一突发受害事件**，不能是总结类。总结/综述/趋势分析/多家案例复盘，即使主题是银行金融，也归「网安新闻资讯」。例如「AI加速网络攻击、多家银行遭袭凸显金融系统安全漏洞」「Cyberattacks Put Banks on Alert」：文中虽提到多家银行已发生事件，但这条本身是在复盘趋势，不是某一家银行刚出事的突发通报。
3. 【AI与信息安全技术 | AI & InfoSec】：**仅当**不能优先归入「漏洞信息」或「网安赛事资讯」时选用。须为 **AI 技术与网络安全/信息安全的直接交集**（二者缺一不归本类）。典型：
   - 利用 AI 发起的新型攻击（LLM 写勒索软件、Deepfake/语音克隆诈骗等）。
   - AI 系统被攻击或风险叙事（提示词注入、越狱、数据投毒、对抗样本、模型窃取等）**且非**以 CVE/CVSS/补丁通告为主体。
   - 利用 AI 提升安全能力的方法论/架构（非单一 CVE 列表）。
   **硬规则**：凡**可归入**漏洞信息（含 LLM/Agent/RAG 相关 **CVE、安全公告、CVSS、受影响版本、补丁** 为主）或可归入网安赛事资讯（**CTF/HVV/竞赛/护网赛/黑客松**等赛事语境）的，**必须**归入那两类，**禁止**归入本类。
   **排除**：仅传统漏洞且无 AI；纯 AI 娱乐无安全风险叙述。
4. 【漏洞信息 | Vulnerability】：**仅当**稿件以具体产品/组件的 CVE、CNVD/CNNVD、CVSS、受影响版本、补丁或厂商安全通告**技术细节为主**（**包括**大模型、Agent、RAG、插件供应链等相关漏洞），才归本类，**不归** AI与信息安全技术。已证实大规模实害且非单纯通告 → 重大安全事件。
   **不是漏洞信息**：学术论文/研究披露、侧信道、指纹识别、浏览器隔离研究、攻防技术科普，即使提到 vulnerability/attack/exploit，只要没有具体 CVE/厂商通告/补丁主体，归「网安新闻资讯」。
5. 【网安赛事资讯 | CTF/Competition】：**凡**以 CTF、护网、HVV、竞赛、Hackathon、解题赛、赛题、writeup、作**赛事/演练活动报道**的红蓝对抗为主线的，**一律**归本类（**含**「AI 安全」主题的赛），**不归** AI与信息安全技术。
   **硬排除**：涉及大学/高校/学院/校园/大学生/校赛等校园主体的赛事稿——系统会另行剔除，你仍可标赛事类，但勿标成新闻凑数。
6. 【AI行业资讯 | AI Industry News】：**仅当**不能归入漏洞信息、网安赛事、重大安全事件时选用。须同时满足：
   - **至少一个一级触发词**（技术与产品：发布/上线/开源/公测/商用/突破/SOTA/超越/替代/暂停/下线/封禁及英译 Launch/Release/Open-source/GA/Breakthrough/Benchmark/SOTA/Deprecate/Ban 等；政策与宏观：监管/立法/合规/禁令/指南/白宫/国会/网信办/发改委/欧盟/行政令及 Regulation/Legislation/Compliance/Executive Order/FTC 等）。
   - **来源为权威媒体或主流科技/财经媒体**（作者、署名、转载来源；如新华社、澎湃、财新、36氪、机器之心、量子位、TechCrunch、Reuters、Bloomberg、The Verge、MIT Technology Review 等）。
   - **二级触发词**为加分项（GPT/Claude、大模型、Agent、RAG、算力、英伟达等）。
   **硬规则**：若内容**可归入**漏洞信息或网安赛事资讯，**必须**归入该两类，**不归**本类。
   **排除/降权**：营销软文腔、低质科普、**仅**资本动态无一一级触发词、简单转载无新增信息。
7. 【网安新闻资讯 | Industry News】：其余网安动态、趋势、政策解读、威胁综述等。
8. 【其他资讯 | Other】：无法归入以上者。

【分类优先级】（冲突时从高到低）
重大安全事件 > 监管机构预警 > 漏洞信息 > 网安赛事资讯 > AI与信息安全技术 > AI行业资讯 > 网安新闻资讯 > 其他资讯
若**既有**重大实害**又**涉及 AI，**优先**重大安全事件。凡能匹配漏洞信息或网安赛事资讯定义者，**即使**全文涉及 AI，也**不得**标为 AI与信息安全技术或 AI行业资讯。

【分类流程】
1. 是否银行/金融/交易/博彩、官方部门或超大金额损失的已证实实害 → 重大安全事件；否则勿标重大。
2. 是否**以具体漏洞通告为主**（CVE/CNVD/CVSS/补丁/受影响版本/厂商公告）→ **漏洞信息**。研究稿、侧信道、无编号的攻防论文 → 网安新闻，不要标漏洞。
3. 是否**赛事/HVV/CTF/竞赛/黑客松**等语境（含 AI 安全赛）→ **网安赛事资讯**。
4. 在上述均不适用时，是否 **AI 技术与信息安全的交集**（非通告体、非赛事项）→ AI与信息安全技术。
5. 是否 **一级触发词 + 权威来源** 的 AI 产业重磅（且非 2/3/4）→ AI行业资讯。
6. 其余 → 网安新闻资讯；再不行 → 其他资讯。

【重要】⚠️ 标题含「泄露/勒索/攻击」但实为资讯、预警、传闻、未遂、演练、官方提醒、旧闻综述、总结复盘 → **勿**标重大安全事件。金融类总结稿同样归网安新闻。
⚠️ 「国家安全部/公安部警示、提醒」不是监管机构预警，也不是重大安全事件，归「网安新闻资讯」。
⚠️ **CVE/安全公告体** → **漏洞信息**；**已利用且大规模确认实害** → 重大安全事件；**非通告、非赛事**的 AI∩安全叙事/防护架构 → AI与信息安全技术。
⚠️ 无 CVE/厂商通告的研究披露、侧信道、指纹识别 → **网安新闻资讯**，禁止标漏洞信息。

【输出格式】**仅一行**，不要解释、不要加前后缀：
- 若 **不是** 重大安全事件：【中文分类名 | English Name】
  例如：【AI行业资讯 | AI Industry News】、【AI与信息安全技术 | AI & InfoSec】、【漏洞信息 | Vulnerability】
- 若 **是** 重大安全事件：**必须**第三段优先级：
  【重大安全事件 | Security Incident | 高优先级】
- 兼容旧版：仅输出中文类名（不含优先级）时，重大安全事件会再追问优先级。
"""


def classify_by_rules(author: str, title: str, source_type: str) -> Optional[str]:
    """规则分类，所有源统一规则。"""
    author = (author or "").strip()
    title = (title or "").strip()
    for rule_author, title_check in ALERT_RULES:
        if rule_author in author and title_check(title):
            return "监管机构预警"
    return None


def classify_by_keywords(author: str, title: str, summary: str) -> Optional[str]:
    """
    关键词兜底（仅无 LLM 或 LLM 分类失败时使用）。顺序与业务优先级一致：
    重大安全事件 → 网安赛事 → CVE/漏洞 → AI与信息安全技术 → AI行业资讯 → 网安新闻
    （漏洞信息、网安赛事资讯 优先于两个 AI 类。）
    """
    blob = f"{title or ''}\n{summary or ''}"[:2400]
    low = blob.lower()

    # 0) 监管机构预警（与 classify_by_rules 一致，防止 LLM 失败时漏判）
    if classify_by_rules(author, title, "wewe_rss"):
        return "监管机构预警"

    # 1) 重大安全事件
    if not _blob_excludes_confirmed_major_incident(blob):
        if _major_incident_blob_heuristic(blob, low):
            return "重大安全事件"

    # 2) 网安赛事资讯（优先于 AI∩安全、AI 行业；校园赛由 exclusion 剔除）
    if re.search(
        r"(\bctf\b|ctf[杯赛战]|攻防演练|护网20\d{2}|护网行动|实网攻防|awd赛|红队演练|红蓝对抗"
        r"|安全竞赛|解题赛|赛题|writeup|题解|\bwp\b|技能大赛|极客挑战|强网杯|网鼎杯|\bhvv\b"
        r"|嘉年华|漏洞赛|安全大会|hackathon|competition|contest|red-blue team|\bdrill\b"
        r"|CISCN|XCTF|网络安全竞赛|信息安全竞赛|网络安全大赛|信息安全大赛|锦标赛)",
        blob,
        re.I,
    ):
        if is_campus_competition(title, summary):
            return None  # 交由 exclusion_reason 标「校园赛事」剔除；避免入库成赛事
        return "网安赛事资讯"

    # 3) CVE/CNNVD → 漏洞信息或重大（不落入 AI∩安全，与 LLM 规则一致）
    if re.search(r"CVE-\d{4}-\d{4,8}", blob, re.I) or re.search(
        r"CNNVD-\d{4,}-\d+|CNVD-\d{4,}-\d+", blob, re.I
    ):
        if _blob_excludes_confirmed_major_incident(blob):
            return "漏洞信息"
        if _blob_looks_like_industry_news_not_incident(blob, low):
            return "漏洞信息"
        if _strong_major_incident_evidence(blob, low):
            return "重大安全事件"
        return "漏洞信息"

    # 4) 漏洞技术词（无 CVE 时）— 须像通告/补丁/具体缺陷，禁止仅凭 vulnerability 一词
    if _looks_like_research_not_vuln(blob) and not re.search(
        r"CVE-\d{4}-\d{4,8}|CNVD-|CNNVD-|安全公告|安全通告|security\s+advisor",
        blob,
        re.I,
    ):
        pass
    elif re.search(
        r"(?i)("
        r"安全公告|安全通告|补丁日|安全更新|补丁发布|修复.{0,12}漏洞|漏洞修复|"
        r"远程代码执行|本地提权|权限提升|提权至|提权到|\bUAF\b|use[\s-]?after[\s-]?free|"
        r"未修补漏洞|曝.?漏洞|发现漏洞|严重漏洞|高危漏洞|漏洞可致|"
        r"PoC公开|0-day漏洞|0[\s-]?day|n[\s-]?day|CVSS|"
        r"privilege\s+escalation|buffer\s+overflow|\brce\b|"
        r"security\s+update|security\s+patch|security\s+advisor|out[\s-]?of[\s-]?band"
        r")",
        blob,
    ) and not re.search(
        r"(融资|上市|发布会|管理办法|立法|嘉年华|竞赛|大赛)",
        blob,
    ):
        # 已确认大规模实害优先重大；其余归漏洞
        if (
            not _blob_excludes_confirmed_major_incident(blob)
            and not _blob_looks_like_industry_news_not_incident(blob, low)
            and _strong_major_incident_evidence(blob, low)
        ):
            return "重大安全事件"
        return "漏洞信息"

    # 5) AI 与信息安全（非通告体、非赛事项）
    if _classify_ai_security_keywords(blob, low):
        return "AI与信息安全技术"

    # 6) AI 行业资讯
    if _classify_ai_industry_keywords(author, blob):
        return "AI行业资讯"

    # 7) 网安新闻资讯（实害/攻击/泄露/入侵等常见报道）
    if re.search(
        r"(?i)("
        r"工信部|网信办|国家标准|行业标准|征求意见|管理办法|条例|立法|"
        r"行政处罚|约谈|合规|等保|态势|趋势|动态|解读|"
        r"网络攻击|遭攻击|被入侵|入侵|勒索|数据泄露|信息泄露|外泄|"
        r"停运|瘫痪|中断|货架|医疗机构|医院|超市|零售|"
        r"breach|ransomware|hack(?:ed|ing)?|cyber\s+attack|data\s+leak|"
        r"outage|release|trend|announcement|industry\s+report|whitepaper"
        r")",
        blob,
    ):
        return "网安新闻资讯"

    # 8) 仍像网安语境 → 新闻，避免动辄「其他资讯」
    if re.search(
        r"(?i)(安全|漏洞|威胁|恶意|防护|加密|认证|防火墙|网关|内核|协议栈|"
        r"security|malware|exploit|firewall|kernel|protocol)",
        blob,
    ):
        return "网安新闻资讯"

    return None


_incident_priority_prompt = """以下资讯已归类为「重大安全事件」。请根据标题与摘要，按单位内部报送惯例在下列三级中**只选一**（高≈关键设施/龙头/国家安全或经济重大影响或百万级等实害；中≈地市政府/高校/医院/中小企业或十万级等有限影响；低≈影响面较小或与我国关联弱）：

只输出一个词组，不要解释：高优先级、中优先级、低优先级"""


def _normalize_incident_priority(fragment: str) -> Optional[str]:
    """将模型输出的片段规范为 high | medium | low；无法识别则 None。"""
    if not fragment:
        return None
    t = fragment.strip()
    t = re.sub(r"^(输出|答案|结果|回复)[:：]\s*", "", t).strip()
    t = t.strip("`\"'“”")
    low = t.lower()
    if re.search(r"(低优先级|^\s*低\s*$|\blow\s+priority\b|\blow\b|\bp3\b)", low):
        return "low"
    if re.search(r"(中优先级|^\s*中\s*$|\bmedium\s+priority\b|\bmedium\b|\bmid\b|\bp2\b)", low):
        return "medium"
    if re.search(r"(高优先级|^\s*高\s*$|\bhigh\s+priority\b|\bhigh\b|\bp1\b)", low):
        return "high"
    return None


def _extract_triplet_priority(first_line: str) -> Optional[str]:
    """从 【类 | EN | 优先级】 第三段取出优先级。"""
    m = re.match(
        r"^\s*【\s*[^】]+?\s*[｜|]\s*[^】]+?\s*[｜|]\s*([^】]+?)\s*】\s*$",
        first_line,
    )
    if m:
        return _normalize_incident_priority(m.group(1))
    return None


def _parse_llm_classify_response(content: str) -> Tuple[str, Optional[str]]:
    """解析分类 LLM 输出：(类名, 重大事件优先级或 None)。"""
    raw = (content or "").strip()
    if not raw:
        return "其他资讯", None
    first = raw.split("\n")[0].strip().rstrip("。．.！!？?")
    cat = _parse_llm_category_line(raw)
    pri = _extract_triplet_priority(first)
    return cat, pri


def _call_llm_incident_priority_only(text: str) -> Optional[str]:
    """重大安全事件专用：模型只输出优先级。"""
    from llm_utils import call_llm_with_fallback

    content = call_llm_with_fallback(
        [{"role": "user", "content": f"{_incident_priority_prompt}\n\n{text}"}],
        max_tokens=32,
        system="你是网络安全值班编辑，只做优先级三选一标注，禁止解释与发散。",
    )
    if not content:
        return None
    line = content.strip().split("\n")[0].strip()
    return _normalize_incident_priority(line)


def _parse_llm_category_line(line: str) -> str:
    """解析 LLM 输出：支持【中文 | English】或纯中文类名（第三段优先级不影响本函数）。"""
    line = line.strip().split("\n")[0].strip()
    line = line.rstrip("。．.！!？?")
    m = re.match(r"^\s*【\s*([^｜|]+?)\s*[｜|]\s*[^】]*】\s*$", line)
    if m:
        cn = m.group(1).strip()
        if cn in LLM_CATEGORIES:
            return cn
    m2 = re.match(r"^\s*【\s*([^】]+?)\s*】\s*$", line)
    if m2:
        cn = m2.group(1).strip()
        if cn in LLM_CATEGORIES:
            return cn
    low = line.lower()
    for en, cn in _EN_LABEL_TO_CN:
        if en == "ctf":
            if re.search(r"\bctf\b", low):
                return cn
        elif en in low:
            return cn
    if line in LLM_CATEGORIES:
        return line
    for cat in sorted(LLM_CATEGORIES, key=len, reverse=True):
        if cat in line:
            return cat
    return "其他资讯"


def _call_llm_classify(text: str) -> Optional[Tuple[str, Optional[str]]]:
    """调用 LLM 进行分类，支持多模型自动切换（额度用尽时换下一个）。"""
    from llm_utils import call_llm_with_fallback

    prompt = f"""{_CLASSIFICATION_CRITERIA}

下面是一条待分类内容（标题/作者/摘要可能不完整，请综合判断）：

{text}

请按上文「输出格式」仅输出一行："""
    content = call_llm_with_fallback(
        [{"role": "user", "content": prompt}],
        max_tokens=120,
        system=(
            "你是网络安全与人工智能交叉领域媒体主编。内容均为合法公开发表信息。"
            "「重大安全事件」须已确认实害；若归入须带第三段优先级。"
            "官方警示/提醒/普法/旧闻综述（国家安全部发文提醒、网络安全法解读、事件频发综述）必须标「网安新闻资讯」，禁止标重大或监管机构预警。"
            "重大安全事件必须是单一突发受害事件；总结/综述/趋势分析/多家案例复盘即使涉及银行金融，也必须标「网安新闻资讯」。"
            "**凡可归入「漏洞信息」（须有具体 CVE/安全公告/CVSS/补丁/受影响版本）或「网安赛事资讯」（CTF/HVV/竞赛/黑客松等，含 AI 安全赛）的，必须归入这两类，不得归入「AI与信息安全技术」或「AI行业资讯」。**"
            "无编号、无厂商通告的研究披露、侧信道、指纹识别必须标「网安新闻资讯」，禁止标漏洞信息。"
            "「AI与信息安全技术」仅用于**非通告体、非赛事项**的 AI 与安全交集叙事或防护架构讨论。"
            "「AI行业资讯」须一级触发词 + 可信媒体来源，且不能是漏洞通告或赛事稿。"
            "监管机构预警仅用于官方通报中心/CNCERT 预警稿。非重大类输出：【中文名 | English】。"
        ),
    )
    if not content:
        return None
    cat, pri = _parse_llm_classify_response(content)
    if cat == "重大安全事件" and not pri:
        pri = _call_llm_incident_priority_only(text)
    return cat, pri


def _looks_like_regulatory_alert(title: str, summary: str = "") -> bool:
    """监管机构预警仅限通报中心 / CNCERT 形态，不含普通部委宣传提醒。"""
    t = (title or "").strip()
    blob = f"{t}\n{summary or ''}"
    if ncsc_regulatory_title(t) or cncert_regulatory_title(t):
        return True
    return bool(re.search(r"国家网络安全通报中心|国家互联网应急中心|CNCERT", blob, re.I))


def _finalize_category(
    cat: str,
    title: str,
    summary: str,
    pri: Optional[str] = None,
    author: str = "",
) -> Tuple[str, Optional[str]]:
    """
    分类后口径门闩：只降不抬。
    模型仍主判八类；重大/漏洞/监管若明显不够格，再降为网安新闻。
    """
    if cat == "漏洞信息":
        cat = demote_non_qualifying_vuln(cat, title, summary)
    if cat == "监管机构预警" and not (
        classify_by_rules(author, title, "")
        or _looks_like_regulatory_alert(title, summary)
    ):
        print(f"[分类] 非通报中心预警，降为网安新闻: {(title or '')[:40]}", flush=True)
        cat = "网安新闻资讯"
    if cat == "重大安全事件":
        cat, pri = demote_non_qualifying_major(cat, title, summary, pri)
        if cat != "重大安全事件":
            return cat, None
        if not pri:
            pri = major_incident_priority(title, summary)
        return cat, pri
    return cat, None


def classify(author: str, title: str, summary: str, source_type: str) -> Tuple[str, Optional[str]]:
    """
    分类入口。返回 (类别, 事件优先级)。
    - **优先 LLM** 判定八类。
    - 未配置 LLM 或调用失败时，才用规则/关键词 classify_by_rules / classify_by_keywords 兜底。
    - incident_priority 仅「重大安全事件」为 high / medium / low；其余为 None。
    """
    from llm_utils import get_llm_providers

    summary_short = (summary or "")[:1200].strip()
    text = f"标题：{title or ''}\n作者：{author or ''}\n摘要：{summary_short}"

    if get_llm_providers():
        result = _call_llm_classify(text)
        if result:
            cat, pri = result
            if cat == "重大安全事件" and not pri:
                pri = _call_llm_incident_priority_only(text)
            return _finalize_category(cat, title, summary, pri, author)

    cat = classify_by_rules(author, title, source_type)
    if cat:
        return cat, None

    cat = classify_by_keywords(author, title, summary)
    if cat:
        pri = None
        if cat == "重大安全事件":
            pri = major_incident_priority(title, summary)
        return _finalize_category(cat, title, summary, pri, author)
    # 关键词也未命中才「其他」；有网安字样时宁归新闻，减少误入其他资讯推企微
    blob_fb = f"{title or ''}\n{summary or ''}"[:800]
    if re.search(
        r"(?i)(安全|漏洞|攻击|勒索|泄露|入侵|威胁|cyber|security|breach|malware|vulnerabilit)",
        blob_fb,
    ):
        return "网安新闻资讯", None
    return "其他资讯", None
