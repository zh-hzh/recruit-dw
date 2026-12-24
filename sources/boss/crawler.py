# -*- coding: utf-8 -*-
"""BOSS 采集：浏览器抓列表/详情接口，原文落盘 + 写 ods_crawl_log。"""

import json
import os
import re
import sys
import time
from datetime import date, datetime, timedelta
from urllib.parse import quote

from DrissionPage import WebPage

from common.browser_session import apply_stealth, focus_browser
from common.block_state import (
    get_block_until, get_detail_pause, parse_block_until, set_block_until,
    set_detail_pause,
)
from common.db import query
from common.notify import notify
from common.raw_store import log_request, new_batch_id, save_raw
from .config import (
    BOSS_DETAIL_JOB_TYPES, LOGIN_TIMEOUT, MIN_NEW_PER_PAGE, SLEEP_DETAIL, SLEEP_PAGE,
    SOFT_STOP_PAGES, USER_DATA_DIR, co, resolve_city,
)

LIST_API = 'zpgeek/search/joblist.json'
DETAIL_API = 'job/detail.json'
# 翻页交给接口的 hasMore 决定；这个上限只是接口异常时防死循环。
PAGE_GUARD = 200

# 详情降级冷却：12-20 实测详情接口约「1~2 分钟给 10~12 次」，用完转降级响应（无 jobInfo），
# 冷却几分钟后恢复，账号本身没被限制（列表不受影响、无 403）。所以连续 3 次降级应当短冷却
# 再试抓，而不是当成封号停 30 分钟、把余下几十个组合全部判死。
DEGRADE_COOLDOWN_BASE = 90     # 秒，首次冷却
DEGRADE_COOLDOWN_MAX = 480     # 秒，单次冷却上限
DEGRADE_MAX_ROUNDS = 3         # 最多冷却几轮；仍失败才判定「持续降级」
DEGRADE_BLOCK_MINUTES = 10     # 判定持续降级后停多久（真 403 仍走 _detect_blocked 的解封时间）


def _detect_blocked(page):
    """判断当前页面是不是 BOSS 的「访问受限」页。

    命中时解析页面给出的解封时间（「将于 2026-12-17 19:28 恢复正常」），
    并写入本地状态，下次开跑前就能直接跳过，不必再用请求去试。
    Returns:
        (是否受限, 解封时间或 None)
    """
    try:
        url = (page.url or '').lower()
        html = page.html or ''
    except Exception:
        return False, None
    if 'zp/403' not in url and '访问受限' not in html:
        return False, None
    return True, parse_block_until(html)


def _safe_name(value):
    return re.sub(r'[\\/:*?"<>|\s]+', '_', value or '').strip('_') or 'all'


def _detail_state_path():
    """当日详情去重的落盘标记：解析在采集之后，查库判重拦不住同一天跨进程的重复请求。"""
    d = os.path.join('data', 'state')
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, 'detail_seen_%s.txt' % date.today().strftime('%Y%m%d'))


def _detail_done(job_key, on_date=None):
    """同一天已经抓过详情的岗位不再重复请求（跨关键词/城市去重）。

    判重日期由调用方传入、默认本机当天，不用 MySQL 的 CURDATE()：
    解析落库用的是请求时间（fetched_at）的日期，两者跨零点会错位。
    除了查库，还看当天落盘标记：同一轮里各组合是独立进程，库要等解析才更新，
    只查库会把同一岗位重复请求（12-19 实测多发了 25~42 次）。
    """
    on_date = on_date or date.today()
    try:
        with open(_detail_state_path(), encoding='utf-8') as f:
            if job_key in f.read().split():
                return True
    except OSError:
        pass
    try:
        rows = query(
            'SELECT 1 AS x FROM ods_boss_job_detail '
            'WHERE encryptId = %s AND sys_crawl_date = %s LIMIT 1',
            (job_key, on_date),
        )
        return bool(rows)
    except Exception:
        # 表还没建/查询失败时不跳过，宁可多抓一次
        return False


def _mark_detail_done(job_key):
    try:
        with open(_detail_state_path(), 'a', encoding='utf-8') as f:
            f.write(job_key + '\n')
    except OSError:
        pass


def _need_login(page):
    try:
        url = (page.url or '').lower()
        if 'login' in url or 'security-check' in url:
            return True
    except Exception:
        pass
    try:
        if page.eles('css:.login-btn, css:.scan-login', timeout=2):
            return True
        if page.eles('css:.geetest_panel', timeout=2):
            return True
    except Exception:
        pass
    return False


def _logged_in(page):
    try:
        if page.eles('xpath://a[@href="https://www.zhipin.com/web/geek/recommend"]//img'):
            return True
    except Exception:
        pass
    try:
        if page.eles('xpath://a[@class="btn btn-outline header-login-btn"]'):
            return False
    except Exception:
        pass
    return not _need_login(page)


def _ensure_login(page):
    page.get('https://www.zhipin.com/web/geek/jobs')
    time.sleep(1)
    if _logged_in(page) and not _need_login(page):
        return True

    print('  [!] 未检测到登录，请在打开的浏览器中扫码（最长等 %d 秒）'
          % LOGIN_TIMEOUT, flush=True)
    # 采集进程通常挂在后台，只打控制台等于没人看得见，登录超时就会静默失败
    notify('需要登录 BOSS', '请扫码登录，采集在等（最长 %d 秒）' % LOGIN_TIMEOUT)
    focus_browser(USER_DATA_DIR, wait=2)
    start = time.time()
    while time.time() - start < LOGIN_TIMEOUT:
        time.sleep(3)
        try:
            if _logged_in(page) and not _need_login(page):
                print('  [OK] 登录成功', flush=True)
                return True
        except Exception:
            pass
    return False


def _body(response):
    if not response:
        return None
    try:
        body = response.response.body
    except Exception:
        return None
    if isinstance(body, str):
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            return None
    return body if isinstance(body, dict) else None


def _collect_list(page, keyword, city, limit, batch_id, stats, job_type=None, max_pages=0,
                  min_new=None, soft_stop=None):
    city_code = resolve_city(city)
    if not city_code:
        raise ValueError('认不出的城市：%s（可传城市名或 BOSS city code）' % city)

    url = ('https://www.zhipin.com/web/geek/jobs?city=%s&query=%s'
           % (city_code, quote(keyword)))
    # 搜实习时必须带上求职类型，否则返回结果九成是社招全职，
    # 实习岗会被挤到十几页之后，详情队列也凑不满。
    # 实测「数据开发/上海」：无参数第一页 15 条里只有 1 条 jobType=4；
    # 加参数后同一页 7 条实习，第一页即可凑满详情队列。
    # 类型集合读 config.BOSS_DETAIL_JOB_TYPES（现在是 (4,)），不是写死，
    # 以后要连带校招就配成 (4, 5)，URL 会拼成 &jobType=4&jobType=5。
    # 注意这不是严格过滤（仍会混入其他类型），详情队列按同一集合再判一次。
    if job_type == '实习':
        url += ''.join('&jobType=%d' % t for t in BOSS_DETAIL_JOB_TYPES)
    print('\nBOSS 列表：%s / %s（city=%s）' % (keyword, city, city_code))

    jobs = []
    seen = set()
    # 连续几页「新增实习岗」太少；到 soft_stop 说明这组已经翻到头了。
    # 两个阈值可由上层按城市覆写（上海/徐州这类主供城市放宽，避免 3 页就收手）。
    min_new = MIN_NEW_PER_PAGE if min_new is None else min_new
    soft_stop = SOFT_STOP_PAGES if soft_stop is None else soft_stop
    thin_streak = 0
    page.listen.start(LIST_API)
    page.get(url)
    time.sleep(1)

    for page_no in range(1, PAGE_GUARD + 1):
        if page_no == 1:
            r = page.listen.wait(timeout=10)
            if r is None:
                page.scroll.to_bottom()
                r = page.listen.wait(timeout=10)
        else:
            page.scroll.to_bottom()
            r = page.listen.wait(timeout=10)

        body = _body(r)
        if not body:
            # 先看页面：如果是「访问受限」页，把解封时间记到本地状态，
            # 下次开跑前直接跳过，避免【在刑期里反复请求把解封时间越推越晚】。
            blocked, until = _detect_blocked(page)
            if blocked:
                until = set_block_until(
                    'boss', until,
                    '采集时撞到访问受限页（%s/%s）' % (city, keyword))
            log_request(
                batch_id=batch_id, platform='boss', data_type='list',
                keyword=keyword, city_param=city, job_type_param=job_type, page_no=page_no, url=url,
                status='failed',
                error_msg=('访问受限，%s 恢复' % until.strftime('%m-%d %H:%M'))
                if blocked and until else '列表接口无响应',
            )
            # 接口无响应基本等于 403 风控；上游据此判断是否该停掉整个平台
            stats['blocked'] = True
            stats['blocked_until'] = until.strftime('%Y-%m-%d %H:%M') if until else None
            break

        zp_data = body.get('zpData') or {}
        job_list = zp_data.get('jobList') or []
        has_more = bool(zp_data.get('hasMore'))
        rel, md5 = save_raw(
            'boss', batch_id, 'list',
            '%s_%s_p%d' % (_safe_name(keyword), _safe_name(city), page_no),
            json.dumps(body, ensure_ascii=False), 'json')

        new_jobs = []
        for job in job_list:
            job_key = job.get('encryptJobId')
            if not job_key or job_key in seen:
                continue
            seen.add(job_key)
            # 列表行无论什么岗位类型都会由解析阶段全量入库；
            # 这里只决定详情队列：类型必须落在 BOSS_DETAIL_JOB_TYPES 里（现在是 (4,)）。
            if job.get('jobType') not in BOSS_DETAIL_JOB_TYPES:
                continue
            new_jobs.append({
                'job_key': job_key,
                'url': 'https://www.zhipin.com/job_detail/%s.html' % job_key,
                # 列表接口已返回 securityId，详情可直接调接口，省掉整页 HTML 加载
                'security_id': job.get('securityId'),
            })
            if limit and len(jobs) + len(new_jobs) >= limit:
                break

        list_log_id = log_request(
            batch_id=batch_id, platform='boss', data_type='list',
            keyword=keyword, city_param=city, job_type_param=job_type, page_no=page_no, url=url,
            file_path=rel, content_hash=md5, http_status=200,
            status='success' if job_list else 'empty',
            candidate_count=len(job_list), fetched_count=len(new_jobs),
        )
        for item in new_jobs:
            item['list_log_id'] = list_log_id
        stats['list_pages'] += 1
        print('  · 第 %d 页：%d 条候选，计划抓 %d 条详情'
              % (page_no, len(job_list), len(new_jobs)))

        jobs.extend(new_jobs)
        if not job_list or not has_more:
            break
        if limit and len(jobs) >= limit:
            break
        if max_pages and page_no >= max_pages:
            break
        thin_streak = thin_streak + 1 if len(new_jobs) < min_new else 0
        if thin_streak >= soft_stop:
            print('  · 连续 %d 页新增实习岗不足 %d 条，停止翻页'
                  % (soft_stop, min_new))
            break
        time.sleep(SLEEP_PAGE)

    page.listen.stop()
    return jobs


def _fetch_detail_json(page, api_url, timeout=8):
    """在页面内用 fetch 取详情 JSON，不把标签页导航到接口地址。

    12-22 之前是 page.get(接口地址) 再截响应，副作用有两个：
    ① 标签页停在 JSON / code:37 上，看起来像坏了；
    ② 真实前端是带 Referer 的 XHR，地址栏不会跳到 wapi，脚本这种访问方式本身就是特征。
    改成 fetch：同源、带 cookie、Referer 由浏览器自动写，行为与前端一致。
    返回解析后的 dict；拿不到或不是 JSON 时返回 None。
    """
    js = ("return fetch(arguments[0], {credentials: 'include',"
          " headers: {'accept': 'application/json, text/plain, */*'}})"
          ".then(function (r) { return r.text(); })"
          ".catch(function (e) { return '__ERR__' + e; });")
    try:
        text = page.run_js(js, api_url, timeout=timeout)
    except Exception as exc:
        print('  ⚠ 详情 fetch 异常：%s' % exc, flush=True)
        return None
    if not text or not str(text).startswith('{'):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _crawl_detail(page, job, keyword, city, batch_id, stats, job_type=None):
    url = job['url']
    job_key = job['job_key']
    if _detail_done(job_key):
        stats['detail_skipped'] += 1
        print('  · 跳过详情（今天已抓过）：%s' % job_key)
        return 'skip'
    try:
        sid = job.get('security_id')
        if not sid:
            # 兜底：列表没带 securityId 时才加载详情页，从 HTML 里抠
            page.get(url)
            html = page.html
            m_sid = re.search(r"securityId:\s*'([^']+)'", html)
            m_jid = re.search(r"job_id:\s*'([^']+)'", html)
            if not m_sid or not m_jid:
                log_request(
                    batch_id=batch_id, platform='boss', data_type='detail',
                    keyword=keyword, city_param=city, job_type_param=job_type, url=url,
                    parent_log_id=job.get('list_log_id'), fetched_count=1,
                    status='failed',
                    error_msg='详情页取不到 securityId/job_id',
                )
                stats['detail_failed'] += 1
                return 'fail'
            sid, jid = m_sid.group(1), m_jid.group(1)
        else:
            jid = job_key

        # 详情接口可能返回 HTTP 200 但内容只是 {"seed","name","ts"}（反爬降级）。
        # 必须校验 jobInfo，否则会记成 success、解析时静默跳过，岗位凭空消失
        # （12-19 有 17 个实习岗就是这么丢的）。抓到降级响应先重试一次。
        api_url = ('https://www.zhipin.com/wapi/zpgeek/job/detail.json'
                   '?securityId=%s&jobId=%s' % (sid, jid))
        body = None
        for attempt in (1, 2):
            body = _fetch_detail_json(page, api_url)
            if body and (body.get('zpData') or {}).get('jobInfo'):
                break
            print('  ⚠ 详情响应无 jobInfo（第 %d 次）：%s'
                  % (attempt, job_key), flush=True)
            if attempt == 1:
                time.sleep(SLEEP_DETAIL * 2)

        if not body:
            log_request(
                batch_id=batch_id, platform='boss', data_type='detail',
                keyword=keyword, city_param=city, job_type_param=job_type, url=url,
                parent_log_id=job.get('list_log_id'), fetched_count=1,
                status='failed',
                error_msg='详情接口无响应',
            )
            stats['detail_failed'] += 1
            return 'fail'

        info = (body.get('zpData') or {}).get('jobInfo') or {}
        if not info:
            log_request(
                batch_id=batch_id, platform='boss', data_type='detail',
                keyword=keyword, city_param=city, job_type_param=job_type, url=url,
                parent_log_id=job.get('list_log_id'), fetched_count=1,
                status='failed',
                error_msg='响应无 jobInfo（疑似降级/风控），重试 1 次仍无',
            )
            stats['detail_failed'] += 1
            stats['detail_fake'] = stats.get('detail_fake', 0) + 1
            return 'fake'
        if info.get('encryptId') and info['encryptId'] != job_key:
            log_request(
                batch_id=batch_id, platform='boss', data_type='detail',
                keyword=keyword, city_param=city, job_type_param=job_type, url=url,
                parent_log_id=job.get('list_log_id'), fetched_count=1,
                status='failed',
                error_msg='详情响应岗位不一致：期望 %s，实际 %s'
                          % (job_key, info['encryptId']),
            )
            stats['detail_failed'] += 1
            return 'fail'

        rel, md5 = save_raw(
            'boss', batch_id, 'detail', job_key,
            json.dumps(body, ensure_ascii=False), 'json')
        log_request(
            batch_id=batch_id, platform='boss', data_type='detail',
            keyword=keyword, city_param=city, job_type_param=job_type, url=url,
            parent_log_id=job.get('list_log_id'), fetched_count=1,
            file_path=rel, content_hash=md5, http_status=200,
            status='success',
        )
        stats['detail_success'] += 1
        stats['jobs'] += 1
        _mark_detail_done(job_key)
        print('  ✅ %s' % job_key)
        return 'ok'
    except Exception as exc:
        try:
            page.listen.stop()
        except Exception:
            pass
        log_request(
            batch_id=batch_id, platform='boss', data_type='detail',
            keyword=keyword, city_param=city, job_type_param=job_type, url=url,
            parent_log_id=job.get('list_log_id'), fetched_count=1,
            status='failed',
            error_msg=str(exc)[:255],
        )
        stats['detail_failed'] += 1
        print('  ⚠ 详情失败：%s（%s）' % (job_key, exc))
        return 'fail'
    finally:
        time.sleep(SLEEP_DETAIL)


def crawl(keyword, city, limit, batch_id=None, with_detail=True, job_type=None, max_pages=0,
          min_new=None, soft_stop=None):
    """抓一个 关键词 × 城市。

    max_pages 为该组翻页硬上限（0=只受软停止和 hasMore 约束）。
    min_new / soft_stop 覆写软停止阈值（None=用 config 默认：新增<3 连续 2 页收手）。

    Returns:
        (batch_id, stats)
    """
    batch_id = batch_id or new_batch_id()
    stats = {
        'list_pages': 0,
        'detail_success': 0,
        'detail_failed': 0,
        'detail_skipped': 0,
        'detail_fake': 0,
        'cooldowns': 0,
        'jobs': 0,
        'blocked': False,
    }

    print('  [browser] 连接/启动 BOSS 自动化浏览器（9222）...', flush=True)
    page = WebPage(chromium_options=co)
    # 隐藏 navigator.webdriver：Chrome 已不支持旧的启动参数，只能走 CDP 注入
    apply_stealth(page)
    print('  [browser] 已连接，检查登录状态...', flush=True)
    try:
        if not _ensure_login(page):
            # 退出码必须是失败，否则上游会把这一组当成成功，静默丢数据
            print('  ❌ 登录未完成，本组合不计为成功', flush=True)
            sys.exit(2)

        # 登录检查本身已经打开了岗位页：顺手判一次是不是「访问受限」，
        # 是的话立刻退出，别再发列表请求把解封时间往后推。
        blocked, until = _detect_blocked(page)
        if blocked:
            until = set_block_until('boss', until, '开跑前已是访问受限页')
            print('  ⛔ BOSS 账号受限，%s 才恢复，本组不发任何请求直接退出'
                  % until.strftime('%m-%d %H:%M'), flush=True)
            sys.exit(3)

        # 采集标签页屏蔽图片/字体/媒体：只加快列表懒加载，不改抓取内容。
        # 投递走另一个标签页，不受影响。
        try:
            # 只拦图片/视频：BOSS 薪资数字用自定义字体渲染，拦 woff/ttf 会让
            # 页面显示成方块（不影响 JSON 接口数据，但影响人工核对页面）。
            page.set.blocked_urls([
                '*.png', '*.jpg', '*.jpeg', '*.gif', '*.webp', '*.svg', '*.ico',
                '*.mp4', '*.mp3'])
        except Exception as exc:
            print('  [browser] 资源拦截未生效：%s' % exc, flush=True)

        jobs = _collect_list(page, keyword, city, limit, batch_id, stats, job_type,
                             max_pages=max_pages, min_new=min_new, soft_stop=soft_stop)
        if with_detail:
            # 上一组判定详情降级后留下的冷却：只跳过详情，列表照常采（列表接口不受影响）
            paused = get_detail_pause('boss')
            if paused:
                stats['detail_paused'] = True
                stats['detail_pause_until'] = paused.strftime('%Y-%m-%d %H:%M')
                print('  ⏸ 详情冷却中（%s 才恢复），本组只采列表、跳过详情'
                      % paused.strftime('%H:%M'), flush=True)
            else:
                # 连续拿到降级响应（HTTP 200 但无 jobInfo）说明详情额度用完：短冷却再试，
                # 不结束平台。冷却 3 轮仍无数据才判「持续降级」，暂停详情 10 分钟。
                fake_streak = 0
                cooldown = DEGRADE_COOLDOWN_BASE
                rounds = 0
                for idx, job in enumerate(jobs):
                    result = _crawl_detail(page, job, keyword, city, batch_id, stats, job_type)
                    if result != 'fake':
                        fake_streak = 0
                        rounds = 0
                        cooldown = DEGRADE_COOLDOWN_BASE
                        continue
                    fake_streak += 1
                    if fake_streak < 3:
                        continue
                    rounds += 1
                    if rounds > DEGRADE_MAX_ROUNDS or idx + 1 >= len(jobs):
                        # 没有剩余岗位可试，或冷却多轮仍降级：只暂停详情一小段
                        until = set_detail_pause(
                            'boss', datetime.now() + timedelta(minutes=DEGRADE_BLOCK_MINUTES),
                            '降级冷却 %d 轮后详情仍无 jobInfo' % max(rounds - 1, 0))
                        stats['blocked_reason'] = 'degrade'
                        stats['detail_paused'] = True
                        stats['detail_pause_until'] = until.strftime('%Y-%m-%d %H:%M')
                        print('  ⏸ 冷却 %d 轮后详情仍无 jobInfo，只暂停详情 %d 分钟（%s），'
                              '列表与后续组合照常'
                              % (rounds - 1, DEGRADE_BLOCK_MINUTES,
                                 stats['detail_pause_until']), flush=True)
                        break
                    print('  ⏳ 连续 3 次详情降级，冷却 %d 秒后继续（第 %d/%d 轮）'
                          % (cooldown, rounds, DEGRADE_MAX_ROUNDS), flush=True)
                    stats['cooldowns'] = stats.get('cooldowns', 0) + 1
                    time.sleep(cooldown)
                    cooldown = min(cooldown * 2, DEGRADE_COOLDOWN_MAX)
                    fake_streak = 0
    finally:
        print('浏览器保持打开，下次采集复用登录态', flush=True)

    # 实际消耗的请求数：翻页 + 详情（跳过的详情没发请求，不算）
    stats['requests'] = stats['list_pages'] + stats['detail_success'] + stats['detail_failed']
    print('\nBOSS 采集完成：%s' % stats)
    return batch_id, stats


def backfill_details(limit=0, batch_id=None, gap=0, until=None):
    """补抓当天「列表里出现过、但还没有详情行」的目标类型岗位。

    数据源是列表表：它记录今天哪些组合抓到哪些岗位，并带 detail 接口所需的
    securityId，所以补抓不用重新翻列表，一条详情一个请求。
    只补 ODS（写 raw + crawl_log，解析后进详情表），不直接改 DWD。

    limit 为候选岗位上限（0=不限）。降级响应会重试 1 次，实际请求数最坏是
    候选数的 2 倍，调用方按这个比例预留当日额度。

    gap / until 是「长跑」参数：gap > 0 时两条之间睡 gap 秒，until（datetime.time）
    到点即停。12-24 实测额度是速率限制——0.8 秒连发 5 条就降级，5 分钟 1 条则
    12/12 全部成功，所以只有低频长跑能稳定拿到详情。

    Returns:
        (batch_id, stats)
    """
    batch_id = batch_id or new_batch_id()
    stats = {
        'list_pages': 0,
        'detail_success': 0,
        'detail_failed': 0,
        'detail_skipped': 0,
        'detail_fake': 0,
        'cooldowns': 0,
        'jobs': 0,
        'blocked': False,
        'backfill_candidates': 0,
    }
    today = date.today()
    # 类型集合读配置（现在是 (4,)），不写死，和列表阶段的详情队列保持一致
    types = ', '.join(str(int(t)) for t in BOSS_DETAIL_JOB_TYPES)
    sql = """
        SELECT l.encryptJobId  AS job_key,
               l.securityId    AS security_id,
               l.sys_crawl_log_id AS list_log_id,
               l.sys_keyword   AS keyword,
               l.sys_city_param AS city
        FROM ods_boss_job_list l
        JOIN (SELECT encryptJobId, MAX(sys_id) AS mid
              FROM ods_boss_job_list
              WHERE sys_crawl_date = %s AND jobType IN (%s)
              GROUP BY encryptJobId) t ON t.mid = l.sys_id
        WHERE NOT EXISTS (
              SELECT 1 FROM ods_boss_job_detail d
              WHERE d.encryptId = l.encryptJobId AND d.sys_crawl_date = %s)
        ORDER BY l.sys_id
    """ % ('%s', types, '%s')
    rows = query(sql, (today, today))
    stats['backfill_candidates'] = len(rows)
    if limit:
        rows = rows[:limit]
    print('\nBOSS 详情补抓：今日候选 %d 个，本次补 %d 个（类型 %s）'
          % (stats['backfill_candidates'], len(rows), types), flush=True)
    if not rows:
        return batch_id, stats

    block_until = get_block_until('boss')
    if block_until and block_until > datetime.now():
        print('  ⛔ BOSS 限制中（%s 才恢复），本次不补抓'
              % block_until.strftime('%m-%d %H:%M'), flush=True)
        stats['blocked'] = True
        stats['blocked_until'] = block_until.strftime('%Y-%m-%d %H:%M')
        return batch_id, stats

    paused = get_detail_pause('boss')
    # 长跑（gap>0）本身就是低频，不该被「突发撞墙」留下的冷却挡住
    if paused and not gap:
        print('  ⏸ 详情冷却中（%s 才恢复），本次不补抓'
              % paused.strftime('%m-%d %H:%M'), flush=True)
        stats['detail_paused'] = True
        stats['detail_pause_until'] = paused.strftime('%Y-%m-%d %H:%M')
        return batch_id, stats

    print('  [browser] 连接/启动 BOSS 自动化浏览器（9222）...', flush=True)
    page = WebPage(chromium_options=co)
    # 隐藏 navigator.webdriver：Chrome 已不支持旧的启动参数，只能走 CDP 注入
    apply_stealth(page)
    print('  [browser] 已连接，检查登录状态...', flush=True)
    try:
        if not _ensure_login(page):
            # 补抓失败不代表数据错了，只是缺口还在；退出码非 0 让上游看得见
            print('  ❌ 登录未完成，本次补抓不计为成功', flush=True)
            sys.exit(2)

        blocked, block_until = _detect_blocked(page)
        if blocked:
            block_until = set_block_until('boss', block_until, '补抓前已是访问受限页')
            print('  ⛔ BOSS 账号受限，%s 才恢复，本次不补抓'
                  % block_until.strftime('%m-%d %H:%M'), flush=True)
            stats['blocked'] = True
            stats['blocked_until'] = block_until.strftime('%Y-%m-%d %H:%M')
            return batch_id, stats

        try:
            page.set.blocked_urls([
                '*.png', '*.jpg', '*.jpeg', '*.gif', '*.webp', '*.svg', '*.ico',
                '*.mp4', '*.mp3'])
        except Exception as exc:
            print('  [browser] 资源拦截未生效：%s' % exc, flush=True)

        fake_streak = 0
        cooldown = DEGRADE_COOLDOWN_BASE
        rounds = 0
        for idx, row in enumerate(rows):
            if until and datetime.now().time() >= until:
                print('  ⏰ 已到 %s，长跑结束（本次处理 %d 个）'
                      % (until.strftime('%H:%M'), idx), flush=True)
                break
            if gap and idx:
                time.sleep(gap)
            job = {
                'job_key': row['job_key'],
                'url': 'https://www.zhipin.com/job_detail/%s.html' % row['job_key'],
                'security_id': row['security_id'],
                'list_log_id': row['list_log_id'],
            }
            # 关键词/城市取当初抓到它的那条列表行，日志里能还原它是从哪个组合来的
            result = _crawl_detail(page, job, row.get('keyword'), row.get('city'),
                                   batch_id, stats, None)
            if result != 'fake':
                fake_streak = 0
                rounds = 0
                cooldown = DEGRADE_COOLDOWN_BASE
                continue
            fake_streak += 1
            if fake_streak < 3:
                continue
            rounds += 1
            if rounds > DEGRADE_MAX_ROUNDS or idx + 1 >= len(rows):
                block_until = set_detail_pause(
                    'boss', datetime.now() + timedelta(minutes=DEGRADE_BLOCK_MINUTES),
                    '补抓降级冷却 %d 轮后仍无 jobInfo' % max(rounds - 1, 0))
                stats['blocked_reason'] = 'degrade'
                stats['detail_paused'] = True
                stats['detail_pause_until'] = block_until.strftime('%Y-%m-%d %H:%M')
                print('  ⏸ 补抓冷却 %d 轮后详情仍无 jobInfo，只暂停详情 %d 分钟（%s）'
                      % (rounds - 1, DEGRADE_BLOCK_MINUTES,
                         stats['detail_pause_until']), flush=True)
                break
            print('  ⏳ 补抓连续 3 次详情降级，冷却 %d 秒后继续（第 %d/%d 轮）'
                  % (cooldown, rounds, DEGRADE_MAX_ROUNDS), flush=True)
            stats['cooldowns'] = stats.get('cooldowns', 0) + 1
            time.sleep(cooldown)
            cooldown = min(cooldown * 2, DEGRADE_COOLDOWN_MAX)
            fake_streak = 0
    finally:
        print('浏览器保持打开，下次采集复用登录态', flush=True)

    stats['requests'] = stats['list_pages'] + stats['detail_success'] + stats['detail_failed']
    print('\nBOSS 补抓完成：%s' % stats)
    return batch_id, stats
