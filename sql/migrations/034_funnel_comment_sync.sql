-- 034 漏斗两列注释跟进 033 的阶段口径（2026-12-20）
-- 背景：033 给 replied_cnt 的算法扩成含 初筛/笔试/录用，interview_cnt 也变成「当前停在约面」，
--       但这两列的库内注释还是旧说法，scripts/check_comments.py 报不一致。
-- 做法：只改注释，不动类型与默认值。

ALTER TABLE ads_apply_funnel_week
  MODIFY COLUMN replied_cnt INT NOT NULL DEFAULT 0
    COMMENT '有回音条数（已回复+初筛+笔试+已约面+录用）',
  MODIFY COLUMN interview_cnt INT NOT NULL DEFAULT 0
    COMMENT '当前停在约面的条数';
