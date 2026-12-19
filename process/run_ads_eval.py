# -*- coding: utf-8 -*-
"""ADS：对活跃实习岗做硬门槛、方向过滤和软排序，写入 ads_job_eval。

粒度：一个 (run_id, platform, job_key) 一行。
每次运行生成新的 run_id，同一天重跑也追加，不覆盖历史。
通过和拒绝的岗位都保留，便于复盘误杀和调整规则。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import uuid
import webbrowser
from datetime import date, datetime

from common.config import ACTIVE_JOB_SQL, ROOT
from common.db import connect, query
from common.skills import extract_skills
from config import ads_rules as R
from config import directions as D

PANEL_URL = 'http://127.0.0.1:8000'


def _panel_alive():
    try:
        urllib.request.urlopen(PANEL_URL + '/api/meta', timeout=1)
        return True
    except Exception:
        return False


def open_panel():
    """评估完成后确保复核面板在运行，并打开浏览器；JOB_MATCH_AUTO_PANEL=0 可关闭。"""
    if os.getenv('JOB_MATCH_AUTO_PANEL', '1') == '0':
        return
    if not _panel_alive():
        flags = getattr(subprocess, 'CREATE_NEW_CONSOLE', 0) if os.name == 'nt' else 0
        subprocess.Popen(
            [sys.executable, '-m', 'uvicorn', 'panel.app:app',
             '--host', '127.0.0.1', '--port', '8000'],
            cwd=ROOT,
            creationflags=flags,
        )
        for _ in range(30):
            time.sleep(0.5)
            if _panel_alive():
                break
        else:
            print('面板启动较慢，可手动运行 start_panel.bat')
            return
    webbrowser.open(PANEL_URL)


def _match_first(patterns, text):
    """返回第一个命中的模式（中文按包含，英文不区分大小写）。"""
    if not text:
        return None
    lower = str(text).lower()
    for pattern in patterns:
        if pattern.lower() in lower:
            return pattern
    return None


def salary_daily(row, use_max=False):
    """把原单位薪资折算成日薪；默认取下限，use_max=True 时取上限。"""
    salary_type = row.get('salary_type')
    low = row.get('salary_min')
    high = row.get('salary_max')
    value = high if use_max else low
    if value is None:
        value = low if use_max else high
    if value is None:
        return None
    if salary_type == '日':
        return float(value)
    if salary_type == '月':
        days = row.get('days_per_week') or 5
        return round(float(value) * 12 / 52 / days, 2)
    if salary_type == '时':
        return float(value) * 8
    return None


def salary_floor(city_name):
    if city_name == '上海':
        return R.SHANGHAI_DAILY_FLOOR
    return R.DEFAULT_DAILY_FLOOR


def direction(row):
    """返回 (direction_tag, matched_stage, matched_word)。

    判定顺序：强噪声 → 伪数据岗 → 方向词（具体优先）→ JD 兜底。
    词表全部来自 config/directions.py，本函数不定义任何词。
    """
    title = row.get('title') or ''
    # 强噪声优先：产品/运营/测试等，即使标题带“数据”也先排除
    strong = _match_first(R.STRONG_NEGATIVE_TITLE_PATTERNS, title)
    if strong:
        return '噪声', 'title', strong

    # 伪数据岗 A 级：标题像数据岗，实际是标注/CAD/仿真/机器人
    hard = _match_first(R.OFFTARGET_TITLE_HARD, title)
    if hard:
        return '噪声', 'offtarget', hard
    # 伪数据岗 B 级：可能沾边，转人工
    soft = _match_first(R.OFFTARGET_TITLE_SOFT, title)
    if soft:
        return '待确认', 'offtarget', soft

    positive = _match_first(D.TITLE_PATTERNS, title)
    if positive:
        return D.WORD_TO_TAG.get(positive, '数据开发'), 'title', positive

    # 标题本身必须带数据语义，才允许用 JD 兜底，避免 Java/机器学习等岗位
    # 因为 JD 里顺带提到 ETL 或数仓而被放行。
    if '数据' in title or '大数据' in title:
        jd_word = _match_first(D.JD_PATTERNS, row.get('jd_text') or '')
        if jd_word:
            return D.JD_WORD_TO_TAG.get(jd_word, '数据开发'), 'jd', jd_word

    return '未知', 'none', None


def graduation(title):
    """届别判断：明确限 24–27 届才排除；写「27届优先/均可/及以后」转人工。"""
    text = title or ''
    if any(p in text for p in R.GRADUATION_TARGET_PATTERNS):
        return None, None
    hit = _match_first(R.GRADUATION_EXCLUDE_PATTERNS, text)
    if not hit:
        return None, None
    if any(w in text for w in R.GRADUATION_SOFT_PATTERNS):
        return 'manual', '标题写「%s」但未限定只招该届，需确认是否接受 2028 届' % hit
    return 'hard', '标题限定「%s」，不投' % hit


def _company_score(row):
    """公司分按类型：规模只是代理，代招/外包直接压到最低。"""
    if row.get('is_proxy_hire'):
        return R.PROXY_HIRE_SCORE
    return R.COMPANY_SIZE_SCORES.get(row.get('company_size_level') or 0, 0)


def _city_score(tier):
    """城市分只衡量「去那里的居住成本」；不在范围的由 in_scope 拦截，这里给 0。"""
    return R.CITY_TIER_SCORES.get(tier or 0, 0)


def _salary_score(daily, floor):
    if not daily or not floor:
        return 0
    ratio = daily / floor
    for threshold, score in R.SALARY_SCORE_BANDS:
        if ratio >= threshold:
            return score
    return R.SALARY_BASE_SCORE


def _direction_score(skills):
    """岗位对口分：识别词表命中按对口信号加权，分档封顶（强 45 / 中 16 / 弱 6）。

    查的是岗位要求的全部技术词，不要求「我会」，否则只写 ClickHouse/Iceberg 的 JD
    会被判成 0 分（ads-v11 的问题）。
    """
    if not skills:
        return 0
    score = 0
    matched = set(skills)
    for tier, tier_skills in R.PROFILE_SIGNAL_TIERS:
        hit = len(set(tier_skills) & matched)
        score += min(hit * R.SIGNAL_SCORES[tier], R.SIGNAL_CAPS[tier])
    return min(score, R.MAX_SKILL_SCORE)


def _match_rate(skills):
    """技能匹配率：按熟练度加权算「岗位要求的词里我掌握多少」。

    不会的词不被忽略，而是计入分母（按「了解」权重），所以要求越多、我越不会，分越低。
    """
    if not skills:
        return 0.0
    required = hit = 0
    for skill in set(skills):
        weight = R.PROFICIENCY_WEIGHTS.get(
            R.PROFILE_SKILL_LEVEL.get(skill), R.UNKNOWN_SKILL_WEIGHT)
        required += weight
        if skill in R.PROFILE_SKILLS:
            hit += weight
    return (hit / required) if required else 0.0


def _freshness_score(last_seen, today):
    if not last_seen:
        return 0
    days = (today - last_seen).days
    if days <= 0:
        return 10
    if days <= 3:
        return 7
    if days <= 7:
        return 4
    return 0


def _hr_score(hr_active):
    if not hr_active:
        return 0
    for words, score in R.HR_ACTIVE_SCORES:
        if any(word in hr_active for word in words):
            return score
    return 0


def _skill_profile(row):
    """抽取岗位要求的技术词，并返回「我会的」交集（用于展示 skill_hits）。"""
    skills = extract_skills(row.get('skills_raw') or '')
    if not skills:
        skills = extract_skills(row.get('jd_text') or '')
    return skills, set(skills) & set(R.PROFILE_SKILLS)


def _hard_section(jd):
    """截取 JD 里的硬性要求段落，找不到返回空串。"""
    text = jd or ''
    start = -1
    marker = ''
    for m in R.HARD_SECTION_START:
        pos = text.find(m)
        if pos != -1 and (start == -1 or pos < start):
            start, marker = pos, m
    if start == -1:
        return ''
    end = len(text)
    for m in R.HARD_SECTION_END:
        pos = text.find(m, start + len(marker))
        if pos != -1:
            end = min(end, pos)
    return text[start:end]


def _skill_in(text_lower, skill):
    """英文技能按词边界匹配，避免 Java 命中 JavaScript；中文按包含匹配。"""
    s = skill.lower()
    if s.isascii():
        return re.search(r'(?<![a-z])%s(?![a-z])' % re.escape(s), text_lower) is not None
    return s in text_lower


def _line_is_optional(line, covered):
    """判断这一行是否属于「可选/举例/多选一」，不算硬性缺口。"""
    if '优先' in line and not any(w in line for w in ('熟练', '必须', '至少', '要求')):
        return True
    if not covered:
        return False
    # 「至少一门/一种/之一」或「A 或 B」且已覆盖其中一个
    if re.search(r'至少[^，。；]{0,8}(一种|一门|之一|一个)', line) or '或' in line:
        return True
    # 「Hive、Spark、Flink 等」这类举例，已覆盖其中一部分
    if '等' in line:
        return True
    return False


def jd_hard_gaps(row):
    """JD 硬性要求里出现、但技能栈没覆盖的关键项。"""
    section = _hard_section(row.get('jd_text') or '')
    if not section:
        return []
    gaps = []
    for line in re.split(r'[\n；;。]', section):
        if not line.strip():
            continue
        lower = line.lower()
        covered = [s for s in R.HARD_COVERED_SKILLS if _skill_in(lower, s)]
        if _line_is_optional(line, covered):
            continue
        for skill in R.HARD_GAP_PATTERNS:
            if _skill_in(lower, skill):
                gaps.append(skill)
        for exp in R.HARD_EXP_PATTERNS:
            if exp in line:
                gaps.append(exp + '经验')
        # 院校/学历按行判断，避免同一段里其它条件的「优先」把硬要求一起放过
        if ('211' in line or '985' in line) and '优先' not in line:
            gaps.append('211/985')
        if ('硕士' in line or '研究生' in line) and '本科' not in line:
            gaps.append('硕士及以上')
    return list(dict.fromkeys(gaps))


def jd_degree_gap(row):
    """JD 明确写“硕士及以上”且不是“优先/加分/在读”时，视为学历硬门槛不满足。

    BOSS 的结构化学历字段由 HR 手选，常与正文矛盾（选“本科”、正文写“硕士及以上”），
    所以硬门槛不能只看 degree_level。
    """
    for line in re.split(r'[\n；;。]', row.get('jd_text') or ''):
        for marker in ('硕士', '研究生'):
            pos = line.find(marker)
            if pos == -1:
                continue
            # 只看 marker 所在的那一小句，避免同句后面的“优先”把硬要求放过
            end = len(line)
            for sep in '，,；;、':
                idx = line.find(sep, pos)
                if idx != -1:
                    end = min(end, idx)
            tail = line[pos:end]
            head = line[max(0, pos - 4):pos]
            if any(k in tail for k in ('优先', '加分', '放宽', '在读', '或', '本科')):
                continue
            if '或' in head:
                continue
            if any(k in tail for k in ('及以上', '以上', '起', '仅限', '要求')) \
                    or '要求' in head or '仅限' in head:
                return True
    return False


def jd_school_gap(row):
    """JD 明确要求 211/985 且不是“优先/加分”时，视为院校硬门槛不满足。"""
    for line in re.split(r'[\n；;。]', row.get('jd_text') or ''):
        for marker in ('985', '211'):
            pos = line.find(marker)
            if pos == -1:
                continue
            # 只看 985/211 所在的那一小句，避免同一行后面的“优先”把硬要求放过
            end = len(line)
            for sep in '，,；;':
                idx = line.find(sep, pos)
                if idx != -1:
                    end = min(end, idx)
            clause = line[pos:end]
            if '优先' not in clause and '加分' not in clause:
                return True
    return False


def jd_offtarget(jd, direction_raw):
    """JD 写维护型工作（运维/录入/校对/绘图），且没有任何数据方向证据。

    12-19 起两处调整：① 移除「数据治理/元数据管理/技术文档」（真数仓分支，误杀）；
    ② 处置从转人工改为直接拒，否则人工量没减少。
    判据用对口分而不是「有没有抽到词」——Excel 这类通用工具不能算数据方向证据。
    """
    text = jd or ''
    lower = text.lower()
    graph = [p for p in R.OFFTARGET_GRAPH_PATTERNS if p.lower() in lower]
    if len(graph) >= 2:
        return graph
    if direction_raw >= R.MIN_DIRECTION_EVIDENCE:
        return []
    hits = [p for p in R.OFFTARGET_JD_PATTERNS if p.lower() in lower]
    return hits if len(hits) >= 2 else []


def evaluate(row, today):
    """返回 ads_job_eval 的一行 dict（不含 id/batch_date）。"""
    # 不在 dim_city 的城市按「排除」处理，而不是按可投处理
    city_tier = row.get('city_tier') or 0
    city_in_scope = row.get('city_in_scope')
    degree_level = row.get('degree_level')
    daily = salary_daily(row)
    daily_max = salary_daily(row, use_max=True)
    floor = salary_floor(row.get('city_name'))
    tag, dir_stage, dir_word = direction(row)

    result = {
        'platform': row['platform'],
        'job_key': row['job_key'],
        'title': row.get('title'),
        'company': row.get('company'),
        'city_name': row.get('city_name'),
        'city_tier': city_tier,
        'salary_raw': row.get('salary_raw'),
        'salary_type': row.get('salary_type'),
        'salary_daily': daily,
        # 仅表示薪资上限是否达到参考底线，不参与是否通过的判断
        'salary_ok': None if daily_max is None else (1 if daily_max >= floor else 0),
        'salary_unknown': 1 if daily is None else 0,
        'degree_level': degree_level,
        'degree_ok': None,
        'days_per_week': row.get('days_per_week'),
        'intern_duration_months': row.get('intern_duration_months'),
        'hr_name': row.get('hr_name'),
        'hr_title': row.get('hr_title'),
        'hr_active': row.get('hr_active'),
        'company_size_level': row.get('company_size_level'),
        'skills_raw': None,
        'skill_hits': 0,
        'direction_tag': tag,
        'pass_flag': 0,
        'needs_manual': 0,
        'reject_stage': None,
        'reject_reason': None,
        'score': 0,
        'score_breakdown': None,
        'rank_no': None,
        'url': row.get('url'),
        'deadline': row.get('deadline'),
        'first_seen_date': row.get('first_seen_date'),
        'last_seen_date': row.get('last_seen_date'),
        'rule_version': R.RULE_VERSION,
    }

    if degree_level is not None:
        result['degree_ok'] = 1 if degree_level <= 2 else 0

    # 1. 硬门槛：范围由 dim_city.in_scope 决定，档位只管成本打分
    if not city_in_scope:
        result.update(reject_stage='hard',
                      reject_reason=('城市不在投递范围（tier %s）' % city_tier
                                     if city_in_scope == 0 else '城市未登记（不在 dim_city）'))
        return result
    if degree_level in (3, 4):
        result.update(reject_stage='hard', reject_reason='学历要求硕士及以上')
        return result
    if degree_level is None:
        result.update(needs_manual=1, reject_stage='manual', reject_reason='学历未知，需人工确认')
        return result
    if jd_degree_gap(row):
        result.update(reject_stage='hard', reject_reason='JD 要求硕士及以上')
        return result
    deadline = row.get('deadline')
    if deadline and deadline < today:
        result.update(reject_stage='hard', reject_reason='已过截止日期')
        return result

    # 2. 方向过滤
    if tag == '噪声':
        if dir_stage == 'offtarget':
            reason = '伪数据岗：「%s」与数仓开发无关' % dir_word
        else:
            reason = '标题命中「%s」' % dir_word
        result.update(reject_stage='direction', reject_reason=reason)
        return result
    # 伪数据岗 B 级：可能沾边，转人工
    if tag == '待确认':
        result.update(needs_manual=1, reject_stage='manual',
                      reject_reason='标题疑似非数仓岗「%s」，需人工确认' % dir_word)
        return result
    if tag == '未知':
        result.update(reject_stage='direction', reject_reason='标题和 JD 均未命中数据开发方向')
        return result
    # 明确不投的族（数据分析）直接拒：转人工只会制造噪音
    if D.mode_of(tag) == 'reject':
        result.update(reject_stage='direction',
                      reject_reason='方向「%s」不在投递范围' % tag)
        return result
    # 观察族（数据治理/数据架构）转人工确认
    if D.mode_of(tag) == 'manual':
        result.update(needs_manual=1, reject_stage='manual',
                      reject_reason='方向「%s」转人工确认' % tag)
        return result

    # 院校硬性要求：明确 211/985（非“优先/加分”）直接不投
    if jd_school_gap(row):
        result.update(reject_stage='hard', reject_reason='要求 211/985 院校')
        return result

    # 届别：27届优先/均可/及以后转人工，明确限 24–27 届才排除
    grad_stage, grad_reason = graduation(row.get('title'))
    if grad_stage == 'hard':
        result.update(reject_stage='hard', reject_reason=grad_reason)
        return result
    if grad_stage == 'manual':
        result.update(needs_manual=1, reject_stage='manual', reject_reason=grad_reason)
        return result

    # 每周出勤：超过 5 天意味着每周休息不足 2 天
    days = row.get('days_per_week')
    if days is not None and days > R.MAX_DAYS_PER_WEEK:
        result.update(
            reject_stage='hard',
            reject_reason='每周要求 %d 天，超过可出勤 %d 天（休息不足 2 天）'
                          % (days, R.MAX_DAYS_PER_WEEK))
        return result

    # 3. JD 硬性要求：技能栈没覆盖的关键项转人工，不直接投
    gaps = jd_hard_gaps(row)
    if gaps:
        result.update(needs_manual=1, reject_stage='manual',
                      reject_reason='JD硬性要求未覆盖：' + '、'.join(gaps))
        return result

    # 3.1 JD 只写维护型工作且没有数据方向证据：判不对口（ads-v12 起直接拒，不再转人工）
    skills, matched = _skill_profile(row)
    direction_raw = _direction_score(skills)
    off = jd_offtarget(row.get('jd_text') or '', direction_raw)
    if off:
        result.update(reject_stage='direction',
                      reject_reason='JD无数据方向证据，只写维护型工作：' + '、'.join(off[:3]))
        return result

    # 4. 薪资只影响排序，不淘汰：面议、低于底线都继续评分

    # 5. 评分：对口分（岗位像不像数仓）+ 匹配分（要求里我掌握多少）
    result['skills_raw'] = ','.join(skills) or None
    result['skill_hits'] = len(matched)
    salary_score = _salary_score(daily_max, floor)
    company_score = _company_score(row)
    city_score = _city_score(city_tier)
    direction_raw = _direction_score(skills)
    match_rate = _match_rate(skills)
    direction_part = round(R.DIRECTION_SCORE_MAX * direction_raw / R.MAX_SKILL_SCORE, 1)
    match_part = round(R.MATCH_SCORE_MAX * match_rate, 1)
    skill_score = round(direction_part + match_part, 1)
    fresh_score = _freshness_score(row.get('last_seen_date'), today)
    hr_score = _hr_score(row.get('hr_active'))
    result['score'] = round(
        company_score + city_score + salary_score + skill_score + fresh_score + hr_score, 1
    )
    result['score_breakdown'] = json.dumps({
        'company': company_score,
        'city': city_score,
        'salary': salary_score,
        'direction': direction_part,
        'match': match_part,
        'skills': skill_score,
        'freshness': fresh_score,
        'hr': hr_score,
    }, ensure_ascii=False, separators=(',', ':'))
    # 数据方向证据不足（如只有 Excel）：判不对口，直接拒（不再因「技能命中 0」转人工）
    if direction_raw < R.MIN_DIRECTION_EVIDENCE:
        result.update(reject_stage='direction',
                      reject_reason='无数据方向信号（仅通用工具词：%s）'
                                    % (','.join(skills) or '无'))
        return result

    result['pass_flag'] = 1
    return result


COLUMNS = [
    'run_id', 'batch_date', 'platform', 'job_key', 'title', 'company', 'city_name', 'city_tier',
    'salary_raw', 'salary_type', 'salary_daily', 'salary_ok', 'salary_unknown',
    'degree_level', 'degree_ok', 'days_per_week', 'intern_duration_months',
    'hr_name', 'hr_title', 'hr_active', 'company_size_level', 'skills_raw', 'skill_hits',
    'direction_tag', 'pass_flag', 'needs_manual', 'reject_stage', 'reject_reason',
    'score', 'score_breakdown', 'rank_no', 'url', 'deadline', 'first_seen_date',
    'last_seen_date', 'rule_version',
]

INSERT_SQL = "INSERT INTO ads_job_eval (%s) VALUES (%s)" % (
    ', '.join(COLUMNS), ', '.join(['%s'] * len(COLUMNS))
)


def main(argv=None):
    parser = argparse.ArgumentParser(description='ADS 岗位筛选评估')
    parser.add_argument('--date', help='评估批次日期，默认今天')
    args = parser.parse_args(argv)
    today = date.fromisoformat(args.date) if args.date else date.today()
    run_id = datetime.now().strftime('%Y%m%d_%H%M%S') + '_' + uuid.uuid4().hex[:4]

    rows = query(
        "SELECT j.*, c.tier AS city_tier, c.in_scope AS city_in_scope FROM dwd_job j "
        "LEFT JOIN dim_city c ON c.city_name = j.city_name "
        "WHERE j.job_type = '实习' AND " + ACTIVE_JOB_SQL.format(alias='j') + ' '
        "ORDER BY j.platform, j.job_key"
    )
    evaluated = [evaluate(row, today) for row in rows]

    passed = [r for r in evaluated if r['pass_flag'] == 1]
    passed.sort(key=lambda r: (
        -r['score'], -(r['salary_daily'] or 0),
        -(r['last_seen_date'].toordinal() if r['last_seen_date'] else 0),
    ))
    for rank, row in enumerate(passed, start=1):
        row['rank_no'] = rank

    params = [
        (run_id, today) + tuple(row[c] for c in COLUMNS if c not in ('run_id', 'batch_date'))
        for row in evaluated
    ]

    with connect() as conn:
        with conn.cursor() as cur:
            if params:
                cur.executemany(INSERT_SQL, params)
        conn.commit()

    manual = sum(1 for r in evaluated if r['needs_manual'] == 1)
    hard = sum(1 for r in evaluated if r['reject_stage'] == 'hard')
    direction_reject = sum(1 for r in evaluated if r['reject_stage'] == 'direction')
    print('ADS 评估 %s（run_id=%s）：共 %d，通过 %d，人工确认 %d，硬门槛拒绝 %d，方向拒绝 %d'
          % (today, run_id, len(evaluated), len(passed), manual, hard, direction_reject))
    for row in passed[:10]:
        print('  %2d. %5.1f  %s | %s | %s | %s'
              % (row['rank_no'], row['score'], row.get('city_name') or '-',
                 row.get('company') or '-', row.get('title') or '-',
                 row.get('salary_raw') or '-'))

    open_panel()


if __name__ == '__main__':
    main()
