-- 030 ads_application.status 注释补三个新状态（2026-12-20）
-- 背景：029 只加了 read_state / job_state 两列并在 schema.sql 里把 status 注释扩为含
--       已回复/已约面/已拒绝，但库里注释仍是旧的九个状态，scripts/check_comments.py 报不一致。
-- 做法：只改注释，不改类型与默认值。

ALTER TABLE ads_application
  MODIFY COLUMN status VARCHAR(16) NOT NULL DEFAULT '待确认'
    COMMENT '待确认/待投递/待打招呼/已投递/已打招呼/已回复/已约面/已拒绝/失败/面试/结束/已忽略';
