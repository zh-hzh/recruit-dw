# -*- coding: utf-8 -*-
"""MySQL 连接与基础操作。"""

import subprocess
import sys
import time
from contextlib import contextmanager

import pymysql

from .config import MYSQL

WSL_MYSQL_START = ['wsl.exe', '-d', 'Ubuntu', '-u', 'root', '-e',
                   'systemctl', 'start', 'mysql']


def _start_wsl_mysql():
    """Windows 侧按需拉起 WSL 里的 MySQL。

    WSL 空闲会自动退出，连带 MySQL 一起停。这里在连不上时叫醒一次，
    比让 WSL 常驻省资源；非 Windows 或 WSL 未安装时静默失败。
    """
    if sys.platform != 'win32':
        return False
    try:
        subprocess.run(WSL_MYSQL_START, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                       timeout=60, check=False)
        return True
    except Exception:
        return False


def _connect():
    return pymysql.connect(
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
        **MYSQL,
    )


def connect():
    try:
        return _connect()
    except pymysql.err.OperationalError as exc:
        # 2003 = 连不上，1053 = 服务器正在关闭（WSL 空闲退出），都尝试拉起
        if exc.args[0] not in (2003, 1053) or not _start_wsl_mysql():
            raise
        print('[db] MySQL 未响应，已尝试启动 WSL 中的 MySQL，等待重连')
        # 轮询重连而不是固定 sleep：MySQL 起得快就早返回，不让每次唤醒都白等 5 秒
        deadline = time.time() + 20
        while True:
            time.sleep(0.5)
            try:
                return _connect()
            except pymysql.err.OperationalError:
                if time.time() >= deadline:
                    raise


def execute(sql, params=None):
    """执行单条写语句，返回受影响行数。"""
    with connect() as conn:
        with conn.cursor() as cur:
            affected = cur.execute(sql, params or ())
        conn.commit()
        return affected


def insert_returning_id(sql, params=None):
    """执行 INSERT，返回自增主键。"""
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            last_id = cur.lastrowid
        conn.commit()
        return last_id


def query(sql, params=None):
    """执行查询，返回 list[dict]。"""
    with connect() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params or ())
            return cur.fetchall()


def executemany(sql, seq_params):
    """批量写：共用一个连接和一次提交，比逐行 execute 快一个数量级。"""
    seq_params = list(seq_params)
    if not seq_params:
        return 0
    conn = connect()
    try:
        with conn.cursor() as cur:
            affected = cur.executemany(sql, seq_params)
        conn.commit()
        return affected
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@contextmanager
def stream_query(sql, params=None):
    """流式查询：结果边读边用，不在内存里堆完整结果集。"""
    conn = connect()
    try:
        cur = conn.cursor(pymysql.cursors.SSDictCursor)
        cur.execute(sql, params or ())
        yield cur
    finally:
        conn.close()
