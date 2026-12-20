-- 036 已读状态改为「有默认值」（2026-12-20）
-- 背景：read_state 原本默认「未知」，等于让用户每投一条都要点一次「未读」；而事实是
--       刚发出去对方必然还没看（BOSS 显示「送达」、实习僧停在「已投递」未进「被查看」）。
--       反过来，只要阶段推进到 已回复/初筛/笔试/已约面/录用/已拒绝，对方一定是看过的。
-- 做法：① 默认值改「未读」；② 历史上仍是「未知」的已发出记录按阶段补齐——
--       还在等结果的补「未读」，已推进阶段的补「已读」；
--       ③ 阶段推进时由接口/worker 自动写「已读」；④ 面板「未读/已读」按钮仍可人工纠正。

ALTER TABLE ads_application
  MODIFY COLUMN read_state VARCHAR(8) NOT NULL DEFAULT '未读'
    COMMENT '对方是否已读：未读/已读/未知（发出即未读；阶段推进到已回复/初筛/笔试/已约面/录用/已拒绝时自动置已读；面板可人工互改）';

UPDATE ads_application
   SET read_state = '未读'
 WHERE read_state = '未知'
   AND status IN ('已打招呼', '已投递');

UPDATE ads_application
   SET read_state = '已读'
 WHERE read_state = '未知'
   AND status IN ('已回复', '初筛', '笔试', '已约面', '录用', '已拒绝');
