# -*- coding: utf-8 -*-
"""每日流水线：采集 → DWD → ADS，可选自动打开面板。

常用：
  python run_daily.py                    # 全量采集 + DWD + ADS
  python run_daily.py --skip-crawl       # 只跑 DWD + ADS（当天已经采集过）
  python run_daily.py --realtime         # 边采集边增量评估
  python run_daily.py --realtime --panel # 实时增量 + 采集前打开复核面板
  python run_daily.py --panel            # 跑完自动打开复核面板
  python run_daily.py --keywords 数据开发,ETL --cities 上海,杭州
  python run_daily.py --dry-run          # 只打印要执行的命令，不真正跑

说明：
- 采集矩阵：12 个关键词 × 7 个城市（两个平台相同，均不跑全国）。
- 组合按「最久没跑过」轮转：预算不够一轮跑完时，轮流补齐，不会永远只跑排头那几个。
  排头顺序仍代表优先级，只在「同样久没跑」的组合之间生效。
- BOSS 开跑前先查本地记录的限制期（data/state/crawl_state.json）：
  未到期直接跳过、一个请求都不发；到期后才正常采，避免在刑期里反复请求把解封时间越推越晚。
  详情降级冷却（详情接口给不出 jobInfo）不算限制期：只暂停详情，列表照采，后续组合也不跳过。
- BOSS 每天请求硬预算 1000 次（实测 1093 / 1243 / 1293 次触发限制，留约 90 余量），
  城市页数配额（上海/徐州 10 页，南京/苏州/杭州 9 页，无锡/常州 7 页）决定覆盖深度，
  不再用软停止——历史原文验证过它会截掉 15%~30% 的实习岗。
- BOSS 组合跑完后用当日剩余额度补抓：按列表行补「今天出现过、但还没有详情行」的岗位
  （`run_crawl.py --backfill`）。DWD 只读详情，漏掉的详情等于当天没有观测，
  补抓才能保证「发现的实习岗都有观测」。
- 数据库中 WSL MySQL 未启动时，脚本会尝试拉起并常驻 WSL，避免采集途中 MySQL 停掉。
- 每条采集失败不会中断整体流程，最后统一汇总失败项。
- `--realtime` 只做增量评估和面板刷新，不会自动投递。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = sys.executable

# 顺序即优先级：数仓方向打头，预算被切断时先保住最对口的岗位。
DEFAULT_KEYWORDS = (
    '数据开发', '数仓开发', '数据仓库', '大数据开发',
    '数据平台', '数据中台', 'ETL', '数据工程',
    '数据研发', '数据应用开发', '数据治理', '数据集成',
)

# 城市按「去那里的意愿 + 供给量」排：上海是岗位大头，徐州是住家，杭州放最后。
CITY_ORDER = ('上海', '徐州', '南京', '苏州', '无锡', '常州', '杭州')
# BOSS 不跑全国：全国组三天全是接口无响应，等于白烧预算，周边城市已经覆盖。
# 实习僧 12-19 起也不跑全国：全国组占 10% 抓取量（661 次详情 / 259 个岗位），
# 但返回的是北京 217、成都 42 等范围外城市 + 288 条 city='全国' 的脏值，
# 全被城市门拒掉，等于用有效额度换无效覆盖。
PLATFORM_CITIES = {
    'boss': CITY_ORDER,
    # 实习僧保留「全国」：12-19 停过一天，12-20 恢复——全国组 259 个岗位里 79 个是上海、
    # 13 个杭州、4 个南京，约 100 个落在目标城市（其余北京/广州/深圳被城市门拒），
    # 停掉等于每天丢约 60 个可投岗位。深翻上限仍按 SX_CITY_MAX_PAGES。
    'shixiseng': CITY_ORDER + ('全国',),
}
# 单组翻页硬上限 = 该城市的请求配额，翻满即停。
# 12-14 / 12-16 的原文逐页统计过：软停止「连续 N 页新增实习岗少」会截掉 15%~30% 的实习岗
# （12-14 的 103 个深翻组合漏 66 条，12-16 的 51 个组合漏 112 条，且 37/103、42/51 的组合
# 在连 3 页 0 实习之后还有实习岗），所以 BOSS 不再用软停止，改为城市配额 + 日预算 1000 兜底。
CITY_MAX_PAGES = {'上海': 10, '徐州': 10, '南京': 9, '苏州': 9, '杭州': 9, '无锡': 7, '常州': 7}
DEFAULT_CITY_MAX_PAGES = 7
# 实习僧的城市页数配额（12-19 起）：实习僧没有 BOSS 那种日预算硬约束，成本是时间；
# 停掉「全国」组后把这部分额度给供给大的三个城市深翻（3 → 5 页），
# 其余四城保持 3 页。每页 1 次列表请求 + 最多 20 次详情请求，
# 所以「5 页」= 单组合最多 100 个岗位（现在 3 页是 60 个）。
SX_CITY_MAX_PAGES = {'上海': 5, '杭州': 5, '南京': 5}
# 预算算法：7 城 × 12 词翻满 = 732 次列表 + 每天约 160~170 次详情 ≈ 900，
# 留约 100 次给失败重试与试探。实测 1093 / 1243 / 1293 次触发 403，1000 在安全线内。
BOSS_DAILY_BUDGET = 1000


def _split(value, default):
    if not value:
        return list(default)
    return [p.strip() for p in value.replace('，', ',').split(',') if p.strip()]


def run(cmd, env=None, dry_run=False):
    """执行一条命令并实时转发输出，返回退出码；dry_run 时只打印。"""
    print('\n$ ' + ' '.join(str(c) for c in cmd), flush=True)
    if dry_run:
        return 0
    child_env = os.environ.copy()
    child_env['PYTHONUNBUFFERED'] = '1'
    child_env['PYTHONIOENCODING'] = 'utf-8'
    if env:
        child_env.update(env)
    # 用管道显式接管子进程输出，避免 PyCharm 控制台句柄无效时子进程
    # 在启动阶段报 init_sys_streams: can't initialize sys standard streams。
    proc = subprocess.Popen(
        cmd, cwd=str(ROOT), env=child_env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding='utf-8', errors='replace', bufsize=1,
    )
    try:
        if proc.stdout:
            for line in proc.stdout:
                print(line, end='', flush=True)
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        raise
    return proc.wait()


def db_ok():
    try:
        from common.db import query
        query('SELECT 1')
        return True
    except Exception:
        return False


def boss_used_today():
    """今天 BOSS 已发出的请求数（列表 + 详情，含失败与试探）。

    预算按「当天累计」算而不是「单轮」：12-16 事故就是单日 1293 次触发限制，
    一天跑两轮各 1000 次，累计就翻倍了。失败请求也算——Boss 那边不区分是不是有数据。
    """
    try:
        from common.db import query
        rows = query("""
            SELECT COUNT(*) AS n FROM ods_crawl_log
            WHERE platform = 'boss' AND DATE(fetched_at) = CURDATE()
        """)
        return int(rows[0]['n'] or 0) if rows else 0
    except Exception as exc:
        print('[BOSS] 读取今日已用请求数失败（%s），按 0 计' % exc, flush=True)
        return 0


def keep_wsl(distro, dry_run=False):
    """起一个 sleep 进程占住 WSL，避免采集途中 Ubuntu 自动退出。"""
    if dry_run:
        return
    try:
        subprocess.Popen(
            ['wsl', '-d', distro, '-u', 'root', '-e', 'sleep', '86400'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        pass


def ensure_mysql(distro, dry_run=False):
    if dry_run:
        return True
    # 先占住 WSL：即使 MySQL 已经启动，没有常驻进程时 WSL 也会在空闲后退出，
    # 采集途中 MySQL 会跟着停掉。
    keep_wsl(distro)
    if db_ok():
        return True
    print('[db] MySQL 未连通，尝试启动 WSL(%s) 里的 MySQL...' % distro, flush=True)
    try:
        subprocess.run(
            ['wsl', '-d', distro, '-u', 'root', '-e', 'bash', '-lc',
             'systemctl start mysql'],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        pass
    keep_wsl(distro)
    for _ in range(30):
        time.sleep(1)
        if db_ok():
            print('[db] MySQL 已连通', flush=True)
            return True
    print('[db] MySQL 仍连不上，请先打开 Ubuntu 执行: sudo systemctl start mysql；'
          '仍失败执行 wsl --shutdown 后重试', flush=True)
    return False


def _read_stats(path, dry_run=False):
    """读 run_crawl 写出的统计文件；读不到就返回空 dict（不影响主流程）。"""
    if dry_run:
        return {}
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


def boss_gate(now=None):
    """BOSS 前置门禁：本地记录的限制期没到期就返回 False（一个请求都不发）。

    封禁页会给出「将于 X 恢复正常」，采集撞到时已写进本地状态；
    这里只是读一下，不产生任何网络请求。
    降级冷却（详情接口给不出 jobInfo）同样写在本地状态里，但只停详情：
    列表接口不受影响，所以这里放行，交给 crawler 自己跳过详情。
    """
    from common.block_state import (
        clear_block, get_block_reason, get_block_until, set_detail_pause)

    now = now or datetime.now()
    until = get_block_until('boss')
    if not until:
        return True
    reason = get_block_reason('boss')
    if '降级' in reason:
        # 旧版本把详情降级冷却写进了限制期：迁到详情冷却，列表照常采
        set_detail_pause('boss', until, reason)
        clear_block('boss')
        print('\n[BOSS] 本地记录的是详情降级冷却（到 %s），只暂停详情，列表照常采集'
              % until.strftime('%Y-%m-%d %H:%M'), flush=True)
        return True
    if until > now:
        left = until - now
        print('\n[BOSS] 账号限制中：%s 才恢复（还剩 %d 小时 %d 分），'
              '本次跳过 BOSS，不发任何请求'
              % (until.strftime('%Y-%m-%d %H:%M'), left.seconds // 3600,
                 (left.seconds % 3600) // 60), flush=True)
        return False
    clear_block('boss')
    print('\n[BOSS] 上次记录的限制已于 %s 到期，恢复正常采集'
          % until.strftime('%Y-%m-%d %H:%M'), flush=True)
    return True


def crawl(keywords, cities_override, boss_limit, sx_limit, sx_max_pages, distro,
          dry_run=False, only=None):
    """按 城市 × 关键词 × 平台 跑采集，返回 (失败列表, 未执行组合数)。

    BOSS 与实习僧分两个线程并行：前者吃浏览器，后者吃网络请求，互不争用。
    平台内部串行，组合顺序按「最久没跑过」轮转：预算不够跑完一轮时，
    第二天先补欠得最久的组合，避免尾部组合永远轮不到。

    cities_override 为 None 时用各平台默认城市表（BOSS 无全国，实习僧含全国）。
    only 指定平台时只跑该平台（补采时用，避免另一个平台今天已跑过又重跑一遍）。
    """
    from common.block_state import mark_run, rotation_order

    plan = {p: list(cities_override) if cities_override else list(PLATFORM_CITIES[p])
            for p in ('boss', 'shixiseng')}
    if only:
        plan = {p: (cs if p == only else []) for p, cs in plan.items()}
    total = sum(len(cs) for cs in plan.values()) * len(keywords)
    state = {'done': 0}
    failures = []
    lock = threading.Lock()

    def one(platform, city, keyword, max_pages):
        with lock:
            state['done'] += 1
            seq = state['done']
        name = 'BOSS' if platform == 'boss' else '实习僧'
        print('\n[%d/%d] %s / %s %s（页数上限 %d）'
              % (seq, total, city, keyword, name, max_pages), flush=True)
        cmd = [PY, str(ROOT / 'run_crawl.py'), '--platform', platform,
               '--keyword', keyword, '--city', city, '--job-type', '实习', '--parse',
               '--max-pages', str(max_pages)]
        if platform == 'boss':
            cmd += ['--limit', str(boss_limit)]
            # 关掉软停止（阈值 0 = 永不触发），深度只由城市页数配额决定
            cmd += ['--min-new-per-page', '0']
        else:
            cmd += ['--limit', str(sx_limit)]
        stats_path = os.path.join(
            tempfile.gettempdir(), 'jm_stats_%s.json' % uuid.uuid4().hex)
        cmd += ['--stats-json', stats_path]
        rc = run(cmd, dry_run=dry_run)
        if rc != 0 and not dry_run and not db_ok():
            print('[db] 连接断开，重启 MySQL 后重试当前批次', flush=True)
            ensure_mysql(distro)
            rc = run(cmd)
        stats = _read_stats(stats_path, dry_run)
        if rc != 0:
            with lock:
                failures.append((platform, city, keyword, rc))
        return rc == 0, stats

    def run_platform(platform):
        name = 'BOSS' if platform == 'boss' else '实习僧'
        if not plan[platform]:
            return
        # 平台当日累计请求数：BOSS 按「当天累计」判异常，预算必须跨多次运行累计，
        # 否则一天跑两轮就会翻倍（12-16 就是单日 1293 次触发限制）。
        used = 0              # 本平台今日累计请求数
        blocked_streak = 0    # 连续「列表接口无响应」的组数，用来识别 403
        failed_streak = 0     # 连续非 0 退出（登录/网络）
        if platform == 'boss' and not boss_gate():
            return
        if platform == 'boss' and not dry_run:
            used = boss_used_today()
            if used:
                print('\n[BOSS] 今日已发出 %d 次请求（含此前失败的试探），'
                      '本轮剩余额度 %d' % (used, max(0, BOSS_DAILY_BUDGET - used)),
                      flush=True)
            if used >= BOSS_DAILY_BUDGET:
                print('[BOSS] 今日额度已用尽（%d/%d），本次跳过'
                      % (used, BOSS_DAILY_BUDGET), flush=True)
                return
        combos = [(c, k) for c in plan[platform] for k in keywords]
        combos = rotation_order(platform, combos)
        for city, keyword in combos:
            if platform == 'boss':
                cap = CITY_MAX_PAGES.get(city, DEFAULT_CITY_MAX_PAGES)
            else:
                # 实习僧按城市配额深翻，未登记的城市用 --max-pages 的值（默认 3）
                cap = SX_CITY_MAX_PAGES.get(city, sx_max_pages)
            if platform == 'boss' and used >= BOSS_DAILY_BUDGET:
                print('\n[%s] 今日请求已用 %d 次，达到预算 %d，停止剩余组合'
                      '（下次从最久没跑过的组合先补）' % (name, used, BOSS_DAILY_BUDGET),
                      flush=True)
                return
            ok, stats = one(platform, city, keyword, cap)
            used += int(stats.get('requests') or 0)
            blocked_streak = blocked_streak + 1 if stats.get('blocked') else 0
            failed_streak = 0 if ok else failed_streak + 1
            if ok:
                mark_run(platform, city, keyword)
            if stats.get('detail_paused'):
                # 降级只影响详情：列表已经采到了，剩余组合继续跑，只是跳过详情
                print('\n[%s] 详情降级，只暂停详情到 %s（列表照采，剩余组合继续）'
                      % (name, stats['detail_pause_until']), flush=True)
            if stats.get('blocked_until'):
                # 已经读到解封时间，没必要再撞两次去确认，直接停平台
                print('\n[%s] 账号受限，%s 恢复；停止剩余组合，今日已用 %d 次请求'
                      % (name, stats['blocked_until'], used), flush=True)
                return
            if platform == 'boss' and blocked_streak >= 3:
                print('\n[%s] 连续 3 组列表接口无响应（多半是 403 风控），'
                      '停止剩余组合；今日已用 %d 次请求' % (name, used), flush=True)
                return
            if failed_streak >= 2:
                print('\n[%s] 连续失败 2 次，停止该平台剩余组合（请检查登录/网络）' % name,
                      flush=True)
                return
        print('\n[%s] 组合跑完，今日累计 %d 次请求' % (name, used), flush=True)
        if platform == 'boss':
            # 组合阶段可能漏掉详情（降级响应/失败），列表表里却记着这些岗位。
            # 用当日剩余额度按列表行补一遍，保证「今天出现过的实习岗都有详情行」。
            # 降级响应会重试 1 次，一条候选最坏 2 次请求，所以候选上限按剩余额度一半预留。
            left = BOSS_DAILY_BUDGET - used
            cap = left // 2
            if cap <= 0:
                print('\n[BOSS] 剩余额度 %d 不够补抓（每条候选预留 2 次请求），跳过详情补抓'
                      % left, flush=True)
                return
            # 详情降级冷却期间补抓会被跳过，而补抓只认当天的列表行（隔天补不到），
            # 所以先等冷却到期再补：只等详情，列表采集早已完成，不影响其它组合。
            from common.block_state import get_detail_pause
            paused = get_detail_pause('boss')
            if paused:
                wait = max(0.0, (paused - datetime.now()).total_seconds()) + 5
                print('\n[BOSS] 详情冷却中（%s 恢复），等 %d 秒后补抓详情'
                      % (paused.strftime('%H:%M'), wait), flush=True)
                if not dry_run:
                    time.sleep(wait)
            print('\n[BOSS] 开始详情补抓（候选上限 %d，剩余额度 %d）'
                  % (cap, left), flush=True)
            stats_path = os.path.join(
                tempfile.gettempdir(), 'jm_stats_%s.json' % uuid.uuid4().hex)
            rc = run([PY, str(ROOT / 'run_crawl.py'), '--platform', 'boss',
                      '--backfill', '--parse', '--limit', str(cap),
                      '--stats-json', stats_path], dry_run=dry_run)
            stats = _read_stats(stats_path, dry_run)
            used += int(stats.get('requests') or 0)
            print('[BOSS] 补抓结束：候选 %d，成功 %d，失败 %d，今日累计 %d 次请求'
                  % (stats.get('backfill_candidates', 0), stats.get('detail_success', 0),
                     stats.get('detail_failed', 0), used), flush=True)
            if rc != 0:
                print('  ⚠ 补抓未正常完成（exit=%s），未补齐的岗位下次开跑会再补'
                      % rc, flush=True)
            if stats.get('blocked_until'):
                print('  ⚠ 补抓触发风控：%s 恢复，今日不再请求 BOSS'
                      % stats['blocked_until'], flush=True)

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(run_platform, ('boss', 'shixiseng')))
    return failures, total - state['done']


def main(argv=None):
    parser = argparse.ArgumentParser(description='每日流水线：采集 → DWD → ADS')
    parser.add_argument('--keywords', help='逗号分隔，默认内置 12 个（数仓方向优先）')
    parser.add_argument('--cities',
                        help='逗号分隔，覆盖两个平台的默认城市表；不传则 BOSS 跑 7 城、'
                             '实习僧跑 7 城 + 全国')
    parser.add_argument('--boss-limit', type=int, default=0,
                        help='BOSS 每个组合的详情上限，0=不限（默认抓全部实习岗）')
    parser.add_argument('--sx-limit', type=int, default=20, help='实习僧每页条数')
    parser.add_argument('--max-pages', type=int, default=3, help='实习僧最大页数')
    parser.add_argument('--skip-crawl', action='store_true', help='跳过采集')
    parser.add_argument('--platform', choices=['boss', 'shixiseng'],
                        help='只跑该平台（补采用；默认两个平台都跑）')
    parser.add_argument('--skip-dwd', action='store_true', help='跳过 DWD')
    parser.add_argument('--skip-ads', action='store_true', help='跳过 ADS')
    parser.add_argument('--realtime', action='store_true',
                        help='实时增量评估：采集继续跑，后台按新批次增量出分')
    parser.add_argument('--poll', type=int, default=6, help='实时模式轮询间隔秒数，默认 6')
    parser.add_argument('--panel', action='store_true',
                        help='自动打开复核面板；实时模式在采集开始前打开')
    parser.add_argument('--no-wsl', action='store_true', help='不自动拉起 WSL MySQL')
    parser.add_argument('--dry-run', action='store_true', help='只打印命令，不执行')
    parser.add_argument('--wsl-distro', default=os.getenv('JOB_MATCH_WSL_DISTRO', 'Ubuntu'),
                        help='WSL 发行版名称，默认 Ubuntu')
    args = parser.parse_args(argv)

    keywords = _split(args.keywords, DEFAULT_KEYWORDS)
    cities = _split(args.cities, None) if args.cities else None
    started = time.time()

    if not args.no_wsl:
        keep_wsl(args.wsl_distro, dry_run=args.dry_run)
        if not ensure_mysql(args.wsl_distro, dry_run=args.dry_run):
            return 2

    realtime = None
    realtime_enabled = args.realtime and not args.dry_run
    panel_opened = False
    if realtime_enabled:
        from process.realtime_eval import RealtimeEvaluator
        run_id = 'rt_' + datetime.now().strftime('%Y%m%d')
        realtime = RealtimeEvaluator(run_id, poll_seconds=args.poll)
        realtime.start()
        print('[实时] 评估线程已启动，run_id=%s' % run_id, flush=True)
        if args.panel:
            from process.run_ads_eval import open_panel
            open_panel()
            panel_opened = True
            print('[panel] 复核面板已打开，采集过程中新岗位会自动出现', flush=True)
        else:
            print('[实时] 如需边跑边确认，先运行 start_panel.bat，或加 --panel', flush=True)

    failures = []
    if not args.skip_crawl:
        failures, skipped = crawl(keywords, cities, args.boss_limit, args.sx_limit,
                                  args.max_pages, args.wsl_distro, dry_run=args.dry_run,
                                  only=args.platform)
        print('\n采集完成：失败 %d 个组合' % len(failures), flush=True)
        for item in failures:
            print('  失败: %s / %s / %s (exit=%s)' % item, flush=True)
        if skipped > 0:
            print('  ⚠ 有 %d 个组合未执行（封禁门禁跳过 / 日预算用尽 / 触发风控停止），'
                  '下次会从最久没跑过的组合先补' % skipped, flush=True)

    if realtime:
        total, passed = realtime.stop()
        print('[实时] 收尾：共评估 %d 个岗位，通过 %d' % (total, passed), flush=True)

    if not args.skip_dwd:
        if run([PY, '-m', 'process.run_dwd'], dry_run=args.dry_run) != 0:
            print('[dwd] 执行失败，后续 ADS 可能读到旧数据', flush=True)

    if realtime_enabled:
        print('[实时] 已跳过全量 ADS（实时线程已增量写入）', flush=True)
        if args.panel and not panel_opened:
            from process.run_ads_eval import open_panel
            open_panel()
    elif not args.skip_ads:
        env = os.environ.copy()
        env['JOB_MATCH_AUTO_PANEL'] = '1' if args.panel else '0'
        if run([PY, '-m', 'process.run_ads_eval'], env=env,
               dry_run=args.dry_run) != 0:
            print('[ads] 执行失败，请查看上方报错', flush=True)
        else:
            # 投递漏斗是 ADS 的派生汇总，只读 ads_application / ads_job_eval / dwd_job；
            # 每次按周先删后插，重跑不会重复累加。
            run([PY, '-m', 'process.apply_funnel', '--all'], dry_run=args.dry_run)

    if args.panel and args.skip_ads and not realtime_enabled:
        print('\n启动复核面板 http://127.0.0.1:8000', flush=True)
        subprocess.Popen(
            [PY, '-m', 'uvicorn', 'panel.app:app', '--host', '127.0.0.1', '--port', '8000'],
            cwd=str(ROOT),
        )
        webbrowser.open('http://127.0.0.1:8000')

    # 详情额度是速率限制（12-24 实测：5 分钟 1 条 12/12 全成功，0.8 秒连发 5 条就降级），
    # 所以采集收尾后再起一个低频长跑，把剩余候选摊到晚上，避免像以前那样集中在 1 小时里撞墙。
    if (not args.dry_run and not args.skip_crawl and not args.skip_dwd
            and args.platform in (None, 'boss') and datetime.now().hour < 23):
        paced_log = os.path.join(tempfile.gettempdir(), 'boss_paced.log')
        print('[长跑] 启动详情低频补抓：每 5 分钟 1 条，到 23:00 自动停（日志 %s）'
              % paced_log, flush=True)
        with open(paced_log, 'a', encoding='utf-8') as fh:
            subprocess.Popen(
                [PY, str(ROOT / 'run_crawl.py'), '--platform', 'boss', '--backfill',
                 '--paced', '--gap', '300', '--until', '23:00', '--limit', '0', '--parse'],
                cwd=str(ROOT), env=dict(os.environ, PYTHONPATH='.'),
                stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
            )

    print('\n全部结束，用时 %.1f 分钟' % ((time.time() - started) / 60), flush=True)
    return 1 if failures else 0


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, ValueError, OSError):
            pass
    sys.exit(main() or 0)
