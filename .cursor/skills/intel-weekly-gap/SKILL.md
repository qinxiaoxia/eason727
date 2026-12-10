---
name: intel-weekly-gap
description: >-
  对照领导/商业情报「一周大事清单」与本仓库 RSS 库，定位漏抓；并从网上
  （优先 Skylance 类简报聚合站）抓取同口径事件补源或做缺口报告。在用户提到
  八十条/周清单/漏抓/找不到源/Skylance/重点赛道对照时使用。
---

# 情报周清单缺口对照与网上抓取

## 背景（他大概怎么抓的）

领导甩出的「过去一周 80+ 条」**不是**普通 RSS 订阅结果，更像是：

1. **商业情报简报产品的周汇编**（高度吻合：[Skylance 安全简报](https://skylancesecurity.com/zh/briefings)）
   - 日更、多语、标题即「机构 + 事件一句话」
   - 条目有「复制」按钮，极易粘成编号清单
   - 素材：官网公告、主流媒体、勒索站声称，再人工/模型压成中文要点
2. **不是**你们现有链路（公众号 + HelpNet + SecurityAffairs + 蚁景日报拆条）能自然凑齐的覆盖面
3. 措辞可能被二次改写（例：Skylance「全球供应商支付系统」↔ 领导「使领馆支付/薪资」），以**实体名**对齐，勿死磕全文一致

同源对照时优先打开：

- 列表：`https://skylancesecurity.com/zh/briefings`
- 按月：`https://skylancesecurity.com/zh/briefings?period=YYYY-MM`
- 单条：`/zh/briefings/global-YYYY-MM-DD-...`

无公开 RSS 时，用 **WebFetch / 浏览器** 拉 HTML/Markdown 再解析；本机 `curl` 可能超时或被拦，勿只靠 curl。

合规：仅抓公开列表与摘要字段；勿批量扒全文站内复制；评估 ToS 后再接入生产定时任务。

## 何时用本 skill

- 用户问「这八十条我们有没有抓到」
- 用户要「像他那样上网抓一周大事」
- 要补「香港/内地金融银行、马会、博彩福彩 + 安全」重点赛道源

## 工作流 A：清单 ↔ 本地库对照

1. 拿到编号清单（聊天粘贴或文件）
2. 对每条抽 **实体关键词**（机构名、产品名、专有数字如「80万加盟店」「66万人」），不要用过宽词（「银行」「攻击」）
3. 查库（优先近 14 天）：

```bash
# 示例：把远端/本地 rss_push.db 拷到 /tmp 后
python3 - <<'PY'
import sqlite3, re
# ... 对每条 keywords 在 title/title_zh/summary 上 OR 匹配
# 输出：命中 link + category + push_type；未命中标 MISSING
PY
```

4. 报告分三桶，勿混谈：
   - **库无** → 源覆盖缺口
   - **库有但 digest_only / 未进要点** → 漏斗/抬升问题
   - **假阳性** → 关键词过宽

5. 重点赛道单独一节：香港/内地银行金融、马会、博彩、福彩 —— 即使总命中率不低，这几类空也要标红

## 工作流 B：上网抓「同口径」简报（Skill 侧）

目标：生成与领导清单同风格的「近 N 天事件标题列表」，并标出库内是否已有。

1. `WebFetch`（或浏览器）打开 Skylance 中文 briefings（可加 `?period=YYYY-MM`）
2. 解析所有 `###` 标题 + 日期（`MM-DD` / 文内日期）
3. 过滤到用户关心的窗口（默认过去 7～10 天）
4. 可选二次过滤：金融/银行/保险/支付/马会/博彩/彩票/香港/中国
5. 对每条用工作流 A 的实体匹配查 `rss_push.db`
6. 输出 Markdown 表：`日期 | 标题 | 库内? | 推送类型 | 备注`

不要假装「一次抓就能稳定替代商业情报源」；Skill 用于**缺口发现与论证补源**，生产稳定输入见工作流 C。

## 工作流 C：生产补源（推荐，仿蚁景）

仓库已有模式：`rss-wechat-pusher/generate_yijinglab_feed.py` → `generated_feeds/*.xml` → `main.py` 自动挂载。

若要把 Skylance（或同类站）接入流水线：

1. 新增 `generate_skylance_feed.py`（或通用 `generate_briefings_feed.py`）
   - 拉列表页（多页/按月）
   - 每条：title、link（站内简报 URL 或主证据外链）、pubDate、短摘要
   - 写出 `generated_feeds/skylance.xml`
   - `author`/`source` 固定可识别标签（如 `skylancesecurity.com`）
2. 在 `main.py` 与蚁景同样：若文件存在则 `FEEDS.append(file://...)`
3. 在 GitHub Actions **RSS Push Timed** 早档与蚁景串行或并行生成
4. 分类/重点抬升：命中「港/内地金融、马会、博彩福彩」→ 勿默认 digest_only 埋掉；日报要点提示词强制置顶

实现前先用 Skill 工作流 B 跑一周样本，确认字段稳定、反爬可过，再写定时任务。

## 与「找不到源」的关系

| 需求 | 做法 |
|------|------|
| 对齐领导那种全球一周大事面 | 抓/订 Skylance 类聚合简报，或买同源产品 |
| 港行 / 马会 / 福彩 | 另补港媒、监管、交易所公告、垂直源；全球简报也不保证条条有 |
| 要点里要看见 | 源 + 重点抬升规则 + PDF「重点关注」块，三件套 |

## 输出模板（给用户）

```markdown
## 来源判断
- 最像：Skylance 类日更简报周汇编（理由：…）

## 对照结果（近14天库）
- 明确命中：N
- 仅入库未推/未进要点：N
- 未入库：N（列实体）

## 重点赛道
- 港/内地金融银行：…
- 马会/博彩/福彩：…

## 已落地（代码）
- `rss-wechat-pusher/generate_skylance_feed.py` → `generated_feeds/skylance.xml`
- `watchlist.py` + 软推送放行 + 日报「重点关注」块
- timed workflow 已串行生成 Skylance feed
```

