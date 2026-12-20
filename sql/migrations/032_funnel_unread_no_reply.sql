-- 032 漏斗的「真没回」再拆未读 / 已读（2026-12-20）
-- 背景：no_reply_cnt 把「对方压根没看」和「看了但没回」混在一起，两件事的对策完全不同
--       （没看是招呼语/岗位吸引力问题，看了没回是岗位匹配或薪资问题）。
-- 做法：加一列 no_reply 的子集——对方还没读的条数；已读没回 = no_reply_cnt - 本列。
--       仅 BOSS 能判断（read_state 由面板回填），实习僧没有已读信号，本列恒 0。

ALTER TABLE ads_apply_funnel_week
  ADD COLUMN unread_no_reply_cnt INT NOT NULL DEFAULT 0
      COMMENT '真没回里对方还没读的条数（no_reply_cnt 的子集；仅 BOSS 可判，实习僧恒 0）'
      AFTER no_reply_cnt;
