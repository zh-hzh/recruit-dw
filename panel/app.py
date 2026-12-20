# -*- coding: utf-8 -*-
"""FastAPI 本地复核面板：读最新 ADS 运行，确认/跳过岗位，写投递记录。"""

from __future__ import annotations

import os
import queue
import re
import subprocess
import sys
import threading
import time
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

from common.browser_session import (
    BOSS_PORT, BOSS_PROFILE, SHIXISENG_PORT, SHIXISENG_PROFILE, open_url,
)
from common.config import ACTIVE_JOB_SQL
from common.db import connect, execute, query
from config.greeting import build_greeting

BASE_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BASE_DIR.parent
AUTO_APPLY = (os.getenv('JOB_MATCH_AUTO_APPLY') or '1').strip().lower() not in ('0', 'false')
APPLY_MODULES = {
    'boss': 'process.run_boss_apply',
    'shixiseng': 'process.run_shixiseng_apply',
}

app = FastAPI(title='Job Match ADS Panel')

_apply_queue = queue.Queue()
_apply_thread = None
_apply_lock = threading.Lock()
_apply_queued = set()


def _apply_worker():
    """后台串行执行投递，避免同一个浏览器 profile 被并发打开。"""
    while True:
        platform, app_id = _apply_queue.get()
        try:
            module = APPLY_MODULES.get(platform)
            if not module:
                continue
            print('[auto-apply] 开始 %s id=%s' % (platform, app_id), flush=True)
            subprocess.run(
                [sys.executable, '-m', module, '--id', str(app_id)],
                cwd=str(PROJECT_ROOT), timeout=900,
            )
            print('[auto-apply] 结束 %s id=%s' % (platform, app_id), flush=True)
        except Exception as exc:
            print('[auto-apply] 失败 %s id=%s: %s' % (platform, app_id, exc), flush=True)
        finally:
            with _apply_lock:
                _apply_queued.discard(app_id)
            _apply_queue.task_done()


def enqueue_apply(platform, app_id):
    """确认/重试后自动投递；返回是否已入队。"""
    global _apply_thread
    if not AUTO_APPLY or not app_id:
        return False
    with _apply_lock:
        if app_id in _apply_queued:
            return False
        _apply_queued.add(app_id)
        if _apply_thread is None or not _apply_thread.is_alive():
            _apply_thread = threading.Thread(target=_apply_worker, daemon=True)
            _apply_thread.start()
    _apply_queue.put((platform, app_id))
    return True


@app.on_event('startup')
def _keep_wsl_awake():
    """面板开着的时候让 WSL 和 MySQL 保持醒着，面板关掉后自然恢复休眠。

    WSL 默认空闲约 60 秒就把整个发行版关掉，MySQL 跟着停；下次点按钮要花约 10 秒
    「开机」，表现就是按钮反应慢。这里用一个常驻的 wsl 会话兜住：面板进程活着
    就一直在，面板退出后续不上，WSL 按默认策略自己睡。
    """
    if sys.platform != 'win32' or os.getenv('JOB_MATCH_WSL_KEEPALIVE') == '0':
        return

    def _loop():
        while True:
            try:
                subprocess.run(
                    ['wsl.exe', '-d', 'Ubuntu', '-u', 'root', '-e', 'sleep', '20'],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL, timeout=40, check=False,
                )
            except Exception:
                time.sleep(20)

    threading.Thread(target=_loop, daemon=True, name='wsl-keepalive').start()


@app.on_event('startup')
def _resume_pending_apply():
    """面板重启后把仍处于待投递/待打招呼的记录重新入队，避免队列丢失后卡住。"""
    if not AUTO_APPLY:
        return
    try:
        rows = query("""
            SELECT id, platform FROM ads_application
            WHERE status IN ('待投递', '待打招呼')
            ORDER BY id
        """)
    except Exception as e:
        # 数据库暂时没起来时不要让整个面板启动失败，页面里会提示具体错误
        print('[panel] 启动恢复跳过：%s' % e, flush=True)
        return
    for row in rows:
        enqueue_apply(row['platform'], row['id'])


class ConfirmBody(BaseModel):
    note: str | None = None


class FailBody(BaseModel):
    error_msg: str | None = None


class ResultBody(BaseModel):
    result: str


class ReadBody(BaseModel):
    read_state: str


class JobStateBody(BaseModel):
    job_state: str


# 回填内容的合法取值：状态（对方回应/推进阶段）与已读标记
# 实习僧的「投递反馈」是 已投递 → 被查看 → 初筛 → 笔试 → 面试 → 录用，
# 所以阶段值比 BOSS 多初筛/笔试；录用两边都可能有。
RESULT_STATUSES = ('已回复', '初筛', '笔试', '已约面', '录用', '已拒绝')
# 允许继续推进的起点：真的发出去过、且还没到失败/忽略/结束
RESULT_FROM_STATUSES = ('已打招呼', '已投递', '已回复', '初筛', '笔试', '已约面')


class OpenJobBody(BaseModel):
    url: str


@app.post('/api/open-job')
def open_job(body: OpenJobBody):
    """用自动化 profile 的浏览器打开岗位，和投递共用同一份登录 cookie。"""
    url = (body.url or '').strip()
    host = urlparse(url).netloc.lower()
    if host.endswith('zhipin.com'):
        profile, port = BOSS_PROFILE, BOSS_PORT
    elif host.endswith('shixiseng.com'):
        profile, port = SHIXISENG_PROFILE, SHIXISENG_PORT
    else:
        raise HTTPException(status_code=400, detail='不支持的岗位链接')
    if not open_url(profile, port, url):
        raise HTTPException(status_code=500, detail='没有找到可用的浏览器')
    return {'ok': True}


def _latest_run():
    rows = query("""
        SELECT run_id, batch_date, MAX(created_at) AS created_at,
               COUNT(*) AS total,
               SUM(pass_flag = 1) AS passed,
               SUM(needs_manual = 1) AS manual
        FROM ads_job_eval
        GROUP BY run_id, batch_date
        ORDER BY created_at DESC, run_id DESC
        LIMIT 1
    """)
    return rows[0] if rows else None


def _latest_eval(platform, job_key):
    """取该岗位最新一次评估，不限定 run，保证跨批次未处理岗位仍能确认。"""
    rows = query("""
        SELECT e.*, j.jd_text, j.hr_gender
        FROM ads_job_eval e
        LEFT JOIN dwd_job j
          ON j.platform = e.platform AND j.job_key = e.job_key
        WHERE e.platform = %s AND e.job_key = %s
        ORDER BY e.created_at DESC, e.id DESC
        LIMIT 1
    """, (platform, job_key))
    return rows[0] if rows else None


def _pool_counts():
    """待处理池：每个岗位取最新评估，排除已有投递记录的岗位。

    拆成两组数字：`total/passed/manual` 只算**在架**（7 天内观测到且平台没标下线），
    `expired` 是其中已失效的条数。面板默认只显示在架，失效的收进「显示已失效」开关。
    失效与否随阈值变化，所以不落列、每次查询现算（和当年删掉的 dwd_job.is_active 同理）。
    """
    rows = query("""
        WITH latest AS (
          SELECT e.platform, e.job_key, e.pass_flag, e.needs_manual,
                 ROW_NUMBER() OVER (
                   PARTITION BY e.platform, e.job_key
                   ORDER BY e.created_at DESC, e.id DESC
                 ) AS rn
          FROM ads_job_eval e
        ),
        pool AS (
          SELECT l.platform, l.job_key, l.pass_flag, l.needs_manual,
                 CASE WHEN j.platform IS NULL THEN 1
                      WHEN %s THEN 1 ELSE 0 END AS active
          FROM latest l
          LEFT JOIN ads_application a
            ON a.platform = l.platform AND a.job_key = l.job_key
          LEFT JOIN dwd_job j
            ON j.platform = l.platform AND j.job_key = l.job_key
          WHERE l.rn = 1
            AND (l.pass_flag = 1 OR l.needs_manual = 1)
            AND a.id IS NULL
        )
        SELECT COALESCE(SUM(active), 0) AS total,
               COALESCE(SUM(active = 1 AND pass_flag = 1), 0) AS passed,
               COALESCE(SUM(active = 1 AND needs_manual = 1), 0) AS manual,
               COALESCE(SUM(active = 0), 0) AS expired
        FROM pool
    """ % ACTIVE_JOB_SQL.format(alias='j'))
    return rows[0] if rows else {'total': 0, 'passed': 0, 'manual': 0, 'expired': 0}


def _application(platform, job_key):
    rows = query(
        'SELECT * FROM ads_application WHERE platform = %s AND job_key = %s',
        (platform, job_key),
    )
    return rows[0] if rows else None


def _serialize(row):
    out = {}
    for key, value in row.items():
        if isinstance(value, Decimal):
            out[key] = float(value)
        elif isinstance(value, datetime):
            out[key] = value.strftime('%Y-%m-%d %H:%M:%S')
        elif isinstance(value, date):
            out[key] = value.isoformat()
        else:
            out[key] = value
    return out


def _write_application(row, status, note=None, greeting=None):
    existing = _application(row['platform'], row['job_key'])
    if existing and existing['status'] in ('已投递', '已打招呼', '面试', '结束'):
        raise HTTPException(status_code=409, detail='该岗位已投递或已打招呼，不能重复操作')

    sql = """
        INSERT INTO ads_application
          (platform, job_key, pool_batch_date, pool_run_id, title, company,
           city_name, url, salary_raw, score, status, source, greeting_text,
           confirmed_at, last_action_at, note)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'manual', %s,
                NOW(), NOW(), %s)
        ON DUPLICATE KEY UPDATE
          pool_batch_date = VALUES(pool_batch_date),
          pool_run_id = VALUES(pool_run_id),
          title = VALUES(title),
          company = VALUES(company),
          city_name = VALUES(city_name),
          url = VALUES(url),
          salary_raw = VALUES(salary_raw),
          score = VALUES(score),
          status = VALUES(status),
          greeting_text = VALUES(greeting_text),
          confirmed_at = NOW(),
          last_action_at = NOW(),
          note = VALUES(note)
    """
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, (
                row['platform'], row['job_key'], row['batch_date'], row['run_id'],
                row['title'], row['company'], row['city_name'], row['url'],
                row['salary_raw'], row['score'], status, greeting, note,
            ))
        conn.commit()
    return _application(row['platform'], row['job_key'])


@app.get('/')
def index():
    return FileResponse(BASE_DIR / 'index.html')


@app.get('/api/meta')
def meta():
    run = _latest_run()
    pool = _pool_counts()
    counts = query(
        'SELECT status, COUNT(*) AS c FROM ads_application GROUP BY status'
    )
    return {
        'run': _serialize(run) if run else None,
        'pool': {
            'total': int(pool['total'] or 0),
            'passed': int(pool['passed'] or 0),
            'manual': int(pool['manual'] or 0),
            'expired': int(pool['expired'] or 0),
        },
        'application_counts': {r['status']: int(r['c']) for r in counts},
        'backfill_count': _backfill_count(),
        'auto_apply': AUTO_APPLY,
    }


# 平台不给投递结果接口，结果只能人回去看。这两个阈值只用于「提醒」，不改任何数据：
# 发出 5 天还是未读（对方可能已经看过），或发出 10 天仍停在待结果。
BACKFILL_UNREAD_DAYS = 5
BACKFILL_STALE_DAYS = 10


def _backfill_where():
    return (
        "a.status IN ('已打招呼', '已投递') AND ("
        f"DATEDIFF(CURDATE(), a.applied_at) >= {BACKFILL_STALE_DAYS} OR "
        f"(a.read_state = '未读' AND DATEDIFF(CURDATE(), a.applied_at) >= {BACKFILL_UNREAD_DAYS}))"
    )


def _backfill_count():
    row = query(
        f'SELECT COUNT(*) AS c FROM ads_application a WHERE {_backfill_where()}'
    )[0]
    return int(row['c'] or 0)


@app.get('/api/funnel')
def funnel(weeks: int = 8):
    """周漏斗：平台 × 周的合计。读 ADS 自身汇总表，不碰 DWD/ODS。"""
    rows = query(
        """
        SELECT week_start, platform,
               SUM(pool_cnt) AS pool, SUM(confirmed_cnt) AS confirmed,
               SUM(sent_cnt) AS sent, SUM(read_cnt) AS rd,
               SUM(replied_cnt) AS replied, SUM(screen_cnt) AS scr,
               SUM(written_cnt) AS wr, SUM(interview_cnt) AS itv,
               SUM(offer_cnt) AS ofr, SUM(rejected_cnt) AS rejected,
               SUM(closed_cnt) AS closed, SUM(no_reply_cnt) AS no_reply,
               SUM(unread_no_reply_cnt) AS unread_no_reply
          FROM ads_apply_funnel_week
         GROUP BY week_start, platform
         ORDER BY week_start DESC, platform
        """
    )
    data = [_serialize(r) for r in rows]
    week_list = sorted({str(r['week_start']) for r in data}, reverse=True)[:max(weeks, 1)]
    data = [r for r in data if str(r['week_start']) in week_list]
    fields = ('pool', 'confirmed', 'sent', 'rd', 'replied', 'scr', 'wr', 'itv',
              'ofr', 'rejected', 'closed', 'no_reply', 'unread_no_reply')
    total = {k: sum(int(r.get(k) or 0) for r in data) for k in fields}
    # 已读没回 = 真没回 − 未读没回：两个平台都成立（阶段推进会自动补「已读」）
    total['read_no_reply'] = total['no_reply'] - total['unread_no_reply']
    backfill = query(
        f"""
        SELECT a.id, a.platform, a.company, a.title, a.status, a.read_state,
               a.applied_at, DATEDIFF(CURDATE(), a.applied_at) AS days
          FROM ads_application a
         WHERE {_backfill_where()}
         ORDER BY a.applied_at
         LIMIT 30
        """
    )
    return {
        'weeks': week_list,
        'items': data,
        'total': total,
        'backfill': {
            'count': _backfill_count(),
            'unread_days': BACKFILL_UNREAD_DAYS,
            'stale_days': BACKFILL_STALE_DAYS,
            'items': [_serialize(r) for r in backfill],
        },
    }


@app.get('/api/jobs')
def jobs(filter: str = 'todo', run_id: str | None = None, include_expired: bool = False):
    run = _latest_run()
    if not run:
        return {'run': None, 'items': []}

    # 每个岗位只取最新一次评估；不按 run 过滤，未处理的旧岗位不会因为
    # 新 run 出现而从面板消失。
    where = ['l.rn = 1', '(l.pass_flag = 1 OR l.needs_manual = 1)']
    if filter == 'todo':
        where.append('a.id IS NULL')
        # 默认只看在架：失效岗位（平台标下线 / 超阈值没再观测到）收进开关里。
        # dwd_job 没有这行时按「未知」处理照常显示，避免数据缺口被误当失效。
        if not include_expired:
            where.append('(j.platform IS NULL OR (%s))' % ACTIVE_JOB_SQL.format(alias='j'))
    elif filter == 'handled':
        # 已处理只留在队列中的（待投递/待打招呼）和失败的；完成/忽略的看历史。
        # 这里不过滤失效：已确认/已投递的岗位即使下线也要留在队列里收尾（问题记录 98）。
        where.append("a.status IN ('待投递', '待打招呼', '失败')")

    rows = query("""
        WITH latest AS (
          SELECT e.*,
                 ROW_NUMBER() OVER (
                   PARTITION BY e.platform, e.job_key
                   ORDER BY e.created_at DESC, e.id DESC
                 ) AS rn
          FROM ads_job_eval e
        )
        SELECT l.*, a.id AS application_id, a.status AS application_status,
               a.greeting_text, a.applied_at, a.error_msg,
               CASE WHEN j.platform IS NULL THEN NULL
                    WHEN %s THEN 1 ELSE 0 END AS is_active,
               DATEDIFF(CURDATE(), j.last_seen_date) AS stale_days,
               j.last_seen_date
        FROM latest l
        LEFT JOIN ads_application a
          ON a.platform = l.platform AND a.job_key = l.job_key
        LEFT JOIN dwd_job j
          ON j.platform = l.platform AND j.job_key = l.job_key
        WHERE %s
        ORDER BY l.pass_flag DESC, l.needs_manual ASC, l.score DESC, l.created_at DESC
    """ % (ACTIVE_JOB_SQL.format(alias='j'), ' AND '.join(where)))
    return {'run': _serialize(run), 'items': [_serialize(r) for r in rows]}


# 疑似重复投递：平台把同一岗位下架后重发会换 job_key，唯一键拦不住，
# 于是同一个岗会投两次、只回来一封拒信，事后分不清是哪条。
# 这里只做提醒，不阻止：同平台 + 同公司 + 同城 + 标题去掉括号里的岗位编号后相同。
DUP_STATUSES = ('待投递', '待打招呼', '已打招呼', '已投递', '已回复', '已约面', '已拒绝')


def _norm_title(title):
    """去掉括号里的岗位编号（A41089 / 能源云数仓方向 等）与空白，只留主标题。"""
    return re.sub(r'\s+', '', re.sub(r'[（(][^（()）]*[)）]', '', title or '')).lower()


@app.get('/api/duplicates')
def duplicates(platform: str, job_key: str):
    row = _latest_eval(platform, job_key)
    if not row:
        return {'items': []}
    target = _norm_title(row['title'])
    rows = query("""
        SELECT id, title, status, applied_at, created_at
        FROM ads_application
        WHERE platform = %s AND company = %s AND city_name = %s
          AND job_key <> %s AND status IN %s
    """, (platform, row['company'], row['city_name'], job_key, DUP_STATUSES))
    items = []
    for r in rows:
        if _norm_title(r['title']) != target:
            continue
        when = r['applied_at'] or r['created_at']
        items.append({
            'id': r['id'],
            'title': r['title'],
            'status': r['status'],
            'applied_at': when.strftime('%Y-%m-%d %H:%M') if when else None,
            'days_since': (datetime.now() - when).days if when else None,
        })
    return {'items': items}


@app.post('/api/jobs/{platform}/{job_key}/confirm')
def confirm(platform: str, job_key: str, body: ConfirmBody):
    row = _latest_eval(platform, job_key)
    if not row:
        raise HTTPException(status_code=404, detail='没有该岗位的评估结果')
    if not (row['pass_flag'] == 1 or row['needs_manual'] == 1):
        raise HTTPException(status_code=400, detail='该岗位未通过筛选')
    greeting = build_greeting(row) if row['platform'] == 'boss' else None
    status = '待打招呼' if row['platform'] == 'boss' else '待投递'
    app_row = _write_application(row, status, body.note, greeting)
    auto_apply = enqueue_apply(row['platform'], app_row['id'])
    return {
        'application': _serialize(app_row),
        'greeting': greeting,
        'need_greeting': row['platform'] == 'boss',
        'auto_apply': auto_apply,
    }


@app.post('/api/jobs/{platform}/{job_key}/skip')
def skip(platform: str, job_key: str, body: ConfirmBody):
    row = _latest_eval(platform, job_key)
    if not row:
        raise HTTPException(status_code=404, detail='没有该岗位的评估结果')
    app_row = _write_application(row, '已忽略', body.note, None)
    return {'application': _serialize(app_row)}


@app.get('/api/applications')
def applications(status: str | None = None):
    # 已完成/已忽略的行也要能看出「多久没再见到这个岗位」：
    # 投递过的岗位不会再出现在待处理里，只能靠这里补 stale_days（口径与待处理页一致）。
    sql = """
        SELECT a.*,
               DATEDIFF(CURDATE(), d.last_seen_date) AS stale_days,
               CASE WHEN d.platform IS NULL THEN NULL
                    WHEN %s THEN 1 ELSE 0 END AS is_active
        FROM ads_application a
        LEFT JOIN dwd_job d
               ON d.platform = a.platform AND d.job_key = a.job_key
    """ % ACTIVE_JOB_SQL.format(alias='d')
    params = ()
    if status:
        sql += ' WHERE a.status = %s'
        params = (status,)
    # 按「最近一次操作」倒序：标记已读/改阶段/标下线的记录立刻浮到最上面，
    # 没动过的按投递时间排。不能用 updated_at——迁移回填会把它刷成同一时刻（031/036）。
    sql += ' ORDER BY a.last_action_at DESC, a.applied_at DESC, a.id DESC'
    return [_serialize(r) for r in query(sql, params)]


@app.post('/api/applications/{app_id}/applied')
def mark_applied(app_id: int):
    with connect() as conn:
        with conn.cursor() as cur:
            affected = cur.execute(
                "UPDATE ads_application SET status = '已投递', applied_at = NOW(), "
                "last_action_at = NOW() WHERE id = %s",
                (app_id,),
            )
        conn.commit()
    if not affected:
        raise HTTPException(status_code=404, detail='投递记录不存在')
    return {'ok': True}


@app.post('/api/applications/{app_id}/greeted')
def mark_greeted(app_id: int):
    with connect() as conn:
        with conn.cursor() as cur:
            affected = cur.execute(
                "UPDATE ads_application SET status = '已打招呼', applied_at = NOW(), "
                "last_action_at = NOW() WHERE id = %s",
                (app_id,),
            )
        conn.commit()
    if not affected:
        raise HTTPException(status_code=404, detail='打招呼记录不存在')
    return {'ok': True}


@app.post('/api/applications/{app_id}/failed')
def mark_failed(app_id: int, body: FailBody):
    with connect() as conn:
        with conn.cursor() as cur:
            affected = cur.execute(
                "UPDATE ads_application SET status = '失败', error_msg = %s, "
                "last_action_at = NOW() WHERE id = %s",
                (body.error_msg or '未知错误', app_id),
            )
        conn.commit()
    if not affected:
        raise HTTPException(status_code=404, detail='投递记录不存在')
    return {'ok': True}


@app.post('/api/applications/{app_id}/result')
def mark_result(app_id: int, body: ResultBody):
    """回填对方回应或推进阶段：已回复 / 初筛 / 笔试 / 已约面 / 录用 / 已拒绝。

    只允许从「已发出」的状态往前进，避免把没投出去的记录标成有结果。
    """
    if body.result not in RESULT_STATUSES:
        raise HTTPException(status_code=400, detail='result 只能是 ' + '/'.join(RESULT_STATUSES))
    affected = execute(
        "UPDATE ads_application SET status = %s, read_state = '已读', "
        "applied_at = COALESCE(applied_at, NOW()), last_action_at = NOW() "
        "WHERE id = %s AND status IN %s",
        (body.result, app_id, RESULT_FROM_STATUSES),
    )
    if not affected:
        raise HTTPException(status_code=400, detail='只有已发出的记录可以回填结果')
    return {'ok': True}


@app.post('/api/applications/{app_id}/undo')
def undo_result(app_id: int):
    """撤销回填：把阶段退回到「已发出待结果」，用于点错一个阶段。

    退回后 read_state 保留（对方看过就是看过，与阶段无关）。
    """
    rows = query('SELECT platform, status FROM ads_application WHERE id = %s', (app_id,))
    if not rows:
        raise HTTPException(status_code=404, detail='投递记录不存在')
    if rows[0]['status'] not in RESULT_STATUSES:
        raise HTTPException(status_code=400, detail='只有回填过阶段的结果可以撤销')
    back = '已打招呼' if rows[0]['platform'] == 'boss' else '已投递'
    affected = execute(
        "UPDATE ads_application SET status = %s, last_action_at = NOW() WHERE id = %s",
        (back, app_id),
    )
    if not affected:
        raise HTTPException(status_code=400, detail='撤销失败')
    return {'ok': True, 'status': back}


@app.post('/api/applications/{app_id}/read')
def mark_read(app_id: int, body: ReadBody):
    """回填对方是否已读（BOSS 能直接看到，实习僧没有这个信号）。"""
    if body.read_state not in ('未读', '已读'):
        raise HTTPException(status_code=400, detail='read_state 只能是 未读/已读')
    affected = execute(
        "UPDATE ads_application SET read_state = %s, last_action_at = NOW() "
        "WHERE id = %s AND status IN ('已打招呼', '已投递', '已回复', '已约面', '已拒绝')",
        (body.read_state, app_id),
    )
    if not affected:
        raise HTTPException(status_code=400, detail='只有已发出的记录可以标记已读')
    return {'ok': True}


# 已发出之后才谈得上「岗位还在不在」
SENT_APP_STATUSES = ('已打招呼', '已投递', '已回复', '初筛', '笔试', '已约面', '录用', '已拒绝')


@app.post('/api/applications/{app_id}/job-state')
def mark_job_state(app_id: int, body: JobStateBody):
    """人工标记岗位是否还在架上。

    两个平台都能当场看到「已下线」（BOSS 岗位页、实习僧投递反馈的水印），
    人工值优先于 dwd_job 推断，重建漏斗时不会被推断覆盖。
    """
    if body.job_state not in ('已下线', '在架'):
        raise HTTPException(status_code=400, detail='job_state 只能是 已下线/在架')
    affected = execute(
        "UPDATE ads_application SET job_state_manual = %s, job_state = %s, "
        "last_action_at = NOW() WHERE id = %s AND status IN %s",
        (body.job_state, body.job_state, app_id, SENT_APP_STATUSES),
    )
    if not affected:
        raise HTTPException(status_code=400, detail='只有已发出的记录可以标记岗位状态')
    return {'ok': True}


@app.post('/api/applications/{app_id}/revoke')
def revoke(app_id: int):
    """撤销已确认但还没实际执行的任务，回到已忽略（可再重试）。"""
    affected = execute(
        "UPDATE ads_application SET status = '已忽略', error_msg = NULL, "
        "last_action_at = NOW() WHERE id = %s "
        "AND status IN ('待投递', '待打招呼', '失败')",
        (app_id,),
    )
    if not affected:
        raise HTTPException(status_code=400, detail='只有待处理或失败的记录可以撤销')
    return {'ok': True}


@app.post('/api/applications/{app_id}/apply')
def apply_pending(app_id: int):
    """把已确认但还停在待投递/待打招呼的记录重新加入队列。"""
    rows = query("""
        SELECT platform FROM ads_application
        WHERE id = %s AND status IN ('待投递', '待打招呼')
    """, (app_id,))
    if not rows:
        raise HTTPException(status_code=400, detail='只有待投递/待打招呼的记录可以投递')
    return {'ok': True, 'auto_apply': enqueue_apply(rows[0]['platform'], app_id)}


@app.post('/api/applications/{app_id}/retry')
def retry(app_id: int):
    rows = query('SELECT platform FROM ads_application WHERE id = %s', (app_id,))
    if not rows:
        raise HTTPException(status_code=404, detail='投递记录不存在')
    status = '待打招呼' if rows[0]['platform'] == 'boss' else '待投递'
    affected = execute(
        "UPDATE ads_application SET status = %s, error_msg = NULL, "
        "last_action_at = NOW() WHERE id = %s AND status IN ('失败', '已忽略')",
        (status, app_id),
    )
    if not affected:
        raise HTTPException(status_code=400, detail='只有失败或已忽略的记录可以重试')
    auto_apply = enqueue_apply(rows[0]['platform'], app_id)
    return {'ok': True, 'auto_apply': auto_apply}
