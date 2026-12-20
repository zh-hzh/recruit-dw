-- 033 实习僧投递反馈阶段 + 漏斗阶段列（2026-12-20）
-- 背景：实习僧 App 的「投递反馈」是 已投递 → 被查看 → 初筛 → 笔试 → 面试 → 录用，
--       此前只把「被查看」当不存在、status 也没有初筛/笔试/录用，实习僧进度无处可放。
-- 做法：status 只扩枚举（类型不变，仅改注释）；漏斗补三列，记录「当前停在该阶段」的条数。
--       阶段是当前态不是历史经过：进了面试的记录不再计入初筛，累计转化请用
--       初筛+笔试+面试+录用 之和，不要去加「当前在初筛」这一类孤立数字。

ALTER TABLE ads_application
  MODIFY COLUMN status VARCHAR(16) NOT NULL DEFAULT '待确认'
    COMMENT '待确认/待投递/待打招呼/已打招呼/已投递/已回复/初筛/笔试/已约面/录用/已拒绝/失败/面试/结束/已忽略';

ALTER TABLE ads_apply_funnel_week
  ADD COLUMN screen_cnt INT NOT NULL DEFAULT 0
      COMMENT '当前停在初筛的条数（实习僧；累计进入初筛 = 初筛+笔试+面试+录用）' AFTER replied_cnt,
  ADD COLUMN written_cnt INT NOT NULL DEFAULT 0
      COMMENT '当前停在笔试的条数（实习僧；累计进入笔试 = 笔试+面试+录用）' AFTER screen_cnt,
  ADD COLUMN offer_cnt INT NOT NULL DEFAULT 0
      COMMENT '当前停在录用的条数' AFTER interview_cnt;
