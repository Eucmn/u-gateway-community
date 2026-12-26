
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

# -*- coding: utf-8 -*-
"""跨校内容去重台账（2026-11-11）

圈主要求：30 多所学校共用一个素材库，但每天发的内容尽量不一样。
- 同一素材当天只允许一所学校占用；发过的素材 3 天内别校不再用。
- 最终正文当天跨校相似度 >= 85% 的，不再发第二遍。
- 草稿生成时先占位（claim），发布成功才落 usage；草稿作废要 release。
- 宁可少发：候选不够就返回空，不再拿「别校刚发过的」兜底。
"""
import datetime, difflib, hashlib, os, random, re, sqlite3, time
from zoneinfo import ZoneInfo

DB = os.environ.get('HUYOU_USAGE_DB') or os.path.join(os.environ.get('HUYOU_WORK',_data_home()+'/school'), 'content_usage.sqlite3')
WINDOW = 3 * 86400      # 3 天：今天发的，明后天别校不发，第四天起才能再用
SHARDS = 30             # 分片数，让各校优先用自己那一片
LIMIT = 150             # 每次交给选材的候选数（2026-12-01：60 太小，一万多条素材每次只看 60 条，凑不满当天的额度）
TEXT_LIMIT = 0.85       # 最终正文相似度阈值
CLAIM_TTL = 36 * 3600   # 草稿占位最长保留 36 小时，作废后会被清理
TZ = ZoneInfo('Asia/Shanghai')
_READY = False
_WARN = {}


def _warn(what, error):
    """去重库出问题不能把发帖整条停掉；放行，但十分钟内只留一条日志。"""
    now = time.time()
    if now - _WARN.get(what, 0) < 600:
        return
    _WARN[what] = now
    print('[dedup] %s 失败，已放行：%s' % (what, str(error)[:200]), flush=True)


def _schema(con):
    con.execute('CREATE TABLE IF NOT EXISTS usage(digest TEXT NOT NULL, circle TEXT NOT NULL, at INTEGER NOT NULL)')
    con.execute('CREATE INDEX IF NOT EXISTS usage_digest ON usage(digest, at)')
    con.execute('CREATE INDEX IF NOT EXISTS usage_circle ON usage(circle, at)')
    con.execute('CREATE TABLE IF NOT EXISTS claims('
                'day TEXT NOT NULL,digest TEXT NOT NULL,circle TEXT NOT NULL,job TEXT NOT NULL,'
                'at INTEGER NOT NULL,expires INTEGER NOT NULL,state TEXT NOT NULL DEFAULT \'held\','
                'PRIMARY KEY(day,digest))')
    con.execute('CREATE INDEX IF NOT EXISTS claims_job ON claims(job)')
    con.execute('CREATE INDEX IF NOT EXISTS claims_expire ON claims(expires)')
    con.execute('CREATE TABLE IF NOT EXISTS texts('
                'day TEXT NOT NULL,job TEXT NOT NULL,circle TEXT NOT NULL,sig TEXT NOT NULL,'
                'sample TEXT NOT NULL DEFAULT \'\',at INTEGER NOT NULL,state TEXT NOT NULL DEFAULT \'held\','
                'PRIMARY KEY(day,job))')
    con.execute('CREATE INDEX IF NOT EXISTS texts_day ON texts(day,circle)')


def _connect():
    global _READY
    d = os.path.dirname(DB)
    if d and not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
    con = sqlite3.connect(DB, timeout=5, isolation_level=None)
    con.execute('PRAGMA busy_timeout=5000')
    if not _READY:
        con.execute('PRAGMA journal_mode=WAL')
        _schema(con)
        _READY = True
    return con


def ensure():
    """建表。供其它模块在 ATTACH 之前调用。"""
    con = _connect()
    con.close()
    return True


def day_key(now=None):
    return datetime.datetime.fromtimestamp(int(now or time.time()), TZ).date().isoformat()


def school_shard(circle):
    return int(hashlib.sha256(('school:' + str(circle)).encode()).hexdigest()[:8], 16) % SHARDS


def item_shard(digest):
    return int(hashlib.sha256(('item:' + str(digest)).encode()).hexdigest()[:8], 16) % SHARDS


def _norm(text):
    return re.sub(r'\W+', '', str(text or '')).lower()


def _grams(text, n=3):
    return {text[i:i + n] for i in range(max(0, len(text) - n + 1))}


def signature(text):
    return hashlib.sha256(_norm(text).encode()).hexdigest()


def similar(a, b):
    """两段正文是否达到「太像」的阈值。先用 3-gram 粗筛，再做逐字比对。"""
    a = _norm(a)
    b = _norm(b)
    if not a or not b:
        return False
    if a == b:
        return True
    if min(len(a), len(b)) < 12:
        return False
    ga, gb = _grams(a), _grams(b)
    if not ga or not gb:
        return False
    overlap = len(ga & gb) / max(1, len(ga | gb))
    if overlap < 0.45:
        return False
    return difflib.SequenceMatcher(None, a, b).ratio() >= TEXT_LIMIT


def others_used(digests, circle, now=None, window=WINDOW):
    """返回 {digest: 最近使用时间}，只算 window 内别校发过的。"""
    now = int(now or time.time())
    out = {}
    digests = [str(d) for d in digests if d]
    if not digests:
        return out
    con = _connect()
    try:
        marks = ','.join('?' * len(digests))
        rows = con.execute(
            'SELECT digest,MAX(at) FROM usage WHERE digest IN (%s) AND circle<>? AND at>=? GROUP BY digest' % marks,
            tuple(digests) + (str(circle), now - window))
        for d, at in rows:
            out[str(d)] = int(at)
    finally:
        con.close()
    return out


def unavailable(digests, circle, now=None, allow_history=False, history_only=False):
    """近 3 天别校发过的 + 今天已经被任何学校占住的素材。"""
    now = int(now or time.time())
    out = set()
    digests = [str(d) for d in digests if d]
    if not digests:
        return out
    con = _connect()
    try:
        marks = ','.join('?' * len(digests))
        if not allow_history:
            for d, in con.execute(
                    'SELECT DISTINCT digest FROM usage WHERE digest IN (%s) AND circle<>? AND at>=?' % marks,
                    tuple(digests) + (str(circle), now - WINDOW)):
                out.add(str(d))
        if history_only:return out
        claim_filter=" AND state!='published'" if allow_history else ''
        for d, in con.execute(
                ('SELECT DISTINCT digest FROM claims WHERE digest IN (%s) AND expires>=?'+claim_filter) % marks,
                tuple(digests) + (now,)):
            out.add(str(d))
    finally:
        con.close()
    return out


def claim_source(digest, circle, job, now=None, allow_history=False):
    """占住一条素材：当天只能有一所学校用；3 天内别校发过的不再给。

    返回 ok / taken / cooling / failopen。
    """
    digest = str(digest or '')
    if not digest:
        return 'ok'
    now = int(now or time.time())
    day = day_key(now)
    con = None
    try:
        con = _connect()
        con.execute('BEGIN IMMEDIATE')
        hit = con.execute('SELECT 1 FROM usage WHERE digest=? AND circle<>? AND at>=? LIMIT 1',
                          (digest, str(circle), now - WINDOW)).fetchone()
        if hit and not allow_history:
            con.execute('ROLLBACK')
            return 'cooling'
        # 占位不能按自然日失效：昨晚生成、今早才发的草稿，今天仍然只能这一所学校用。
        for _cday, cjob, ccircle in con.execute(
                'SELECT day,job,circle FROM claims WHERE digest=? AND expires>=? AND (?=0 OR state!=\'published\')',
                (digest, now, int(allow_history))).fetchall():
            if str(cjob) == str(job) and str(ccircle) == str(circle):
                continue
            con.execute('ROLLBACK')
            return 'taken'
        con.execute('INSERT INTO claims(day,digest,circle,job,at,expires,state) VALUES(?,?,?,?,?,?,?) '
                    'ON CONFLICT(day,digest) DO UPDATE SET circle=excluded.circle,job=excluded.job,'
                    'at=excluded.at,expires=excluded.expires,state=\'held\'',
                    (day, digest, str(circle), str(job), now, now + CLAIM_TTL, 'held'))
        con.execute('COMMIT')
        return 'ok'
    except Exception as error:
        try:
            if con is not None:
                con.execute('ROLLBACK')
        except Exception:
            pass
        _warn('素材占位', error)
        return 'failopen'
    finally:
        if con is not None:
            con.close()


def claim_text(text, circle, job, now=None, allow_history=False):
    """占住一段最终正文：当天跨校相似度 >=85% 的不允许再发。

    返回 ok / similar / failopen。同一 job 重试时允许更新自己的正文。
    """
    sample = str(text or '')[:4000]
    if not _norm(sample):
        return 'ok'
    now = int(now or time.time())
    day = day_key(now)
    sig = signature(sample)
    con = None
    try:
        con = _connect()
        con.execute('BEGIN IMMEDIATE')
        old = con.execute('SELECT sample FROM texts WHERE day=? AND job=?', (day, str(job))).fetchone()
        for other, raw, owner, state in con.execute(
                'SELECT job,sample,circle,state FROM texts WHERE day=? AND job<>? ORDER BY at DESC LIMIT 2500',
                (day, str(job))):
            if allow_history and state=='published' and owner!=str(circle) and _norm(sample)==_norm(raw):continue
            if similar(sample, raw):
                con.execute('ROLLBACK')
                return 'similar'
        if old:
            con.execute('UPDATE texts SET circle=?,sig=?,sample=?,at=?,state=\'held\' WHERE day=? AND job=?',
                        (str(circle), sig, sample, now, day, str(job)))
        else:
            con.execute('INSERT INTO texts(day,job,circle,sig,sample,at,state) VALUES(?,?,?,?,?,?,?)',
                        (day, str(job), str(circle), sig, sample, now, 'held'))
        con.execute('COMMIT')
        return 'ok'
    except Exception as error:
        try:
            if con is not None:
                con.execute('ROLLBACK')
        except Exception:
            pass
        _warn('正文占位', error)
        return 'failopen'
    finally:
        if con is not None:
            con.close()


def release(job):
    """草稿作废：把它占的素材和正文都退掉，别校可以接着用。"""
    if not job:
        return True
    con = None
    try:
        con = _connect()
        con.execute('BEGIN IMMEDIATE')
        con.execute('DELETE FROM claims WHERE job=?', (str(job),))
        con.execute('DELETE FROM texts WHERE job=?', (str(job),))
        con.execute('COMMIT')
        return True
    except Exception as error:
        try:
            if con is not None:
                con.execute('ROLLBACK')
        except Exception:
            pass
        _warn('释放占位', error)
        return False
    finally:
        if con is not None:
            con.close()


def record(digest, circle, now=None):
    """旧接口：只记发布成功。新代码用 mark_published。"""
    digest = str(digest or '')
    if not digest:
        return False
    now = int(now or time.time())
    try:
        con = _connect()
        try:
            con.execute('INSERT INTO usage(digest,circle,at) VALUES(?,?,?)',
                        (digest, str(circle), now))
        finally:
            con.close()
        return True
    except Exception as error:
        _warn('记录使用', error)
        return False


def mark_published(digest, circle, job, now=None, text=''):
    """发布成功：落 3 天 usage，并把草稿占位标成已发布。"""
    now = int(now or time.time())
    day = day_key(now)
    digest = str(digest or '')
    con = None
    try:
        con = _connect()
        con.execute('BEGIN IMMEDIATE')
        if digest:
            con.execute('INSERT INTO usage(digest,circle,at) VALUES(?,?,?)', (digest, str(circle), now))
            con.execute('UPDATE claims SET state=\'published\',expires=? WHERE day=? AND digest=? AND job=?',
                        (now + CLAIM_TTL, day, digest, str(job)))
        if _norm(text):
            sig = signature(text)
            sample = str(text)[:4000]
            con.execute('INSERT INTO texts(day,job,circle,sig,sample,at,state) VALUES(?,?,?,?,?,?,?) '
                        'ON CONFLICT(day,job) DO UPDATE SET circle=excluded.circle,sig=excluded.sig,'
                        'sample=excluded.sample,at=excluded.at,state=\'published\'',
                        (day, str(job), str(circle), sig, sample, now, 'published'))
        con.execute('COMMIT')
        return True
    except Exception as error:
        try:
            if con is not None:
                con.execute('ROLLBACK')
        except Exception:
            pass
        _warn('记录发布', error)
        return False
    finally:
        if con is not None:
            con.close()


def cleanup(now=None, days=3):
    """清掉过期的占位和旧正文样本。usage 留给 3 天窗口自己判断，不删。"""
    now = int(now or time.time())
    old = day_key(now - max(1, int(days)) * 86400)
    con = None
    try:
        con = _connect()
        con.execute('BEGIN IMMEDIATE')
        con.execute('DELETE FROM claims WHERE expires<? OR day<?', (now, old))
        con.execute('DELETE FROM texts WHERE day<?', (old,))
        con.execute('COMMIT')
        return True
    except Exception as error:
        try:
            if con is not None:
                con.execute('ROLLBACK')
        except Exception:
            pass
        _warn('清理占位', error)
        return False
    finally:
        if con is not None:
            con.close()


def pick(pool, circle, now=None, limit=LIMIT):
    """只留新鲜候选：别校 3 天内发过的、今天已被占住的都不要。

    候选不够就少给，不再把「别校刚发过的」排到队尾兜底。
    """
    pool = [p for p in pool if p.get('digest')]
    if not pool:
        return pool
    now = int(now or time.time())
    try:
        blocked = unavailable([p['digest'] for p in pool], circle, now)
    except Exception as error:
        _warn('筛选候选', error)
        blocked = set()
    fresh = [p for p in pool if str(p['digest']) not in blocked]
    mine = school_shard(circle)

    def order(items):
        own = [p for p in items if item_shard(p['digest']) == mine]
        rest = [p for p in items if item_shard(p['digest']) != mine]
        random.shuffle(own)
        random.shuffle(rest)
        return own + rest

    return order(fresh)[:limit]


def stats():
    con = _connect()
    try:
        n = con.execute('SELECT COUNT(*) FROM usage').fetchone()[0]
        schools = con.execute('SELECT COUNT(DISTINCT circle) FROM usage').fetchone()[0]
        held = con.execute('SELECT COUNT(*) FROM claims WHERE expires>=?', (int(time.time()),)).fetchone()[0]
        texts = con.execute('SELECT COUNT(*) FROM texts WHERE day=?', (day_key(),)).fetchone()[0]
        return {'records': n, 'schools': schools, 'claims': held, 'texts_today': texts}
    finally:
        con.close()
