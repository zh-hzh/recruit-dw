-- 035 岗位下架支持人工标记（2026-12-20）
-- 背景：job_state 原本只由 dwd_job 推断（platform_offline 或超 14 天未观测），实习僧没有
--       下线字段、BOSS invalidStatus 也常为 0，而两个平台的 App/网页当场就能看到「已下线」。
-- 做法：加一列人工标记，人工值优先——refresh_job_state 会把 job_state 先取人工值、
--       没人工值再取推断值，所以漏斗的 closed_cnt 和面板标签都直接跟着变。
--       留空串表示「没人工标过」，等系统推断。

ALTER TABLE ads_application
  ADD COLUMN job_state_manual VARCHAR(8) NOT NULL DEFAULT ''
      COMMENT '人工标的岗位状态：已下线/在架/空=未标（优先于系统推断的 job_state）'
      AFTER job_state;
