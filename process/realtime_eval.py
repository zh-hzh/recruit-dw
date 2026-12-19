# -*- coding: utf-8 -*-
"""实时增量评估：轮询 DWD 里被新观测到的岗位，增量更新 ADS。

用于 `run_daily.py --realtime`：采集继续跑，评估线程按 DWD 已刷新的岗位增量出分，
面板轮询最新 run_id 就能边抓边看。只评估新增/更新的岗位，不做全量重建。

分工：采集解析完由 `run_crawl.py` 调 `refresh_platform` 增量刷 DWD（见 `_refresh_dwd`），
本模块只读 `dwd_job` + `dim_city`，不读任何 `ods_*` 表。
水位线用 `dwd_job.last_log_id`（这条岗位最近一次被哪次请求观测到）。
"""

from __future__ import annotations

import threading
import time
from datetime import date

from common.config import ACTIVE_JOB_SQL
from common.db import connect, execute, query
from process.run_ads_eval import COLUMNS, evaluate

EVAL_UPSERT = """
    INSERT INTO ads_job_eval (%s)
    VALUES (%s)
    ON DUPLICATE KEY UPDATE %s
""" % (
    ', '.join(COLUMNS),
    ', '.join(['%s'] * len(COLUMNS)),
    ', '.join(f'{c} = VALUES({c})' for c in COLUMNS
              if c not in ('run_id', 'platform', 'job_key')),
)


def _new_rows(watermark):
    """返回 (最大 last_log_id, {platform: {job_key}})。

    只查 DWD：`last_log_id > 水位线` 说明这条岗位刚被新观测过（详情行已合并进来）。
    列表行没有对应详情时不会产生 dwd_job 行，因此不会再出现「list-only 白跑」。
    """
    rows = query("""
        SELECT platform, job_key, last_log_id
        FROM dwd_job
        WHERE COALESCE(last_log_id, 0) > %s
    """, (watermark,))
    max_id = watermark
    grouped = {}
    for row in rows:
        max_id = max(max_id, int(row['last_log_id'] or 0))
        grouped.setdefault(row['platform'], set()).add(row['job_key'])
    return max_id, grouped


def _eval_jobs(platform, job_keys, run_id, today):
    if not job_keys:
        return 0, 0
    keys = tuple(job_keys)
    marks = ','.join(['%s'] * len(keys))
    rows = query(f"""
        SELECT j.*, c.tier AS city_tier, c.in_scope AS city_in_scope
        FROM dwd_job j
        LEFT JOIN dim_city c ON c.city_name = j.city_name
        WHERE j.platform = %s AND j.job_type = '实习' AND """ + ACTIVE_JOB_SQL.format(alias='j') + f"""
          AND j.job_key IN ({marks})
    """, (platform,) + keys)
    evaluated = [evaluate(row, today) for row in rows]
    if not evaluated:
        return 0, 0
    params = [
        (run_id, today) + tuple(row[c] for c in COLUMNS if c not in ('run_id', 'batch_date'))
        for row in evaluated
    ]
    with connect() as conn:
        with conn.cursor() as cur:
            cur.executemany(EVAL_UPSERT, params)
        conn.commit()
    passed = sum(1 for row in evaluated if row['pass_flag'] == 1)
    return len(evaluated), passed


def recompute_ranks(run_id):
    execute("""
        UPDATE ads_job_eval e
        JOIN (
          SELECT id, ROW_NUMBER() OVER (
              ORDER BY score DESC, salary_daily DESC, last_seen_date DESC
          ) AS rn
          FROM ads_job_eval
          WHERE run_id = %s AND pass_flag = 1
        ) t ON t.id = e.id
        SET e.rank_no = t.rn
    """, (run_id,))


class RealtimeEvaluator(threading.Thread):
    """后台线程：每隔几秒把新入库的 ODS 行增量评估进同一个 run_id。"""

    def __init__(self, run_id, poll_seconds=6, since_id=None, quiet=False):
        super().__init__(daemon=True)
        self.run_id = run_id
        self.poll_seconds = poll_seconds
        self.quiet = quiet
        self.stop_event = threading.Event()
        self.today = date.today()
        self.watermark = since_id if since_id is not None else query(
            'SELECT COALESCE(MAX(last_log_id), 0) AS m FROM dwd_job')[0]['m']
        self.total = 0
        self.passed = 0

    def poll_once(self):
        max_id, grouped = _new_rows(self.watermark)
        if not grouped:
            self.watermark = max_id
            return 0
        changed = passed = 0
        for platform, keys in grouped.items():
            count, ok = _eval_jobs(platform, keys, self.run_id, self.today)
            changed += count
            passed += ok
        if changed:
            recompute_ranks(self.run_id)
        self.watermark = max_id
        self.total += changed
        self.passed += passed
        if not self.quiet:
            print('[实时] 新增/更新 %d 个岗位，其中通过 %d' % (changed, passed), flush=True)
        return changed

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.poll_once()
            except Exception as exc:
                print('[实时] 评估失败：%s' % exc, flush=True)
            self.stop_event.wait(self.poll_seconds)

    def stop(self):
        """停止轮询，并把剩余新增批次处理完。"""
        self.stop_event.set()
        self.join(timeout=60)
        while True:
            try:
                if not self.poll_once():
                    break
            except Exception as exc:
                print('[实时] 收尾评估失败：%s' % exc, flush=True)
                break
            time.sleep(0.5)
        return self.total, self.passed
