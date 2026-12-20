# recruit-dw

两个招聘平台（BOSS 直聘 / 实习僧）的招聘数据仓库与投递闭环：采集 → 分层建模 → 规则评分 → 人工复核 → 自动投递 → 结果回填 → 周漏斗。

| 累计岗位 | 表 | 结构迁移 | 真实投递 |
|---|---|---|---|
| 17,224（去重） | 12 张 | 36 次 | 45 次 |

技术栈：Python 3.12、MySQL、SQL。

采集通过浏览器自动化（DrissionPage）完成，因为两个平台都要复用真实登录态；复核面板是一个只读 ADS 的本地 Web 服务（FastAPI + 单页前端）。

## 解决什么问题

同一批实习岗散在两个平台，字段、翻页、风控各不相同；每天人工筛岗要花 1–2 小时。更关键的是**投出去之后没有数据**——哪类岗位真的有人看、有没有人回、岗位是不是已经下线，全靠印象。

这个项目把两件事一起做了：一条可重跑的采集与建模链路，以及一个能回答「投了 N 条、回了 M 条、卡在哪一环」的投递漏斗。

## 架构

```mermaid
flowchart LR
    subgraph 采集
        A1[BOSS 列表/详情] --> O1[(ods_boss_job_list<br/>ods_boss_job_detail)]
        A2[实习僧页面] --> O2[(ods_shixiseng_job)]
        A1 --> OL[(ods_crawl_log)]
        A2 --> OL
    end
    O1 --> D[(dwd_job<br/>dwd_job_snapshot)]
    O2 --> D
    D --> E[(ads_job_eval)]
    E --> P[复核面板]
    P --> AP[(ads_application)]
    AP --> F[(ads_apply_funnel_week)]
    DIM[(dim_city / dim_date)] -.-> E
    DIM -.-> F
```

单向：`ODS → DWD → DIM / ADS`。ADS 不读 ODS，DWD 不写 `ads_` 表；面板只读 ADS、只写 `ads_application`。

## 分层与约定

| 层 | 表 | 粒度 | 职责 |
|---|---|---|---|
| ODS | `ods_boss_job_list` / `ods_boss_job_detail` / `ods_shixiseng_job` | 列表行 / 岗位 / 岗位 | 贴源保留，原文落盘可重放 |
| ODS | `ods_crawl_log` | 请求 | 批次对账与失败审计 |
| DWD | `dwd_job` / `dwd_job_snapshot` | 岗位当前态 / 岗位 × 日 | 清洗、统一主键、去重合并 |
| DIM | `dim_city` / `dim_date` | 城市 / 日期 | 可投范围、时间维度 |
| ADS | `ads_job_eval` | 岗位 × 运行 | 规则评分，追加不覆盖 |
| ADS | `ads_application` | 平台 × 岗位 | 投递事实 + 结果回填 |
| ADS | `ads_apply_funnel_week` | 周 × 平台 × 城市 × 方向 × 分数段 | 投递漏斗，按周覆盖重建 |

四条硬约束：

1. ODS 严格贴源：平台给什么存什么，不拆字段、不造默认值，原文全部落盘；
2. 去重合并只发生在 DWD，按 `(platform, job_key)`；
3. 规则阈值全部在 `config/`，SQL 与流程里不写死；
4. 聚合只写 ADS，重建用「先删当周再插」，同一周可重复跑。

## 三个设计取舍

**1. 为什么 ODS 要拆列表和详情**

列表一次请求回几十条但字段少，详情字段全但一个岗位一次请求。混在一张表里粒度不同，DWD 就得靠大面积 NULL 对齐。拆开后：列表只作「这个岗位今天还在」的存在性观测，详情是事实源，字段与接口逐项对应。

**2. 为什么「岗位已下线」不设人工状态**

两个平台都没有可信的下线字段（实习僧的 `stock_status` 实际是融资阶段，BOSS 的 `invalidStatus` 长期为 0），所以只用两条信号推断：平台字段，或超过 14 天没再观测到。结论只叫「疑似下线」，计入漏斗时单列一列，不和「HR 不回」混在一起。

**3. 为什么漏斗放 ADS 而不放 DWS**

回复率依赖面板里人工回填的状态，那是 ADS 层的事实；DWS 只允许来自 DWD。把漏斗放 DWS 会直接破坏单向约束，所以宁可放 ADS，也不为了让分层「看起来完整」而制造反向依赖。

## 投递闭环怎么算

`ads_application` 用三个正交字段表达三件事，一个字段装不下：`status`（进度）、`read_state`（对方是否已读）、`job_state`（岗位还在不在）。

周漏斗的核心口径：

```
sent            = 发出条数
no_reply        = sent - replied - rejected - closed
unread_no_reply = 未读且岗位未下线的条数
read_no_reply   = no_reply - unread_no_reply
reply_rate      = replied / sent        -- 分母是发出数，不是评估数
```

拆开的原因：「没回」其实是两件事。对方压根没点开，要改的是招呼语和岗位吸引力；看了没回，才轮到匹配度与薪资口径。两个数都从同一张周汇总表出，口径固定、可重跑。

## 这条链路怎么回答一个具体问题

拿一个最实际的问题：**「我投的这条，现在到哪一步了？」**

| 要知道 | 答案从哪来 |
|---|---|
| 这个岗位是什么 | `ods_boss_job_detail` / `ods_shixiseng_job`，可回溯到落盘原文 |
| 今天还在不在架 | `dwd_job.last_seen_date` + `platform_offline` |
| 当初为什么选它 | `ads_job_eval` 的分数与 `reject_reason`（同一 `run_id`） |
| 谁确认的、用的哪份简历 | `ads_application.pool_run_id` / 简历字段 |
| 发出去了吗 | `status` + `applied_at` |
| 对方看了吗 | `read_state`（BOSS 聊天列表 / 实习僧「被查看」，人工回填） |
| 岗位还开着吗 | `job_state`（人工标记优先，其次平台字段，再次 14 天未观测） |
| 有结果了吗 | 阶段 / 拒绝；按周汇总进 `ads_apply_funnel_week` |

一句话：任意一条投递都能回答「为什么选它、投没投出去、对方看没看、岗位还在不在、有没有结果」，每一格都能指回具体的表或原始报文。这套东西的价值不在于面试演示，而在于**改规则前能先看数据**。

## 目录结构

```
common/      公共库：数据库连接与唤醒、浏览器会话、封禁状态、技能词典
config/      规则与阈值：评分权重、方向词表、招呼语生成
sources/     平台实现：BOSS / 实习僧的采集与投递（各自独立，无抽象层）
process/     解析、DWD 合并、ADS 评分、实时评估、投递 worker、周漏斗
panel/       复核面板：FastAPI 单文件后端 + 单页前端
sql/         schema.sql（全量建库）+ migrations/（增量变更，按编号执行）
scripts/     自检：注释与库表一致性、隐私检查
```

## 快速开始

```bat
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
copy .env.example .env          :: 填数据库密码与招呼语资料

:: MySQL 在 WSL，先确认已启动
wsl -d Ubuntu -u root systemctl start mysql
mysql -h127.0.0.1 -ujob_match -p job_match < sql/schema.sql
:: 再按编号依次执行 sql/migrations/

python run_daily.py             :: 采集 → DWD → ADS，一条命令跑完
python -m uvicorn panel.app:app --host 127.0.0.1 --port 8000
```

## 工程细节

- **采集门禁**：区分真封禁（403）与限速降级；降级按 90 / 180 / 360 秒冷却重试，连续 3 轮停 10 分钟；日请求预算按平台分别计。
- **增量评估**：`dwd_job.last_log_id` 作水位，只评估新增观测，边采边出结果。
- **幂等重建**：DWD 按岗位合并、ADS 评分按 `run_id` 追加、周漏斗按周覆盖，三者都能重跑且结果一致。
- **失败可观测**：每个批次写 `ods_crawl_log`（候选数 / 抓取数 / 错误原因），面板展示投递失败原因。

## 已知限制

- 实习僧没有已读接口，`read_state` 靠人工按「投递反馈 → 被查看」回填，存在滞后；
- 漏斗的历史周 `pool_cnt` 为 0——评分表只保留了较晚的运行，更早的池子无法回填；
- 采集依赖真实登录态，登录失效即采集中断，需要人工重新扫码。

## 数据与隐私

仓库只含代码、建表脚本与配置示例。`.env`（数据库密码）、浏览器 profile（登录态）、简历附件、采集原文均不提交；隐私检查脚本在提交前拦截敏感字段。
