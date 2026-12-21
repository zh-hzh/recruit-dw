# -*- coding: utf-8 -*-
"""BOSS 浏览器与城市配置。"""

import json
import os

from DrissionPage import ChromiumOptions

from sources.browser_finder import find_chrome_browser

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CITY_DATA_PATH = os.path.join(ROOT, 'configs', 'weizhi.json')

# 直接复用 boss-crawler 已经登录的浏览器 profile，避免重新扫码。
USER_DATA_DIR = os.getenv(
    'BOSS_USER_DATA_DIR',
    r'D:\projects\boss-crawler\assets\chrome_user_data',
)
os.makedirs(USER_DATA_DIR, exist_ok=True)

co = ChromiumOptions()
_browser = find_chrome_browser()
if _browser:
    co.set_browser_path(_browser)
co.no_imgs(False)
co.set_argument('--user-data-dir', USER_DATA_DIR)
co.set_argument('--exclude-switches=enable-automation')
# 2026-12-21：Chrome 新版已不再支持 --disable-blink-features=AutomationControlled，
# 启动时反而会打印「不受支持的标志」警告，等于主动暴露自动化。
# 隐藏 navigator.webdriver 改由 CDP 注入完成，见 common/browser_session.apply_stealth。
# 固定调试端口：面板/采集/投递都接同一个浏览器，共用一份登录 cookie
co.set_local_port(9222)

# 列表/详情都在等真实接口响应（listen.wait），固定 sleep 只是防封保险。
# 原来 1.5 / 3.0 秒是无条件等待，页面对了也要等满，占了大半耗时。
#
# 2026-12-15 / 12-16 三次 403（code=32，页面给出解封时间）复盘：
# 触发时当天累计请求分别为 1093、约 1300、1243 次（列表+详情），速率只有 14–40 次/分钟，
# 说明 BOSS 卡的是「当天累计请求量」约 1200–1300，不是瞬时速率。
# 所以降速没有意义：真正的手段是限制每天翻多少页（run_daily 的日预算 + 下面的软停止），
# 间隔只保留防封保险值，恢复到旧版 0.5 / 0.8。
SLEEP_PAGE = float(os.getenv('BOSS_SLEEP_PAGE', '0.5'))
SLEEP_DETAIL = float(os.getenv('BOSS_SLEEP_DETAIL', '0.8'))

# 软停止：一页里新增的实习岗（jobType=4 且本组还没出现过）少于 3 条，
# 说明已经翻过有效区间、开始吃噪声；连续 2 页如此就停止翻页。
# 这样上海供给多会自然翻到上限，徐州供给少翻几页自己停，不用给每个城市拍一个页数。
MIN_NEW_PER_PAGE = 3
SOFT_STOP_PAGES = 2
# 详情队列的岗位类型：BOSS 原值 0 全职 / 4 实习 / 5 校招 / 6 兼职。
# 列表全量入库，只有这里列出的类型才发详情请求；现在是 (4,)，
# 要连带校招一起抓就改成 (4, 5)，不用改表结构（detail 表不按类型设约束）。
BOSS_DETAIL_JOB_TYPES = (4,)
# 大量请求后 BOSS 会踢登录态。等 60 秒太短：看到提示再去拿手机扫码经常已经超时，
# 12-21 补抓就是这样静默失败（控制台一行字，没弹通知）。改成 180 秒 + 桌面通知。
LOGIN_TIMEOUT = 180


def resolve_city(name):
    """城市名 → BOSS city code；认不出来返回 None。"""
    name = (name or '').strip()
    if not name or name in ('全国', '不限', '100010000'):
        return '100010000'
    if name.isdigit():
        return name

    try:
        with open(CITY_DATA_PATH, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, json.JSONDecodeError):
        return None

    zp = data.get('zpData', {})
    cities = list(zp.get('hotCitySites', []))
    for group in zp.get('siteGroup', []):
        cities.extend(group.get('cityList', []))

    for city in cities:
        if city.get('name') == name:
            return str(city.get('code'))
    for city in cities:
        if name in (city.get('name') or ''):
            return str(city.get('code'))
    return None
