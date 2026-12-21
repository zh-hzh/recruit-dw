# -*- coding: utf-8 -*-
"""浏览器 profile 与会话复用。

BOSS / 实习僧各自使用一个固定 profile 和固定调试端口：
- 面板“打开岗位”用同一个 profile 打开链接，登录一次即可；
- 采集和投递 worker 启动时如果发现端口已存在，会直接接入同一个浏览器，
  不再另开实例，所以 cookie 和登录态是同一份。
"""

import ctypes
import os
import subprocess
import time
import urllib.request
from ctypes import wintypes

import psutil

from common.config import ROOT
from sources.browser_finder import find_chrome_browser

BOSS_PORT = 9222
SHIXISENG_PORT = 9223
BOSS_PROFILE = os.getenv(
    'BOSS_USER_DATA_DIR',
    r'D:\projects\boss-crawler\assets\chrome_user_data',
)
SHIXISENG_PROFILE = os.getenv(
    'SHIXISENG_USER_DATA_DIR',
    os.path.join(ROOT, 'data', 'browser', 'shixiseng_user_data'),
)
# 调试实例复用同一个浏览器，标签页只增不减时 Edge 会吃满内存，这里限制上限
MAX_TABS = int(os.getenv('JOB_MATCH_MAX_TABS', '6'))


def debug_alive(port):
    """调试端口是否已有浏览器在监听。"""
    try:
        urllib.request.urlopen(
            'http://127.0.0.1:%d/json/version' % port, timeout=0.6)
        return True
    except Exception:
        return False


def _profile_pids(profile_dir):
    """找到使用指定 profile 的 Edge 主进程。"""
    leaf = os.path.basename(profile_dir.rstrip('\\/')).lower()
    pids = set()
    for proc in psutil.process_iter(['name', 'cmdline']):
        try:
            if 'msedge' not in (proc.info['name'] or '').lower():
                continue
            cmdline = ' '.join(proc.info['cmdline'] or []).lower()
            if leaf and leaf in cmdline:
                pids.add(proc.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
    return pids


def _focus_windows(pids):
    if not pids:
        return False
    user32 = ctypes.windll.user32
    hwnds = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum(hwnd, _):
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and user32.IsWindowVisible(hwnd):
            if user32.GetWindowTextLengthW(hwnd) > 0:
                hwnds.append(hwnd)
        return True

    user32.EnumWindows(_enum, 0)
    if not hwnds:
        return False
    for hwnd in hwnds:
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        fg = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(fg, None)
        t_tid = user32.GetWindowThreadProcessId(hwnd, None)
        if fg_tid and t_tid and fg_tid != t_tid:
            user32.AttachThreadInput(fg_tid, t_tid, True)
        user32.SetForegroundWindow(hwnd)
        user32.BringWindowToTop(hwnd)
        if fg_tid and t_tid and fg_tid != t_tid:
            user32.AttachThreadInput(fg_tid, t_tid, False)
    return True


def focus_browser(profile_dir, wait=0):
    """把指定 profile 的 Edge 窗口切到前台，最多等 wait 秒等窗口出现。"""
    end = time.time() + wait
    while True:
        if _focus_windows(_profile_pids(profile_dir)):
            return True
        if time.time() >= end:
            return False
        time.sleep(0.5)


def trim_tabs(browser, keep=None):
    """标签页超过上限时关掉最早打开的，保留当前活动页；失败不影响打开链接。"""
    keep = MAX_TABS if keep is None else keep
    try:
        tabs = browser.get_tabs()
    except Exception:
        return 0
    if len(tabs) <= keep:
        return 0
    try:
        active = browser.latest_tab.tab_id
    except Exception:
        active = None
    closed = 0
    for tab in tabs[:len(tabs) - keep]:
        try:
            if active and tab.tab_id == active:
                continue
            tab.close()
            closed += 1
        except Exception:
            continue
    return closed


STEALTH_JS = ("Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
              "window.chrome = window.chrome || {runtime: {}};")


def apply_stealth(page):
    """抹掉 navigator.webdriver 这类自动化标记。

    Chrome 新版已不支持 --disable-blink-features=AutomationControlled（启动时还会
    打印「不受支持的标志」警告），所以改为 CDP 注入：对后续导航生效，并对当前页补一次。
    """
    ok = False
    try:
        page.run_cdp('Page.addScriptToEvaluateOnNewDocument', source=STEALTH_JS)
        ok = True
    except Exception:
        pass
    try:
        page.run_js(STEALTH_JS)
        ok = True
    except Exception:
        pass
    return ok


def open_url(profile_dir, port, url):
    """用指定 profile 打开链接；已有实例时只新开标签页，并把窗口切到前台。"""
    os.makedirs(profile_dir, exist_ok=True)
    if debug_alive(port):
        try:
            from DrissionPage import Chromium
            browser = Chromium(addr_or_opts='127.0.0.1:%d' % port)
            tab = browser.new_tab(url)
            try:
                tab.set.activate()
            except Exception:
                pass
            try:
                tab.set.window.max()
            except Exception:
                pass
            closed = trim_tabs(browser)
            if closed:
                print('[browser] 关闭 %d 个旧标签页，保留最近 %d 个' % (closed, MAX_TABS))
            focus_browser(profile_dir)
            return True
        except Exception:
            pass
    browser_path = find_chrome_browser()
    if not browser_path:
        return False
    subprocess.Popen([
        browser_path,
        '--user-data-dir=%s' % profile_dir,
        '--remote-debugging-port=%d' % port,
        '--exclude-switches=enable-automation',
        '--start-maximized',
        url,
    ])
    focus_browser(profile_dir, wait=10)
    return True
