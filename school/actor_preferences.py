"""Circle-local filler identity preferences and conservative text matching."""

import hashlib
import re
import persona_consistency as consistency


def schema(con):
    con.execute('CREATE TABLE IF NOT EXISTS actor_genders(circle TEXT,identity TEXT,gender TEXT,PRIMARY KEY(circle,identity))')
    con.execute('CREATE TABLE IF NOT EXISTS normal_comment_mutes(circle TEXT,identity TEXT,PRIMARY KEY(circle,identity))')
    con.execute('CREATE TABLE IF NOT EXISTS long_term_personas(circle TEXT,identity TEXT,PRIMARY KEY(circle,identity))')


def genders(con, circle, identities):
    schema(con)
    ids = set(map(str, identities))
    values = {uid: gender for uid, gender in con.execute(
        'SELECT identity,gender FROM actor_genders WHERE circle=?', (circle,)) if uid in ids}
    missing = sorted(ids-values.keys(), key=lambda uid: hashlib.sha256(f'{circle}:{uid}'.encode()).digest())
    counts = {gender: list(values.values()).count(gender) for gender in ('男','女')}
    for uid in missing:
        gender = min(counts, key=counts.get)
        con.execute('INSERT OR IGNORE INTO actor_genders VALUES (?,?,?)', (circle,uid,gender))
        values[uid] = con.execute('SELECT gender FROM actor_genders WHERE circle=? AND identity=?',(circle,uid)).fetchone()[0]
        counts[values[uid]] += 1
    return values


def compatible(text, gender):
    stated = consistency.explicit_gender(text)
    if not stated:
        return True
    return gender in (None, '') or {'male': '男', 'female': '女'}.get(stated) == gender


def comment_mutes(con, circle):
    schema(con)
    return {uid for uid, in con.execute('SELECT identity FROM normal_comment_mutes WHERE circle=?',(circle,))}


def long_term(con, circle):
    schema(con)
    return {uid for uid, in con.execute('SELECT identity FROM long_term_personas WHERE circle=?',(circle,))}


def set_long_term(con, circle, uid, on):
    schema(con)
    if on:
        con.execute('INSERT OR IGNORE INTO long_term_personas VALUES (?,?)',(circle,uid))
    else:
        con.execute('DELETE FROM long_term_personas WHERE circle=? AND identity=?',(circle,uid))


def set_comment_mute(con, circle, uid, on):
    schema(con)
    if on:
        con.execute('INSERT OR IGNORE INTO normal_comment_mutes VALUES (?,?)',(circle,uid))
    else:
        con.execute('DELETE FROM normal_comment_mutes WHERE circle=? AND identity=?',(circle,uid))


def require_fixed_publisher(con,circle,admin,actor,kind='normal'):
    """指派发帖的账号校验。

    2026-11-29 圈主明确：不再要求「长期人设」，任何账号都能被指派，包括管理员账号。
    以前只允许管理员或勾了长期人设的号，导致圈主在自动发帖里点「立即发送」被拦。
    现在只校验必须选了一个账号，不再限制是哪个账号。
    """
    actor=str(actor or '')
    if not actor:raise ValueError('请选择发帖账号')
    return actor

import json
import time

# ── 同账号人设周期内状态互斥（防穿帮）──────────────────────────────────
STATE_MUTEX_GROUPS = {
    'relationship': ('single', 'dating', 'engaged_married', 'breakup'),
    'grade': ('freshman', 'graduating'),
}

STATE_LABELS = {
    'single': '单身/求脱单类',
    'dating': '恋爱中类',
    'engaged_married': '订婚/结婚类',
    'breakup': '失恋/分手类',
    'freshman': '大一/新生类',
    'graduating': '大四/毕业求职类',
    'student': '在校生类',
    'working': '已工作类',
    'graduated': '已毕业类',
}

# 共用的语义过滤：假设、小说、转述、否定和第三人称都不算本人事实。
NARRATIVE = re.compile(
    r'如果|假如|比如|举例|小说|剧里|引用|转述|听说|上一届|当年|以前|曾经|当时|那年|小时候|高中时|明年|下学期|'
    r'替朋友|帮朋友|舍友说|同学说|学弟说|学妹说|我朋友|我室友|我舍友|'
    r'女生宿舍.{0,6}还是.{0,6}男生宿舍|男生宿舍.{0,6}还是.{0,6}女生宿舍'
)
QUERY = re.compile(r'请问.{0,8}(?:男生宿舍|女生宿舍)|(?:男生宿舍|女生宿舍)(?:在哪|在哪里|怎么走|能进|能不能进|可以进)')
NEGATED_STATE = re.compile(
    r'(?:没有|没|并没有|从未|未曾|不曾|不是|并非|不算|谈不上|还没|尚未|不想|不打算|不准备|不会|拒绝)'
    r'[^。！？!?；;\n]{0,10}'
    r'(?:分手|失恋|离婚|订婚|结婚|领证|备婚|单身|脱单|恋爱)'
)
THIRD_PERSON_STATE = re.compile(
    r'(?:^|[，,。！？!?；;、\s])'
    r'(?:他|她|他们|她们|朋友|同学|舍友|室友|闺蜜|兄弟|别人|人家|有人)'
    r'(?!\s*(?:和我|跟我|与我|同我))'
    r'[^。！？!?；;\n]{0,10}'
    r'(?:分手|失恋|离婚|订婚|结婚|领证|备婚|单身|脱单|恋爱)'
)
_SEMANTIC_SPLIT = re.compile(r'[。！？!?；;，,\n]+')


def semantic_lines(text):
    """按标点切句，跳过假设/转述/小说/否定/第三人称句子。"""
    for line in _SEMANTIC_SPLIT.split(str(text or '')):
        line = line.strip()
        if not line:
            continue
        if (NARRATIVE.search(line) or QUERY.search(line)
                or NEGATED_STATE.search(line) or THIRD_PERSON_STATE.search(line)):
            continue
        yield line


_STATE_PATTERNS = {
    'breakup': re.compile(
        r'失恋|分手|刚分|前任|前男友|前女友|放不下(?:他|她|前任)|被甩了|提分手'
    ),
    'engaged_married': re.compile(
        r'准备订婚|要订婚|订婚|备婚|领证|结婚|未婚夫|未婚妻|婚礼筹备'
    ),
    'single': re.compile(
        r'连个?暧昧对象都没有|没(?:有)?暧昧对象|想谈恋爱|想谈个恋爱|想谈一个.{0,16}(?:男朋友|女朋友|对象)|找(?:个|一个)?.{0,12}(?:男朋友|女朋友|对象)|求脱单|想脱单|母单|母胎单身|单身(?:狗|多年|求|想找|一人|一个人)?'
    ),
    'dating': re.compile(
        r'恋爱中|正在恋爱|哄对象|(?:我|和|跟)(?:的)?(?:男朋友|女朋友|对象|npy)|恋爱日常|在一起.{0,6}(?:周年|纪念日|几个月|一年)|纪念日.{0,8}(?:男朋友|女朋友|对象|礼物)'
    ),
    'freshman': re.compile(
        r'大一|刚入学|新生报到|大一新生|军训'
    ),
    'graduating': re.compile(
        r'大四|毕业论文|毕设|毕业答辩|快毕业|秋招|春招|找实习|实习转正|考研二战|二战考研|二战'
    ),
}

DEFAULT_CYCLE_DAYS = 7


def extract_state_tags(text):
    """Return deterministic state tags, including relationship/stage/grade."""
    return set(consistency.analyze(text).get('tags') or [])


def state_conflict(existing_tags, candidate_tags):
    return consistency.state_conflict(existing_tags, candidate_tags)


def _latest_table_time(con, table, actor, circle, actor_col, time_col,
                       condition='', required=()):
    try:
        cols = {r[1] for r in con.execute(f"PRAGMA table_info({table})").fetchall()}
        if not {actor_col, time_col, *required} <= cols:
            return 0
        where = f' AND ({condition})' if condition else ''
        row = con.execute(
            f"SELECT MAX({time_col}) FROM {table} WHERE circle=? AND {actor_col}=?{where}",
            (circle, actor)
        ).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def actor_cycle_since(con, circle, actor, now=None):
    return consistency.cycle_since(con, circle, actor, now=now)


def actor_used_states(con, circle, actor, now=None, exclude_job=''):
    return set(consistency.cycle_tags(con, circle, actor, now=now, exclude_job=exclude_job))


def check_state_conflict(con, circle, actor, text, kind='normal', now=None, exclude_job=''):
    """Shared ordinary-post gate; anonymous posts deliberately bypass it."""
    decision = consistency.check(con, circle, actor, text, kind=kind, now=now, exclude_job=exclude_job)
    return None if decision.get('allow') else decision.get('reason')
