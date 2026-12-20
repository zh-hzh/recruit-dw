-- 029 投递结果回填 + 周粒度投递漏斗（2026-12-20）
-- 背景：ads_application 的 status 只记录我方动作（已打招呼/已投递），无法区分
--       「对方未读」「已读未回」「岗位已下线」，也算不出回复率，规则与采集优化只能凭感觉。
-- 做法：不加状态枚举，改为三个正交字段：
--       status（业务进度，人工点按钮）/ read_state（对方是否已读，人工点）/ job_state（岗位是否还在，系统推断）；
--       另建一张 ADS 周汇总表，按主键先删后插覆盖重建，可随时删表重跑。

ALTER TABLE ads_application
  ADD COLUMN read_state VARCHAR(8) NOT NULL DEFAULT '未知'
      COMMENT '对方是否已读：未读/已读/未知（仅 BOSS 可观测，实习僧无此信号）' AFTER status,
  ADD COLUMN job_state VARCHAR(8) NOT NULL DEFAULT '未知'
      COMMENT '岗位当前状态：在架/已下线/未知（由 dwd_job 的 platform_offline 与 last_seen_date 推断，非人工标）' AFTER read_state;

CREATE TABLE IF NOT EXISTS ads_apply_funnel_week (
  week_start      DATE         NOT NULL COMMENT '自然周周一',
  platform        VARCHAR(16)  NOT NULL COMMENT '平台：boss/shixiseng',
  city_name       VARCHAR(64)  NOT NULL DEFAULT '' COMMENT '城市，未知为空串',
  direction_tag   VARCHAR(32)  NOT NULL DEFAULT '' COMMENT '方向标签（数据仓库/数据平台/ETL 等），无方向为空串',
  score_band      VARCHAR(8)   NOT NULL DEFAULT '' COMMENT '分数段：lt60/60-70/70-80/ge80',
  pool_cnt        INT          NOT NULL DEFAULT 0 COMMENT '当周该维度评估通过的岗位数（投递覆盖率的分母）',
  confirmed_cnt   INT          NOT NULL DEFAULT 0 COMMENT '人工确认进入投递队列的条数',
  sent_cnt        INT          NOT NULL DEFAULT 0 COMMENT '实际发出条数（已打招呼/已投递/已回复/已约面/已拒绝）',
  read_cnt        INT          NOT NULL DEFAULT 0 COMMENT '对方已读条数（仅 BOSS 可观测）',
  replied_cnt     INT          NOT NULL DEFAULT 0 COMMENT '有回音条数（已回复+已约面）',
  interview_cnt   INT          NOT NULL DEFAULT 0 COMMENT '约面条数',
  rejected_cnt    INT          NOT NULL DEFAULT 0 COMMENT '明确拒绝条数',
  closed_cnt      INT          NOT NULL DEFAULT 0 COMMENT '疑似下线条数（发出后无结果且岗位已下线或超 14 天未观测）',
  no_reply_cnt    INT          NOT NULL DEFAULT 0 COMMENT '真没回条数（sent-replied-rejected-closed）',
  reply_rate      DECIMAL(5,4) NOT NULL DEFAULT 0 COMMENT '回复率 = replied_cnt / sent_cnt（sent=0 记 0）',
  interview_rate  DECIMAL(5,4) NOT NULL DEFAULT 0 COMMENT '约面率 = interview_cnt / sent_cnt',
  closed_rate     DECIMAL(5,4) NOT NULL DEFAULT 0 COMMENT '下线率 = closed_cnt / sent_cnt',
  built_at        DATETIME     NOT NULL DEFAULT CURRENT_TIMESTAMP
                  ON UPDATE CURRENT_TIMESTAMP COMMENT '本行最近构建时间',
  PRIMARY KEY (week_start, platform, city_name, direction_tag, score_band),
  KEY idx_funnel_week (week_start)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
  COMMENT='ADS 投递漏斗周汇总：平台×城市×方向×分数段，发出→已读→回复→约面，区分疑似下线与真没回';
