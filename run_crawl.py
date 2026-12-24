# -*- coding: utf-8 -*-
"""采集入口：支持 BOSS / 实习僧，可只采集或直接解析进 ODS。"""

import argparse
import json
import sys
from datetime import time

from common.db import query
from common.raw_store import new_batch_id
from process.parse_boss import parse_batch as parse_boss_batch
from process.parse_shixiseng import parse_batch as parse_shixiseng_batch
from process.run_dwd import refresh_platform
from sources.boss.crawler import backfill_details, crawl as crawl_boss
from sources.shixiseng.crawler import crawl as crawl_shixiseng

try:
    sys.stdout.reconfigure(line_buffering=True)
    sys.stderr.reconfigure(line_buffering=True)
except Exception:
    pass


def _refresh_dwd(platform, batch_id):
    """解析完就把本批观测到的岗位增量刷进 DWD。

    触发 DWD 刷新是流水线的职责，不再由 ADS 的实时评估线程代劳
    （`process/realtime_eval.py` 现在只读 dwd_job，不读任何 ODS 表）。
    """
    if platform == 'boss':
        rows = query("SELECT DISTINCT encryptId AS k FROM ods_boss_job_detail "
                     "WHERE sys_batch_id = %s", (batch_id,))
    else:
        rows = query("SELECT DISTINCT o.job_key AS k FROM ods_shixiseng_job o "
                     "JOIN ods_crawl_log l ON l.id = o.sys_crawl_log_id "
                     "WHERE l.batch_id = %s", (batch_id,))
    keys = [r['k'] for r in rows]
    if not keys:
        return 0
    refresh_platform(platform, job_keys=keys, quiet=True)
    print('DWD 增量刷新 %d 个岗位' % len(keys))
    return len(keys)


def main(argv=None):
    parser = argparse.ArgumentParser(description='岗位采集 → 原文 → ODS')
    parser.add_argument('--platform', default='shixiseng',
                        choices=['shixiseng', 'boss'])
    parser.add_argument('--keyword', help='搜索关键词（--backfill 时不需要）')
    parser.add_argument('--city', default='全国', help='城市参数')
    parser.add_argument('--limit', type=int, default=20,
                        help='BOSS 为该组合的详情上限（0=不限）；--backfill 时为补抓候选上限；'
                             '实习僧为每页条数')
    parser.add_argument('--max-pages', type=int, default=3,
                        help='最多翻多少页（BOSS 为硬上限，0=只受软停止约束；实习僧每页最多 --limit 条）')
    parser.add_argument('--min-new-per-page', type=int,
                        help='BOSS 软停止：单页新增实习岗少于该值算「薄页」（默认用 config 的 3）')
    parser.add_argument('--soft-stop-pages', type=int,
                        help='BOSS 软停止：连续多少个薄页收手（默认用 config 的 2）')
    parser.add_argument('--batch-id', help='不填则自动生成')
    parser.add_argument('--no-detail', action='store_true',
                        help='BOSS 只抓列表，不抓详情')
    parser.add_argument('--backfill', action='store_true',
                        help='BOSS 详情补抓：补当天列表里出现过、但还没有详情行的岗位（不翻列表）')
    parser.add_argument('--paced', action='store_true',
                        help='BOSS 详情长跑：配合 --backfill，按 --gap 秒一条慢慢抓，到 --until 停')
    parser.add_argument('--gap', type=int, default=300,
                        help='长跑两条详情之间的秒数（默认 300；12-24 实测 5 分钟 1 条 12/12 成功）')
    parser.add_argument('--until', help='长跑停止时刻 HH:MM（本机时间）')
    parser.add_argument('--job-type', choices=['实习', '全职'],
                        help='岗位类型，写入 ods_crawl_log.job_type_param；不传则 NULL')
    parser.add_argument('--parse', action='store_true',
                        help='抓完后立即解析进 ODS')
    parser.add_argument('--stats-json',
                        help='把本次采集统计写成 JSON，供 run_daily 累计请求量、判断风控')
    args = parser.parse_args(argv)

    batch_id = args.batch_id or new_batch_id()

    if args.platform == 'boss' and args.backfill:
        until = None
        if args.until:
            hh, mm = args.until.split(':')
            until = time(int(hh), int(mm))
        _, stats = backfill_details(
            limit=args.limit, batch_id=batch_id,
            gap=args.gap if args.paced else 0, until=until)
        if args.parse:
            parse_boss_batch(batch_id)
            _refresh_dwd('boss', batch_id)
    elif args.platform == 'boss':
        if not args.keyword:
            parser.error('BOSS 采集需要 --keyword（只补详情请用 --backfill）')
        _, stats = crawl_boss(
            keyword=args.keyword,
            city=args.city,
            limit=args.limit,
            batch_id=batch_id,
            with_detail=not args.no_detail,
            job_type=args.job_type,
            max_pages=args.max_pages,
            min_new=args.min_new_per_page,
            soft_stop=args.soft_stop_pages,
        )
        if args.parse:
            parse_boss_batch(batch_id)
            _refresh_dwd('boss', batch_id)
    else:
        if not args.keyword:
            parser.error('实习僧采集需要 --keyword')
        _, stats = crawl_shixiseng(
            keyword=args.keyword,
            city=args.city,
            limit=args.limit,
            batch_id=batch_id,
            job_type=args.job_type,
            max_pages=args.max_pages,
        )
        if args.parse:
            parse_shixiseng_batch(batch_id)
            _refresh_dwd('shixiseng', batch_id)

    print('\nbatch_id = %s' % batch_id)
    print('stats = %s' % stats)
    if args.stats_json:
        try:
            with open(args.stats_json, 'w', encoding='utf-8') as f:
                json.dump(stats, f, ensure_ascii=False)
        except OSError as exc:
            print('  ⚠ 统计文件写入失败：%s' % exc)
    return 0


if __name__ == '__main__':
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8', errors='replace')
        except (AttributeError, ValueError, OSError):
            pass
    sys.exit(main() or 0)
