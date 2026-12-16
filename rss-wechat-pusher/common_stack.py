"""
常用开发栈 / 办公套件 / 中间件 / 系统（企微推送口径）。

供漏洞过滤、软资讯例外共用：边角小众组件不放行。
可用 VULN_COMPONENT_WHITELIST / SOFT_PUSH_EXTRA_KEYWORDS 追加。
"""
from __future__ import annotations

import os
import re
from typing import List, Sequence, Tuple


# 产品/套件级（勿只写语言名：python/java 会误放行小众库）
_DEFAULT_COMMON_STACK: Tuple[str, ...] = (
    # 办公 / 协作 / 终端
    "microsoft 365",
    "office 365",
    "m365",
    "office",
    "outlook",
    "exchange",
    "sharepoint",
    "teams",
    "onedrive",
    "windows server",
    "windows 11",
    "windows 10",
    "windows",
    "macos",
    "ios",
    "android",
    "苹果",
    "apple",
    "netscaler",
    "chrome",
    "firefox",
    "edge",
    "safari",
    "adobe",
    "acrobat",
    "zoom",
    "slack",
    "notion",
    # Web / 中间件 / 运行时框架（非裸语言）
    "spring boot",
    "springboot",
    "spring",
    "struts",
    "tomcat",
    "jetty",
    "weblogic",
    "websphere",
    "jboss",
    "wildfly",
    "nginx",
    "apache http",
    "apache httpd",
    "httpd",
    "iis",
    "openresty",
    "django",
    "flask",
    "fastapi",
    "laravel",
    "rails",
    "nodejs",
    "node.js",
    ".net",
    "dotnet",
    "asp.net",
    # 数据 / 缓存 / 消息
    "mysql",
    "mariadb",
    "postgresql",
    "postgres",
    "oracle database",
    "sql server",
    "mssql",
    "redis",
    "mongodb",
    "elasticsearch",
    "kafka",
    "rabbitmq",
    "activemq",
    # OS / 基础
    "linux",
    "ubuntu",
    "centos",
    "rhel",
    "redhat",
    "openssl",
    "openssh",
    # 容器 / 云常见
    "docker",
    "kubernetes",
    "k8s",
    "containerd",
    "aws",
    "azure",
    "gcp",
    # 身份 / 网关 / 企业安全件
    "oauth",
    "keycloak",
    "ldap",
    "active directory",
    "entra id",
    "azure ad",
    "vpn",
    "fortinet",
    "fortigate",
    "citrix",
    "vmware",
    "vcenter",
    "esxi",
    "cisco",
    "palo alto",
    "pan-os",
    "panos",
    "f5",
    "big-ip",
    "bigip",
    # 国产常见
    "达梦",
    "人大金仓",
    "kingbase",
    "tongweb",
    "东方通",
    "宝兰德",
)

# 全球政府部门 / 机关（资讯例外）
_GOVERNMENT: Tuple[str, ...] = (
    r"国务院|中央政府|联邦政府|国家机关|政府部门|政府机构|部委|内阁",
    r"外交部|国防部|财政部|法务部|司法部|内政部|公安部|安全部|网信办|工信部|发改委",
    r"央行|中央银行|美联储|\bECB\b|税务局|海关|移民局|社保|社会保障",
    r"白宫|国会|五角大楼|欧盟委员会|欧州议会",
    r"新华社|人民日报|央视(?:新闻|网)?|中央广播电视总台",
    r"中央网信办|国家互联网信息办公室|国家计算机病毒应急处理中心",
    r"(?<![A-Za-z0-9])CNCERT(?![A-Za-z0-9])|(?<![A-Za-z0-9])CNVD(?![A-Za-z0-9])|官方通报|紧急预警",
    r"ministry|department\s+of\s+(?:state|defense|justice|treasury|homeland|energy|commerce)",
    r"\b(?:NASA|NSA|CIA|FBI|IRS|SSA|USPTO|DHS|DoD|DoJ|DoE)\b",
    r"white\s+house|federal\s+(?:agency|government)|government\s+agency",
    r"社会安全署|社会保障局|航天局|能源部|专利商标",
)


def _split_extra(name: str) -> List[str]:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return []
    return [x.strip() for x in raw.split(",") if x.strip()]


def _cfg_list(name: str, default: Sequence[str]) -> List[str]:
    try:
        import config as cfg

        val = getattr(cfg, name, None)
        if isinstance(val, (list, tuple)) and val:
            return [str(x).strip() for x in val if str(x).strip()]
    except ImportError:
        pass
    return list(default)


def common_stack_words() -> List[str]:
    words = _cfg_list("VULN_COMPONENT_WHITELIST", _DEFAULT_COMMON_STACK)
    words = list(dict.fromkeys(words + _split_extra("VULN_COMPONENT_WHITELIST")))
    return words


def common_stack_patterns() -> List[re.Pattern]:
    out: List[re.Pattern] = []
    for w in common_stack_words():
        w = (w or "").strip()
        if not w:
            continue
        if re.fullmatch(r"[A-Za-z0-9_.+-]+", w) and len(w) <= 4:
            out.append(re.compile(rf"(?i)(?<![A-Za-z0-9]){re.escape(w)}(?![A-Za-z0-9])"))
        else:
            out.append(re.compile(re.escape(w), re.I))
    return out


def hits_common_stack(title: str, summary: str = "") -> Tuple[bool, str]:
    blob = f"{title or ''}\n{summary or ''}"
    for pat in common_stack_patterns():
        if pat.search(blob):
            return True, pat.pattern
    return False, ""


_GOV_RE = [re.compile(p, re.I) for p in _GOVERNMENT]
_CYBER = re.compile(
    r"(?i)("
    r"安全|网安|攻击|入侵|泄露|勒索|漏洞|黑客|钓鱼|威胁|通报|预警|等保|"
    r"breach|ransomware|hack|cyber|malware|phish|vulnerabilit|exploit|attack"
    r")"
)


def hits_government_cyber(title: str, summary: str = "") -> Tuple[bool, str]:
    blob = f"{title or ''}\n{summary or ''}"
    if not _CYBER.search(blob):
        return False, ""
    for pat in _GOV_RE:
        m = pat.search(blob)
        if m:
            return True, m.group(0)
    return False, ""
