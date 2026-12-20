# -*- coding: utf-8 -*-
"""BOSS 主动打招呼：读 ads_application 的待打招呼记录，打开岗位点“立即沟通”并发送招呼语。

BOSS 没有“投递简历”这一步：先打招呼，HR 回复并同意后才交换简历，所以成功后记“已打招呼”。
"""

from __future__ import annotations

import os
import random
import time
import traceback
from datetime import datetime

from DrissionPage import WebPage

from common.db import query, execute
from common.notify import notify
from config.greeting import availability_text, profile_intro
from sources.boss.config import co, LOGIN_TIMEOUT

DEBUG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))), 'data', 'apply_debug')
RESUME_PDF = os.getenv(
    'BOSS_RESUME_PDF',
    os.path.join(os.path.dirname(DEBUG_DIR), 'resume', 'resume.pdf'),
)
RESUME_IMAGE = os.path.join(os.path.dirname(DEBUG_DIR), 'resume', 'boss_resume.png')
PAGE_WAIT = 3.0
APPLY_DELAY = 15.0

CHAT_BUTTONS = (
    'css:.btn-startchat',
    'text:立即沟通',
    'text:继续沟通',
)
CHAT_INPUTS = (
    'css:.startchat-dialog textarea.input-area',
    'css:.startchat-dialog textarea',
    'css:#chat-input',
    'css:.chat-input',
    'css:div[contenteditable="true"]',
    'tag:textarea',
)
SEND_BUTTONS = (
    'css:.startchat-dialog .send-message',
    'css:.btn-send',
    'css:.chat-op .btn-send',
    'text:发送',
)
CLOSED_MARKERS = ('职位已关闭', '停止招聘', '该职位已下线', '职位已失效')
SENT_MARKERS = ('发送成功', '消息已发送')


def make_page():
    """固定 9222 端口：已有浏览器时 DrissionPage 会自动复用，登录态共享。"""
    return WebPage(chromium_options=co)


def body_text(page):
    try:
        return page.ele('tag:body', timeout=1).text or ''
    except Exception:
        return ''


LOGIN_SELECTORS = (
    'css:.qrcodeimg-box',
    'css:.sign-tab',
    'css:form[action*="/wapi/zppassport/login"]',
)
QR_EXPIRED_MARKERS = (
    '二维码已失效', '二维码失效', '二维码已过期', '二维码过期',
    '点击刷新', '刷新二维码',
)


def _has_visible(page, selectors):
    for sel in selectors:
        try:
            ele = page.ele(sel, timeout=0.6)
            if ele and _visible(ele):
                return True
        except Exception:
            continue
    return False


def is_logged_in(page):
    url = (page.url or '').lower()
    if 'login' in url or 'security-check' in url:
        return False
    if _has_visible(page, LOGIN_SELECTORS):
        return False
    try:
        if page.ele('css:.login-btn', timeout=1):
            return False
        if page.ele('css:.geetest_panel', timeout=1):
            return False
    except Exception:
        pass
    text = body_text(page)
    if '退出登录' in text:
        return True
    if '登录/注册' in text:
        return False
    return True


def ensure_login(page):
    page.get('https://www.zhipin.com/web/geek/jobs')
    time.sleep(PAGE_WAIT)
    if is_logged_in(page):
        return True
    print('  [!] 未登录 BOSS，请在打开的浏览器中扫码（最长等 %d 秒）'
          % LOGIN_TIMEOUT)
    notify('需要登录 BOSS', '请扫码登录，登录后 worker 会自动继续')
    start = time.time()
    while time.time() - start < LOGIN_TIMEOUT:
        time.sleep(3)
        if is_logged_in(page):
            print('  [OK] 登录成功')
            return True
        refresh_qr(page)
    return False


def refresh_qr(page):
    """登录二维码过期时自动点“刷新”，避免刚扫就提示失效。"""
    text = body_text(page)
    if not any(marker in text for marker in QR_EXPIRED_MARKERS):
        return False
    for sel in ('text:刷新', 'text:点击刷新', 'text:刷新二维码', 'text:重新获取'):
        try:
            ele = page.ele(sel, timeout=0.5)
            if ele and _visible(ele):
                ele.click()
                time.sleep(0.5)
                return True
        except Exception:
            pass
    return False


def find_chat_button(page):
    for sel in CHAT_BUTTONS:
        try:
            first = None
            for ele in page.eles(sel, timeout=2):
                if first is None:
                    first = ele
                if _visible(ele):
                    return ele
            if first is not None:
                return first
        except Exception:
            pass
    return None


def find_chat_input(page):
    for sel in CHAT_INPUTS:
        try:
            for ele in page.eles(sel, timeout=2):
                if _visible(ele):
                    return ele
        except Exception:
            pass
    return None


def _input_value(ele):
    try:
        value = ele.value
    except Exception:
        value = ''
    if not value:
        try:
            value = ele.text
        except Exception:
            value = ''
    return str(value or '').strip()


def send_greeting(page, ele, greeting):
    """用真实键盘输入招呼语并发送，确认输入框已清空才算成功。"""
    try:
        ele.click()
        time.sleep(0.3)
        try:
            ele.clear()
        except Exception:
            pass
        page.actions.type(greeting)
        time.sleep(0.8)
        if not _input_value(ele):
            return False, '招呼语输入失败'
        # BOSS 聊天框回车即发送
        try:
            page.actions.key_down('ENTER')
            page.actions.key_up('ENTER')
        except Exception:
            pass
        time.sleep(2)
        if not _input_value(ele) and greeting[:15] in body_text(page):
            return True, None
        # 回车没生效时再点发送按钮
        btn = find_send_button(page)
        if btn:
            try:
                btn.click()
            except Exception:
                try:
                    btn.click(by_js=True)
                except Exception:
                    pass
            time.sleep(2)
        if not _input_value(ele) and greeting[:15] in body_text(page):
            return True, None
        return False, '招呼语仍停留在输入框，未发送'
    except Exception as exc:
        return False, '发送招呼语异常：%s' % exc


def _visible(ele):
    try:
        size = ele.rect.size
        return bool(size and size[0] > 0 and size[1] > 0)
    except Exception:
        return False


def find_send_button(page):
    for sel in SEND_BUTTONS:
        try:
            for ele in page.eles(sel, timeout=2):
                if _visible(ele):
                    return ele
        except Exception:
            pass
    return None


def save_debug(page, job_key, tag):
    os.makedirs(DEBUG_DIR, exist_ok=True)
    stamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    base = os.path.join(DEBUG_DIR, '%s_%s_%s' % (stamp, job_key, tag))
    try:
        with open(base + '.html', 'w', encoding='utf-8') as f:
            f.write(page.html)
    except Exception:
        pass
    try:
        page.get_screenshot(path=base + '.png', full_page=True)
    except Exception:
        pass
    return base


def ensure_resume_image():
    """把投递用 PDF 首页渲染成图片，供 BOSS 聊天里直接发图。"""
    if not RESUME_PDF or not os.path.exists(RESUME_PDF):
        return RESUME_IMAGE if os.path.exists(RESUME_IMAGE) else None
    try:
        if (os.path.exists(RESUME_IMAGE)
                and os.path.getmtime(RESUME_IMAGE) >= os.path.getmtime(RESUME_PDF)):
            return RESUME_IMAGE
        os.makedirs(os.path.dirname(RESUME_IMAGE), exist_ok=True)
        import pymupdf
        doc = pymupdf.open(RESUME_PDF)
        pix = doc[0].get_pixmap(matrix=pymupdf.Matrix(2, 2))
        pix.save(RESUME_IMAGE)
        return RESUME_IMAGE
    except Exception as exc:
        print('    [警告] 简历图片生成失败：%s' % exc)
        return None


def send_resume_image(page, image_path):
    """打完招呼后紧跟着发一张简历图片；失败只提示，不影响“已打招呼”。"""
    if not image_path:
        print('    [警告] 没有可用的简历图片，跳过发送')
        return False
    target = None
    try:
        for ele in page.eles('css:input[type=file]', timeout=2):
            accept = ele.attr('accept') or ''
            if 'image' in accept and 'pdf' not in accept:
                target = ele
                break
    except Exception:
        pass
    if not target:
        print('    [警告] 没有找到图片上传入口')
        return False
    try:
        target.input(image_path)
    except Exception as exc:
        print('    [警告] 简历图片上传失败：%s' % exc)
        return False
    time.sleep(2.5)
    # 若图片进入预览态，再点一次发送
    btn = find_send_button(page)
    if btn and 'disabled' not in (btn.attr('class') or ''):
        try:
            btn.click()
        except Exception:
            try:
                btn.click(by_js=True)
            except Exception:
                pass
    time.sleep(2)
    print('    已发送简历图片')
    return True


def pending_applications(limit=3, app_id=None):
    sql = ("SELECT id, job_key, title, company, url, greeting_text "
           "FROM ads_application "
           "WHERE platform = 'boss' AND status IN ('待打招呼', '待投递')")
    params = []
    if app_id:
        sql += ' AND id = %s'
        params.append(app_id)
    sql += ' ORDER BY id'
    if limit and not app_id:
        sql += ' LIMIT %s'
        params.append(limit)
    return query(sql, tuple(params))


def mark_application(app_id, status, error=None):
    # 只回写仍在队列中的记录，避免覆盖用户运行期间的撤销/人工修改
    if status == '已打招呼':
        # 招呼发出去的那一刻对方必然还没读（BOSS 列表里显示「送达」），
        # 所以直接记「未读」；日后在面板上看到「已读」再点一下纠正。
        execute("UPDATE ads_application SET status = '已打招呼', read_state = '未读', "
                "error_msg = NULL, applied_at = NOW(), last_action_at = NOW() "
                "WHERE id = %s AND status IN ('待投递', '待打招呼')", (app_id,))
    else:
        execute("UPDATE ads_application SET status = %s, error_msg = %s, "
                "last_action_at = NOW() "
                "WHERE id = %s AND status IN ('待投递', '待打招呼')",
                (status, error, app_id))


def default_greeting(app):
    """历史记录没有 greeting_text 时的兜底：不写具体技能，避免夸大。"""
    text = '您好，我是%s。' % profile_intro()
    avail = availability_text()
    if avail:
        text += avail + '。'
    text += '有数据相关的学习和实践经历，和岗位方向比较匹配。'
    text += '方便的话把简历发您看看？'
    return text


def apply_one(page, app, dry_run=False):
    url = app.get('url') or 'https://www.zhipin.com/job_detail/%s.html' % app['job_key']
    print('\n  · %s / %s' % (app['title'], app['company']))
    print('    %s' % url)
    page.get(url)
    time.sleep(PAGE_WAIT)

    text = body_text(page)
    if any(marker in text for marker in CLOSED_MARKERS):
        return 'failed', '岗位已关闭'

    btn = find_chat_button(page)
    if not btn:
        if '已沟通' in text or '继续沟通' in text:
            return 'greeted', '页面已显示已沟通'
        save_debug(page, app['job_key'], 'no_chat_button')
        return 'failed', '未找到“立即沟通”按钮'

    if dry_run:
        print('    [dry-run] 沟通按钮：%s' % (btn.text or '').strip())
        return 'dry-run', None

    print('    点击：%s' % (btn.text or '').strip())
    try:
        btn.click()
    except Exception:
        try:
            btn.click(by_js=True)
        except Exception:
            save_debug(page, app['job_key'], 'chat_click_failed')
            return 'failed', '点击“立即沟通”失败'
    time.sleep(4)

    greeting = (app.get('greeting_text') or '').strip() or default_greeting(app)
    image_path = ensure_resume_image()

    # 第一次点击通常只弹小窗；重新打开岗位页点“继续沟通”，进入完整聊天页
    print('    进入完整聊天页发送招呼语和图片')
    page.get(url)
    time.sleep(PAGE_WAIT)
    for _ in range(3):
        reopen = find_chat_button(page)
        if reopen and '继续' in (reopen.text or ''):
            try:
                reopen.click()
            except Exception:
                try:
                    reopen.click(by_js=True)
                except Exception:
                    pass
            time.sleep(4)
            break
        time.sleep(2)
        page.refresh()

    input_ele = find_chat_input(page)
    if not input_ele:
        save_debug(page, app['job_key'], 'no_chat_input')
        return 'failed', '没有找到聊天输入框，可能被安全验证拦截'

    ok, reason = send_greeting(page, input_ele, greeting)
    if not ok:
        save_debug(page, app['job_key'], 'send_unknown')
        return 'failed', reason
    send_resume_image(page, image_path)
    return 'greeted', None


def run(limit=3, app_id=None, dry_run=False):
    apps = pending_applications(limit, app_id)
    if not apps:
        print('没有待打招呼的 BOSS 岗位')
        return

    page = make_page()
    try:
        if not dry_run and not ensure_login(page):
            notify('BOSS 打招呼暂停', '登录超时，未执行打招呼')
            print('登录超时，退出')
            return

        success = failed = 0
        for index, app in enumerate(apps):
            try:
                result, msg = apply_one(page, app, dry_run=dry_run)
            except Exception as exc:
                traceback.print_exc()
                result, msg = 'failed', '执行异常：%s' % exc
            if result == 'greeted':
                mark_application(app['id'], '已打招呼')
                success += 1
                print('    [OK] 已打招呼')
            elif result == 'failed':
                mark_application(app['id'], '失败', msg)
                failed += 1
                print('    [FAIL] %s' % msg)
            if index < len(apps) - 1:
                delay = APPLY_DELAY + random.uniform(0, 5)
                print('    等待 %.1f 秒' % delay)
                time.sleep(delay)

        if not dry_run:
            notify('BOSS 打招呼完成', '成功 %d，失败 %d' % (success, failed))
    finally:
        print('浏览器保持打开，下次运行复用登录态')


def login():
    page = make_page()
    try:
        return ensure_login(page)
    finally:
        print('浏览器保持打开，下次运行复用登录态')


def inspect(limit=1, app_id=None):
    apps = pending_applications(limit, app_id)
    if not apps:
        print('没有待打招呼的 BOSS 岗位')
        return
    app = apps[0]
    page = make_page()
    try:
        if not ensure_login(page):
            print('登录超时，退出')
            return
        url = app.get('url') or 'https://www.zhipin.com/job_detail/%s.html' % app['job_key']
        page.get(url)
        time.sleep(PAGE_WAIT)
        btn = find_chat_button(page)
        print('标题：%s / %s' % (app['title'], app['company']))
        print('地址：%s' % url)
        print('按钮：%s' % ((btn.text or '').strip() if btn else '未找到'))
        save_debug(page, app['job_key'], 'inspect')
        print('调试文件已保存到 %s' % DEBUG_DIR)
    finally:
        print('浏览器保持打开，下次运行复用登录态')
