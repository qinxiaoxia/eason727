# RSS → 企业微信推送（需求版）

将 RSS 订阅（WeWe RSS + 网安站点）自动推送到企业微信群，支持分类、实时/定时推送。

> 新手请先看 **[入门指南.md](./入门指南.md)**。

## 功能

| 功能 | 说明 |
|------|------|
| **多源** | 公众号（SupSub）+ 国内（安全客/嘶吼/安全内参/FreeBuf 等）+ 英文（Bleeping/THN/SecurityWeek/Dark Reading/SANS/Krebs/The Record/DataBreaches 等）；蚁景/Skylance 补源 |
| **分类** | 6 类：监管机构预警、漏洞信息、重大安全事件、网安新闻资讯、网安赛事资讯、其他资讯 |
| **规则分类** | 监管机构预警：公众号+标题规则（Phase 1 已实现） |
| **大模型分类** | 其余类别（Phase 2 待接入） |
| **轮巡实时** | 监管机构预警、重大安全事件 → 北京 **6、18** 整点 + 定时档同跑时推送 |
| **LLM** | 分类、翻译、噪声复核、IOC 提取、英文摘要均用 `qwen-plus`（GitHub Secrets 可覆盖） |
| **中文摘要** | 英/日文稿及 **Skylance**（国内常打不开原站）生成中文摘要 HTML → OSS/可读链；非中文标题由模型改写成通顺简体 |
| **知识库** | 历史文章归档 OSS `kb/`；**查阅请用独立应用** [`intel-app/`](../intel-app/)（API+Web，与推送解耦）。`kb/search.html` 仅作备份 |
| **每日要点 PDF** | 北京 18:00；含**态势总览** + **金融·类金融网络安全态势** + 要点/条目；企微已推与 `digest_only` |
| **周报 PDF** | `python3 daily_brief.py --weekly [--days 7] [--date 截止日期]`；默认不推企微，加 `--notify` 才发 |
| **定时推送** | 定时六类 → 北京 **9:30、12:00、15:30、17:30**；**漏洞/重大事件/软类例外**均为规则粗筛 + **LLM 终裁**；**新闻/赛事/AI** 默认只进 PDF；**重点赛道**（金融/交易/马会/博彩）命中必发企微 |
| **补源** | 定时档生成蚁景日报 + Skylance 中文简报本地 RSS 后入库 |
| **推送格式** | 【信息类型】【标题】【时间】【链接】 |
| **去重** | 链接去重 + 跨源同事件：**规则只做召回/硬闸**，**LLM 终裁**是否同一事件；同事件按**最先发稿**留一条；跟进稿保留并标【跟进】（`STORY_DEDUP_LLM` / `TOPK` / `RECALL_SIM`） |
| **日报跟进** | 同一套召回+LLM 把实质进展挂到父事件；条目一览合并多源转载 |
| **噪声过滤** | 规则剔除 + 校园/大学生赛事屏蔽（规则未命中时 LLM 兜底）+ 公众号语义复核；见 `exclusion_reason` |
| **漏洞口径** | 须有 CVE/通告/补丁/受影响版本；研究、侧信道稿归网安新闻，LLM 终裁只降不抬 |
| **重大事件口径** | 仅「超大影响/跨国」或「金融·类金融」网安实害，其余降为网安新闻 |
| **监管预警 @** | 推送「监管机构预警」时 @ `wangxuyang`、`qinxiaoxia`（企微 userid，可改 Secret） |

## 文件说明

| 文件 | 说明 |
|------|------|
| `main.py` | 主程序 |
| `classifier.py` | 分类器（规则 + 大模型占位） |
| `config.py` | 配置（需自行创建） |
| `config.example.py` | 配置示例 |
| `rss_push.db` | 文章与推送记录（自动生成） |

## 运行

```bash
pip3 install -r requirements.txt
python3 main.py
```

## 运维：覆盖缺口 + 业务反馈

| 工具 | 说明 |
|------|------|
| `coverage_contract.yaml` | 覆盖合同（赛道口径） |
| `ops_gap_report.py` | Skylance **近 7 天** ↔ 库缺口报告 → `reports/gap-*.md` |
| `ops_funnel_report.py` | 周漏斗体检（入库/推送/噪声/反馈）→ `reports/funnel-*.md` |
| `ops_feedback.py` | CLI 写入 `feedback` 表（`good` / `false_push` / `miss_push` / `wrong_cat`） |
| `ops_web.py` | 本地网页录入反馈：`python3 ops_web.py` → http://127.0.0.1:8765/ |

```bash
python3 ops_gap_report.py --days 7
python3 ops_funnel_report.py --days 7
python3 ops_feedback.py add --link 'https://...' --label miss_push --note '重点赛道被 soft'
python3 ops_web.py
# 只读情报 Agent（查库/缺口/漏斗 → 写结论；不推企微、不改配置）
python3 intel_agent.py --offline "近7天重点赛道相对 Skylance 漏了什么"
```

## 待办（Phase 2/3）

- [x] 接入大模型做分类 / 去重 / 跟进（见上文）
- [x] 监管预警 IOC 提取（LLM + 正则兜底）
- [ ] 按缺口报告持续补高价值源；反馈驱动调漏斗
