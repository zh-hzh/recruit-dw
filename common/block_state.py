# -*- coding: utf-8 -*-
"""平台限制状态与组合轮转游标（本地 JSON）。

为什么放本地文件而不是数据库：
- 它要在「开跑前」判断，那时 MySQL 可能还没被 WSL 拉起来；
- 它只影响本机这一份采集脚本，不属于数仓数据，建表反而多一份要维护的东西。

两份内容：
- blocked    平台被限制到什么时候（撞到限制页时写入，开跑前读取）
- combo_run  每个「平台|城市|关键词」组合最近一次跑过的日期，用来轮转，避免尾部组合饿死
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = Path(os.getenv(
    'JOB_MATCH_STATE', str(ROOT / 'data' / 'state' / 'crawl_state.json')))

# 「将于 2026-12-17 19:28 恢复正常」
_UNTIL_RE = re.compile(
    r'(\d{4})-(\d{2})-(\d{2})\s+(\d{1,2}):(\d{2})')


def _load():
    try:
        with open(STATE_PATH, encoding='utf-8') as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(data):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix('.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, STATE_PATH)


# ------------------------------------------------------------
# 限制期
# ------------------------------------------------------------

def parse_block_until(text):
    """从限制页文案里抠出解封时间；抠不到返回 None。

    只认「将于 … 恢复正常」这种句式，避免把页面上的其它日期当解封时间。
    """
    if not text:
        return None
    for line in str(text).splitlines():
        if '恢复' not in line and '限制' not in line:
            continue
        m = _UNTIL_RE.search(line)
        if m:
            y, mo, d, h, mi = (int(x) for x in m.groups())
            try:
                return datetime(y, mo, d, h, mi)
            except ValueError:
                return None
    return None


def get_block_until(platform):
    """返回该平台记录的解封时间；没记录返回 None。"""
    item = (_load().get('blocked') or {}).get(platform) or {}
    raw = item.get('until')
    if not raw:
        return None
    try:
        return datetime.strptime(raw, '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return None


def set_block_until(platform, until, reason=''):
    """记下限制到期时间。until 为 None 时按 24 小时保守估计。"""
    until = until or (datetime.now() + timedelta(hours=24))
    data = _load()
    data.setdefault('blocked', {})[platform] = {
        'until': until.strftime('%Y-%m-%d %H:%M:%S'),
        'recorded_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'reason': reason,
    }
    _save(data)
    return until


def get_block_reason(platform):
    """返回该平台限制期的原因；没记录返回空串。"""
    return ((_load().get('blocked') or {}).get(platform) or {}).get('reason') or ''


def clear_block(platform):
    data = _load()
    if (data.get('blocked') or {}).pop(platform, None) is not None:
        _save(data)


# ------------------------------------------------------------
# 详情冷却
# ------------------------------------------------------------
# 详情接口额度用完时返回降级响应（HTTP 200、无 jobInfo），列表接口仍正常。
# 这种情况只停详情、不停平台，所以单独存一份，不与 blocked 混用；
# 否则一次 10 分钟的详情冷却会被当成封号，把当天剩余所有组合全部跳过。

def get_detail_pause(platform):
    """返回详情冷却到期时间；没记录或已到期返回 None（到期顺手清掉）。"""
    item = (_load().get('detail_pause') or {}).get(platform) or {}
    raw = item.get('until')
    if not raw:
        return None
    try:
        until = datetime.strptime(raw, '%Y-%m-%d %H:%M:%S')
    except ValueError:
        return None
    if until <= datetime.now():
        clear_detail_pause(platform)
        return None
    return until


def set_detail_pause(platform, until, reason=''):
    """记下详情冷却到期时间；只影响详情，列表采集照常。"""
    until = until or (datetime.now() + timedelta(minutes=10))
    data = _load()
    data.setdefault('detail_pause', {})[platform] = {
        'until': until.strftime('%Y-%m-%d %H:%M:%S'),
        'recorded_at': datetime.now().strftime('%Y-%m-%d %H:%M:%S'),
        'reason': reason,
    }
    _save(data)
    return until


def clear_detail_pause(platform):
    data = _load()
    if (data.get('detail_pause') or {}).pop(platform, None) is not None:
        _save(data)


# ------------------------------------------------------------
# 组合轮转
# ------------------------------------------------------------

def _combo_key(platform, city, keyword):
    return '%s|%s|%s' % (platform, city, keyword)


def get_last_run(platform, city, keyword):
    """该组合最近一次跑过的日期（YYYY-MM-DD）；没跑过返回 None。"""
    return (_load().get('combo_run') or {}).get(_combo_key(platform, city, keyword))


def mark_run(platform, city, keyword, when=None):
    data = _load()
    data.setdefault('combo_run', {})[_combo_key(platform, city, keyword)] = \
        (when or datetime.now()).strftime('%Y-%m-%d')
    _save(data)


def rotation_order(platform, combos):
    """把组合按「最久没跑过」排序，同一档内保持原优先级顺序。

    combos 为 [(city, keyword), ...]，原顺序即优先级。从未跑过的排最前，
    这样预算不够时先补欠得最久的，而不是永远只跑排头那几个。
    """
    def key(item):
        city, keyword = item
        last = get_last_run(platform, city, keyword)
        return (last or '', )      # '' 最小 → 从未跑过的优先

    decorated = sorted(
        enumerate(combos),
        key=lambda pair: (key(pair[1])[0], pair[0]),
    )
    return [item for _, item in decorated]
