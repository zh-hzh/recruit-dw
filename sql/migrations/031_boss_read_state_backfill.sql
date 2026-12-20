-- 031 BOSS 已发出记录回填「未读」（2026-12-20）
-- 背景：read_state 默认「未知」，历史 45 条已发出记录全是未知，而 BOSS 里「送达」
--       就是未读，导致「未读没回」与「已读没回」分不开，漏斗的 read_cnt 永远为 0。
-- 做法：只动 BOSS 已发出且仍是「未知」的记录，改成「未读」；已读的由面板逐个点。
--       实习僧没有已读信号，保持「未知」。

UPDATE ads_application
   SET read_state = '未读'
 WHERE platform = 'boss'
   AND read_state = '未知'
   AND status IN ('已打招呼', '已投递', '已回复', '已约面', '已拒绝');
