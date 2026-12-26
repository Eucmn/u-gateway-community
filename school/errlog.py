"""后台出错留痕。

原来不少地方写的是 `except Exception: pass`，出了错一点痕迹都没有 ——
功能明明停了，页面上看不出来，日志里也查不到。

这里只做一件事：把「哪个功能、什么错」记一行到
data/school/errors.log，然后照旧往下走，不改任何业务流程。
记不进去也不抛异常，绝不能因为它把正事搞坏。
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json, os, sys, threading, time

PATH = (_data_home() + '/school/errors.log')
MAX_BYTES = 2 * 1024 * 1024   # 超过 2MB 轮转一份 .1
DEDUPE = 300                  # 同一个地方同一个错，5 分钟内只记一次

_lock = threading.Lock()
_seen = {}


def note(where, extra='', *, message=None):
    """在 except 块里调用。没有异常在抛就什么也不做。"""
    try:
        exc = sys.exc_info()[1]
        if exc is None:
            return
        tb = sys.exc_info()[2]
        while tb is not None and tb.tb_next is not None:
            tb = tb.tb_next
        line = ''
        if tb is not None:
            line = '%s:%d' % (os.path.basename(tb.tb_frame.f_code.co_filename), tb.tb_lineno)
        kind = type(exc).__name__
        msg = str(exc if message is None else message)[:300]
        now = int(time.time())
        sig = (where, kind, msg)
        with _lock:
            if now - _seen.get(sig, 0) < DEDUPE:
                return
            if len(_seen) > 500:
                _seen.clear()
            _seen[sig] = now
        rec = {'at': now, 'where': where, 'line': line, 'type': kind, 'msg': msg}
        if extra:
            rec['extra'] = str(extra)[:200]
        try:
            size = os.path.getsize(PATH)
        except OSError:
            size = 0
        if size > MAX_BYTES:
            try:
                os.replace(PATH, PATH + '.1')
            except OSError:
                pass
        with open(PATH, 'a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass
