
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

# -*- coding: utf-8 -*-
"""基础素材包：把固定包整体导入一个圈。纯本地，不调模型。"""
import filelock_compat as fcntl
import json
import logging
import os
import sqlite3
import threading
import time

BASE = (_data_home() + '/base/materials.sqlite3')
LOCK_FILE = (_data_home() + '/school/.base-import.lock')
MARKER_SCOPE = 'base_materials_imported'

_LOCK = threading.Lock()
_RUNNING = set()


def available(base_path=None):
    return os.path.exists(base_path or BASE)


def import_to(con, circle, batch=200, pause=0.02, base_path=None):
    """把基础包整体导入指定圈。返回各类计数。

    不调任何模型：add() 里只有本地敏感词判断和查重，全是免费规则。
    """
    bp = base_path or BASE
    if not available(bp):
        return {'error': '基础包不存在'}
    import material_store
    src = sqlite3.connect('file:%s?mode=ro' % bp, uri=True)
    added = existing = skipped = bad = 0
    try:
        total = src.execute('select count(*) from materials').fetchone()[0]
        rows = src.execute('select source,value from materials order by id')
        n = 0
        for source, raw in rows:
            try:
                value = json.loads(raw)
            except Exception:
                bad += 1
                continue
            try:
                r = material_store.add(con, circle, source, value, check_dup=False)
            except Exception:
                bad += 1
                continue
            if r == 'added':
                added += 1
            elif r == 'existing':
                existing += 1
            elif r in ('skipped', 'blocked'):
                skipped += 1
            n += 1
            if n % batch == 0:
                con.commit()
                if pause:
                    time.sleep(pause)
        con.commit()
    finally:
        src.close()
    return {'total': total, 'added': added, 'existing': existing,
            'skipped': skipped, 'bad': bad}


def needs_import(con, circle, min_existing=15000):
    """未标记已导入且当前圈素材少于阈值（默认 15000，防止中途中断后无法补齐，且不误伤已导完老圈）时返回 True。"""
    try:
        done = con.execute(
            'SELECT 1 FROM settings WHERE circle=? AND scope=?',
            (str(circle), MARKER_SCOPE),
        ).fetchone()
        if done:
            return False
        if not con.execute("SELECT 1 FROM sqlite_master WHERE name='material_catalog'").fetchone():
            return True
        cnt = con.execute(
            'SELECT COUNT(*) FROM material_catalog WHERE circle=?',
            (str(circle),),
        ).fetchone()[0]
        return int(cnt or 0) < int(min_existing)
    except sqlite3.Error:
        return False


def ensure_async(db_path, circle, *, delay=2, min_existing=15000, base_path=None, lock_file=None):
    """后台线程异步导入基础素材包（进程内去重 + 跨进程串行锁，不阻塞主线程）。"""
    cid = str(circle or '').strip()
    bp = base_path or BASE
    if not cid.isdigit() or not available(bp):
        return False
    key = (str(db_path), cid)
    with _LOCK:
        if key in _RUNNING:
            return False
        _RUNNING.add(key)

    def _run():
        lf = None
        try:
            if delay and delay > 0:
                time.sleep(delay)
            # 先快速只读判一次，已达标直接跳过，不抢跨进程锁。
            c0 = sqlite3.connect(str(db_path), timeout=15)
            c0.execute('PRAGMA busy_timeout=15000')
            try:
                if not needs_import(c0, cid, min_existing=min_existing):
                    return
            finally:
                c0.close()

            lpath = lock_file or LOCK_FILE
            try:
                lf = open(lpath, 'a+')
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
            except OSError:
                lf = None

            con = sqlite3.connect(str(db_path), timeout=30)
            con.execute('PRAGMA busy_timeout=30000')
            try:
                if not needs_import(con, cid, min_existing=min_existing):
                    return
                t0 = time.monotonic()
                res = import_to(con, cid, batch=200, pause=0.02, base_path=bp)
                elapsed = round(time.monotonic() - t0, 1)
                if 'error' in res:
                    return
                now = int(time.time())
                meta = dict(res, at=now, elapsed_s=elapsed)
                con.execute(
                    'INSERT OR REPLACE INTO settings(circle,scope,value) VALUES(?,?,?)',
                    (cid, MARKER_SCOPE, json.dumps(meta, ensure_ascii=False)),
                )
                if con.execute("SELECT 1 FROM sqlite_master WHERE name='events'").fetchone():
                    con.execute(
                        'INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                        (cid, 'knowledge', now, json.dumps(dict(action='自动导入基础素材包', **meta), ensure_ascii=False)),
                    )
                con.commit()
                try:
                    import subject_policy
                    meta['swept'] = subject_policy.sweep(con, cid, force=True)
                except Exception:
                    logging.getLogger(__name__).warning('基础素材包导入后清库失败 circle=%s', cid, exc_info=True)
                logging.getLogger(__name__).info('基础素材包自动导入完成 circle=%s %s', cid, meta)
            finally:
                con.close()
        except Exception:
            logging.getLogger(__name__).warning('基础素材包自动导入失败 circle=%s', cid, exc_info=True)
        finally:
            if lf is not None:
                try:
                    fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
                    lf.close()
                except OSError:
                    pass
            with _LOCK:
                _RUNNING.discard(key)

    threading.Thread(target=_run, name=f'base-materials-{cid}', daemon=True).start()
    return True
