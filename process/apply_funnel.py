# -*- coding: utf-8 -*-
"""ADS 投递漏斗周汇总：按 周×平台×城市×方向×分数段 汇总投递结果。

为什么需要它：
  ads_application 只记录「我方做了什么」，回复率、约面率、岗位是否已下线都算不出来，
  于是采集与规则的优化只能凭感觉。这张表把「发出去 → 已读 → 回复 → 约面」串成漏斗，
  并单独区分「疑似下线」与「真没回」，避免把岗位本来就撤了的情况算成 HR 不理人。

口径：
  sent      = 已打招呼 + 已投递 + 已回复 + 初筛 + 笔试 + 已约面 + 录用 + 已拒绝（真的发出去了）
  replied   = 已回复 + 初筛 + 笔试 + 已约面 + 录用（有回音）
  screen/written/offer = 当前停在该阶段的条数（当前态，不是历史经过）
  interview = 已约面
  rejected  = 已拒绝（HR 明拒）
  closed    = sent 里还没结果的（已打招呼/已投递），且岗位 platform_offline=1
              或 last_seen_date 超过 CLOSED_STALE_DAYS 天没再观测到
  no_reply  = sent - replied - rejected - closed（真·石沉大海）
  unread_no_reply = no_reply 里 read_state='未读' 的部分（对方压根没点开）；
                    已读没回 = no_reply - unread_no_reply（实习僧无已读信号，恒为 0）

写入方式：每次按 week_start 先删后插，可重复跑，结果只取决于当时的 ADS/DWD 数据。
"""

from __future__ import annotations

import argparse
from datetime import date, timedelta
from decimal import Decimal

from common.db import execute, executemany, query

# 超过这么多天没再观测到，就认为岗位疑似下线；比在架口径（7 天）宽，
# 避免把「今天没爬到」误判成「岗位撤了」。
CLOSED_STALE_DAYS = 14

SENT_STATUSES = ('已打招呼', '已投递', '已回复', '初筛', '笔试', '已约面', '录用', '已拒绝')
PENDING_RESULT_STATUSES = ('已打招呼', '已投递')
# 有回音：对方有任何正向动作（实习僧的初筛/笔试、两边的录用都算）
REPLIED_STATUSES = ('已回复', '初筛', '笔试', '已约面', '录用')


def _score_band(score):
    """分数段：与面板筛选保持一致，便于对照。"""
    if score is None:
        return ''
    score = float(score)
    if score >= 80:
        return 'ge80'
    if score >= 70:
        return '70-80'
    if score >= 60:
        return '60-70'
    return 'lt60'


def _rate(numerator, denominator):
    if not denominator:
        return Decimal('0.0000')
    return (Decimal(int(numerator)) / Decimal(int(denominator))).quantize(Decimal('0.0001'))


def refresh_job_state():
    """刷新 ads_application.job_state：人工标记优先，没标过的才按 dwd_job 推断。

    只更新「发出过的记录」——没发出去的岗位下线与否不影响漏斗。
    """
    affected = execute(
        """
        UPDATE ads_application a
        LEFT JOIN dwd_job d
               ON d.platform = a.platform AND d.job_key = a.job_key
        SET a.job_state = CASE
              WHEN a.job_state_manual <> '' THEN a.job_state_manual
              WHEN d.job_key IS NULL THEN '未知'
              WHEN d.platform_offline = 1 THEN '已下线'
              WHEN d.last_seen_date IS NOT NULL
                   AND d.last_seen_date < DATE_SUB(CURDATE(), INTERVAL %s DAY) THEN '已下线'
              ELSE '在架'
            END        WHERE a.status IN ('已打招呼', '已投递', '已回复', '初筛', '笔试', '已约面', '录用', '已拒绝')
        """, (CLOSED_STALE_DAYS,)
    )
    return affected


def _latest_eval_map():
    """每岗最近一次评估的方向与分数（用于给投递记录补维度）。"""
    rows = query("""
        SELECT e.platform, e.job_key, e.direction_tag, e.score
        FROM ads_job_eval e
        JOIN (SELECT platform, job_key, MAX(id) AS mid
              FROM ads_job_eval GROUP BY platform, job_key) t
          ON t.mid = e.id
    """)
    return {(r['platform'], r['job_key']): r for r in rows}


def build_week(week_start=None):
    """构建某一周的漏斗；week_start 为空时取「最近有投递的那一周」。"""
    refresh_job_state()

    if week_start is None:
        rows = query("SELECT MAX(confirmed_at) AS last_at FROM ads_application")
        last_at = rows[0]['last_at'] if rows else None
        if not last_at:
            return 0
        week_start = last_at.date() - timedelta(days=last_at.weekday())
    elif isinstance(week_start, str):
        week_start = date.fromisoformat(week_start)
    week_start = week_start - timedelta(days=week_start.weekday())
    week_end = week_start + timedelta(days=7)

    apps = query("""
        SELECT id, platform, job_key, city_name, status, read_state, job_state,
               confirmed_at, applied_at
        FROM ads_application
        WHERE confirmed_at >= %s AND confirmed_at < %s
    """, (week_start, week_end))

    evals = _latest_eval_map()

    # 可投池：当周评估通过（pass_flag=1）的岗位数，按维度分组
    pool_rows = query("""
        SELECT e.platform, e.city_name, e.direction_tag, e.score
        FROM ads_job_eval e
        JOIN (SELECT platform, job_key, MAX(id) AS mid
              FROM ads_job_eval GROUP BY platform, job_key) t
          ON t.mid = e.id
        WHERE e.pass_flag = 1 AND e.batch_date >= %s AND e.batch_date < %s
    """, (week_start, week_end))

    buckets = {}

    def bucket(platform, city, direction, band):
        key = (str(platform or ''), str(city or ''), str(direction or ''), band or '')
        if key not in buckets:
            buckets[key] = {
                'pool': 0, 'confirmed': 0, 'sent': 0, 'read': 0,
                'replied': 0, 'screen': 0, 'written': 0,
                'interview': 0, 'offer': 0, 'rejected': 0, 'closed': 0,
                'unread_no_reply': 0,
            }
        return buckets[key]

    for r in pool_rows:
        bucket(r['platform'], r['city_name'], r['direction_tag'], _score_band(r['score']))['pool'] += 1

    for a in apps:
        ev = evals.get((a['platform'], a['job_key'])) or {}
        b = bucket(a['platform'], a['city_name'], ev.get('direction_tag'), _score_band(ev.get('score')))
        b['confirmed'] += 1
        status = a['status']
        if status not in SENT_STATUSES:
            continue
        b['sent'] += 1
        if (a['read_state'] or '') == '已读':
            b['read'] += 1
        if status in REPLIED_STATUSES:
            b['replied'] += 1
        if status == '初筛':
            b['screen'] += 1
        if status == '笔试':
            b['written'] += 1
        if status == '已约面':
            b['interview'] += 1
        if status == '录用':
            b['offer'] += 1
        if status == '已拒绝':
            b['rejected'] += 1
        if status in PENDING_RESULT_STATUSES and (a['job_state'] or '') == '已下线':
            b['closed'] += 1
        # 真没回里再分「没点开」和「看了没回」：前者改招呼语/岗位吸引力，后者改匹配与薪资
        if (status in PENDING_RESULT_STATUSES
                and (a['job_state'] or '') != '已下线'
                and (a['read_state'] or '') == '未读'):
            b['unread_no_reply'] += 1

    execute('DELETE FROM ads_apply_funnel_week WHERE week_start = %s', (week_start,))

    rows = []
    for (platform, city, direction, band), v in buckets.items():
        no_reply = v['sent'] - v['replied'] - v['rejected'] - v['closed']
        rows.append((
            week_start, platform, city, direction, band,
            v['pool'], v['confirmed'], v['sent'], v['read'],
            v['replied'], v['screen'], v['written'], v['interview'], v['offer'],
            v['rejected'], v['closed'], max(0, no_reply), v['unread_no_reply'],
            _rate(v['replied'], v['sent']),
            _rate(v['interview'], v['sent']),
            _rate(v['closed'], v['sent']),
        ))

    if rows:
        executemany("""
            INSERT INTO ads_apply_funnel_week
              (week_start, platform, city_name, direction_tag, score_band,
               pool_cnt, confirmed_cnt, sent_cnt, read_cnt,
               replied_cnt, screen_cnt, written_cnt, interview_cnt, offer_cnt,
               rejected_cnt, closed_cnt, no_reply_cnt, unread_no_reply_cnt,
               reply_rate, interview_rate, closed_rate)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s, %s)
        """, rows)

    print('[漏斗] %s 起这一周：%d 行（确认 %d 条 / 发出 %d 条 / 回复 %d 条 / 初筛 %d / 笔试 %d / '
          '约面 %d / 录用 %d / 疑似下线 %d 条 / 未读没回 %d 条）'
          % (week_start, len(rows),
             sum(v['confirmed'] for v in buckets.values()),
             sum(v['sent'] for v in buckets.values()),
             sum(v['replied'] for v in buckets.values()),
             sum(v['screen'] for v in buckets.values()),
             sum(v['written'] for v in buckets.values()),
             sum(v['interview'] for v in buckets.values()),
             sum(v['offer'] for v in buckets.values()),
             sum(v['closed'] for v in buckets.values()),
             sum(v['unread_no_reply'] for v in buckets.values())),
          flush=True)
    return len(rows)


def build_all_weeks():
    """按 ads_application 里出现过的每一周重建，历史周的数据不会丢。"""
    rows = query("""
        SELECT DISTINCT DATE_SUB(DATE(confirmed_at), INTERVAL WEEKDAY(confirmed_at) DAY) AS w
        FROM ads_application WHERE confirmed_at IS NOT NULL ORDER BY w
    """)
    total = 0
    for r in rows:
        total += build_week(r['w'])
    return total


def main(argv=None):
    parser = argparse.ArgumentParser(description='构建 ADS 投递漏斗周汇总')
    parser.add_argument('--week', help='周的任意一天（YYYY-MM-DD），默认取最近有投递的那一周')
    parser.add_argument('--all', action='store_true', help='重建有投递记录的所有周')
    args = parser.parse_args(argv)
    if args.all:
        build_all_weeks()
    else:
        build_week(args.week)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
