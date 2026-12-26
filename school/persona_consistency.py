"""Deterministic persona/content consistency for ordinary Huyou posts.

The module is deliberately local and model-free.  It separates:
  * who is speaking (self / third party / quote / hypothetical / negation),
  * present self facts (gender, grade, stage, relationship),
  * long first-person experiences that need human review,
  * the current persona cycle and already queued ordinary posts.

Anonymous posts never enter this module's state.  They keep their existing
quota and actor-decoupling behaviour.
"""
import hashlib
import json
import re
import sqlite3
import time
from functools import lru_cache
from zoneinfo import ZoneInfo

FIELDS = ('grade', 'gender', 'relationship', 'stage', 'time_state')
STAGE_VALUES = ('student', 'working', 'graduated')
RELATIONSHIP_VALUES = ('single', 'dating', 'engaged_married', 'breakup')
TZ = ZoneInfo('Asia/Shanghai')
DEFAULT_CYCLE_DAYS = 7

LABELS = {
    'single': '单身/求脱单',
    'dating': '恋爱中',
    'engaged_married': '订婚/已婚',
    'breakup': '失恋/分手',
    'student': '在校生',
    'working': '已工作',
    'graduated': '已毕业',
}

# A sentence is only considered for a self-fact when it is not one of these.
_SELF = re.compile(r'(?:我|本人|自己)')
_THIRD = re.compile(
    r'(?:^|[，,。！？!?；;\s])'
    r'(?:我(?:的)?(?:室友|舍友|朋友|同学|闺蜜|兄弟|同事|男友|女友|对象|前任|前男友|前女友)|'
    r'男朋友|女朋友|男友|女友|对象|前任|前男友|前女友|'
    r'他|她|他们|她们|朋友|同学|室友|舍友|闺蜜|兄弟|别人|人家|有人)'
)
_QUOTE = re.compile(
    r'(?:他说|她说|听说|转述|引用|网上说|有人说|朋友说|同学说|舍友说|室友说|'
    r'投稿|代发|帮(?:朋友|同学|室友|闺蜜|兄弟)|替(?:朋友|同学|室友)|'
    r'朋友的事|同学的事|墙墙)'
)
_HYPOTHETICAL = re.compile(
    r'(?:如果|假如|假设|要是|万一|比如|举例|做梦|幻想|小说|电视剧|剧里|游戏里|段子|网图|漫画)'
)
_QUESTION = re.compile(r'(?:[？?]|(?:吗|呢|难道|是不是|会不会|该不该|要不要)$)')
_NEGATED = re.compile(
    r'(?:没有|没|并没有|从未|未曾|不曾|不是|并非|不算|谈不上|还没|尚未|不想|不打算|不准备|不会|拒绝)'
    r'[^。！？!?；;\n]{0,12}'
    r'(?:分手|失恋|离婚|订婚|结婚|领证|备婚|单身|脱单|恋爱|对象|男朋友|女朋友|男友|女友)'
)
_PAST = re.compile(r'(?:以前|之前|当时|那年|高中|初中|小时候|去年|上学期|曾经|那会儿|后来|过去|那时|从前)')
_PRESENT = re.compile(r'(?:现在|目前|如今|这学期|最近|今年|现阶段|当下|正在|刚)')
_BARE_SELF = re.compile(
    r'^(?:离开|和|跟|谈|找|分|失恋|单身|想找|想谈|求|有|没有|住|读|上|毕业|工作|上班|买|送|下单)'
)

_GRADE = re.compile(r'(?:我|本人)?(?:现在|目前|今年|已经|才|正在)?(?:是|读|在)?(?:大[一二三四]|研究生)')
_GENDER_MALE = re.compile(r'(?:我|本人)(?:是|身为)(?:个|一个)?(?:男生|男孩子|男的|男大)')
_GENDER_FEMALE = re.compile(r'(?:我|本人)(?:是|身为)(?:个|一个)?(?:女生|女孩子|女的|女大)')
_SPECIAL_GENDER = re.compile(r'^(?:我(?:住在|住|在)?)?(?:女生宿舍|女寝)$')
_SPECIAL_GENDER_MALE = re.compile(r'^(?:我(?:住在|住|在)?)?(?:男生宿舍|男寝)$')

_CURRENT_PARTNER = re.compile(
    r'(?:我(?:的)?(?:男朋友|女朋友|男友|女友|对象|npy)|'
    r'我(?:已经|现在|目前)?有(?:个|一个)?(?:男朋友|女朋友|男友|女友|对象)|'
    r'(?:和|跟)(?:我(?:的)?)?(?:男朋友|女朋友|男友|女友|对象)(?:在一起|谈|处|恋爱)|'
    r'恋爱中|正在恋爱|谈了一年多|恋爱日常)'
)
_BREAKUP = re.compile(r'(?:分手|失恋|被甩|提分手|离开了?前任|离开前任|和前任分开|断了联系)')
_ENGAGED = re.compile(r'(?:准备订婚|要订婚|订婚|备婚|领证|结婚|未婚夫|未婚妻|婚礼)')
_SINGLE = re.compile(
    r'(?:单身|没对象|没有对象|想找对象|想谈恋爱|想谈个恋爱|想谈一个.{0,16}(?:男朋友|女朋友|对象)|'
    r'找(?:个|一个)?.{0,12}(?:男朋友|女朋友|对象)|求脱单|想脱单|母单|母胎单身|找不到对象|连个?暧昧对象都没有|'
    r'没(?:有)?暧昧对象)'
)

_STUDENT = re.compile(r'(?:大学生|在校生|没课|上课|寝室|宿舍|食堂|选修|考试|实验课|大[一二三四]|研究生)')
_WORKING = re.compile(r'(?:上班|工作|公司|同事|工位|下班|打工人|社畜)')
_GRADUATED = re.compile(r'(?:毕业了|已经毕业|应届生)')

_ROMANTIC_GIFT = re.compile(
    r'(?:(?:买|送|下单|准备).{0,30}(?:女同学|男同学|女生|男生|对象|男朋友|女朋友|朋友|同学).{0,30}'
    r'(?:礼物|大疆|相机|手机|包|花|项链|口红|鞋|衣服))|'
    r'(?:(?:大疆|相机|手机|包|花|项链|口红|鞋|衣服).{0,30}(?:买|送|下单))'
)
_PARTNER_FINANCE = re.compile(
    r'(?:(?:对象|男朋友|女朋友|男友|女友|前任).{0,120}(?:报销|转账|花钱|工资|买单|经济|AA|彩礼))|'
    r'(?:(?:报销|转账|花钱|买单|经济|AA|彩礼).{0,120}(?:对象|男朋友|女朋友|男友|女友|前任))'
)
_FAMILY_CONFLICT = re.compile(
    r'(?:(?:家长|父母|家里|爸妈).{0,30}(?:吵架|反对|不同意|骂|逼|闹))|'
    r'(?:(?:吵架|反对|不同意|骂|逼|闹).{0,30}(?:家长|父母|家里|爸妈))'
)
_HIGH_VALUE = re.compile(
    r'(?:(?:大疆|相机|电脑|手机|几千|上万|200多块|几百块|块钱).{0,20}(?:买|送|下单))|'
    r'(?:(?:买|送|下单).{0,20}(?:大疆|相机|电脑|手机|几千|上万|200多块|几百块|块钱))'
)
_COHABIT = re.compile(r'(?:同居|一起住|合租|租房)')
_STRONG_REVIEW_LEN = 80

# Tokens keep the old state-group API used by callers/tests.
TAG_GROUPS = {
    'relationship': RELATIONSHIP_VALUES,
    'stage': ('student', 'working', 'graduated'),
    'grade': ('freshman', 'graduating'),
}


def _clean(value):
    return str(value or '').replace('\u00a0', ' ').strip()


def _sentences(text):
    return [x.strip() for x in re.split(r'[。！？!?；;\n]+', _clean(text)) if x.strip()]


def _clauses(sentence):
    return [x.strip() for x in re.split(r'[，,、]+', sentence) if x.strip()]


def _past(sentence):
    return bool(_PAST.search(sentence)) and not bool(_PRESENT.search(sentence))


def _add_fact(facts, key, value):
    if value:
        facts.setdefault(key, value)


def _grade_tag(grade):
    if grade == '大一':
        return 'freshman'
    if grade == '大四':
        return 'graduating'
    return ''


def _analyze_cached(text):
    raw = _clean(text)
    facts = {}
    tags = set()
    experience = set()
    review_reasons = []
    sourced = bool(_QUOTE.search(raw) and re.search(r'(?:投稿|代发|帮(?:朋友|同学|室友)|替(?:朋友|同学|室友)|朋友的事|同学的事|墙墙)', raw))
    if not raw:
        return {'facts': {}, 'tags': [], 'experience': [], 'subject': 'none',
                'sourced': False, 'review': False, 'review_reasons': [], 'length': 0}
    if sourced:
        return {'facts': {}, 'tags': [], 'experience': [], 'subject': 'sourced',
                'sourced': True, 'review': False, 'review_reasons': [], 'length': len(raw)}

    self_seen = False
    for sentence in _sentences(raw):
        sentence_past = _past(sentence)
        prev_self = False
        prev_third = False
        for clause in _clauses(sentence):
            third = bool(_THIRD.search(clause)) or (prev_third and not _SELF.search(clause))
            quote = bool(_QUOTE.search(clause))
            hypothetical = bool(_HYPOTHETICAL.search(clause))
            negated = bool(_NEGATED.search(clause))
            question = bool(_QUESTION.search(clause))
            has_self = bool(_SELF.search(clause))
            bare_self = bool(_BARE_SELF.match(clause)) and not third
            self_here = has_self or (prev_self and not third) or (bare_self and not third)

            # A third-party clause owns its nouns; it must not become the
            # account's own state merely because it also contains "我".
            if third:
                prev_third = True
                prev_self = False
                continue
            prev_third = False
            if quote or hypothetical or negated or question:
                continue
            if not self_here:
                continue
            prev_self = True
            self_seen = True

            # Identity and stage are current self statements.  Do not infer
            # gender from a partner noun or from a purchase.
            if not sentence_past:
                g = _GENDER_MALE.search(clause)
                if g:
                    _add_fact(facts, 'gender', 'male')
                g = _GENDER_FEMALE.search(clause)
                if g:
                    _add_fact(facts, 'gender', 'female')
                g = _GRADE.search(clause)
                if g:
                    grade = g.group(0)
                    for v in ('大一', '大二', '大三', '大四', '研究生'):
                        if v in grade:
                            _add_fact(facts, 'grade', v)
                            _add_fact(facts, 'stage', 'student')
                            tg = _grade_tag(v)
                            if tg:
                                tags.add(tg)
                            break
                if '毕业了' in clause or '已经毕业' in clause:
                    _add_fact(facts, 'stage', 'graduated')
                elif _WORKING.search(clause) and not _STUDENT.search(clause):
                    _add_fact(facts, 'stage', 'working')
                elif _STUDENT.search(clause):
                    _add_fact(facts, 'stage', 'student')

                # Relationship is evaluated in this self clause.  "前女友"
                # alone is not a breakup; current partner + ex must stay dating.
                if _ENGAGED.search(clause):
                    _add_fact(facts, 'relationship', 'engaged_married')
                elif _BREAKUP.search(clause) and (not _CURRENT_PARTNER.search(clause) or re.search(r'(?:昨天|刚刚|刚|已经|了)', clause)):
                    _add_fact(facts, 'relationship', 'breakup')
                elif _CURRENT_PARTNER.search(clause):
                    _add_fact(facts, 'relationship', 'dating')
                elif _SINGLE.search(clause):
                    _add_fact(facts, 'relationship', 'single')

    # Standalone dorm text is the legacy, explicitly allowed gender cue.
    if _SPECIAL_GENDER.match(raw):
        _add_fact(facts, 'gender', 'female')
    elif _SPECIAL_GENDER_MALE.match(raw):
        _add_fact(facts, 'gender', 'male')

    # Strong first-person experiences are reviewed even when no anchor is
    # safely extractable.  The check is intentionally document-level and
    # only applies when a self clause was actually found.
    if self_seen:
        for tag, pat in (('romantic_gift', _ROMANTIC_GIFT), ('partner_finance', _PARTNER_FINANCE),
                         ('family_conflict', _FAMILY_CONFLICT), ('high_value', _HIGH_VALUE),
                         ('cohabitation', _COHABIT)):
            if pat.search(raw):
                experience.add(tag)
        relation = facts.get('relationship')
        if len(raw) >= _STRONG_REVIEW_LEN and (experience or relation in ('dating', 'breakup', 'engaged_married')):
            review_reasons.append('长篇第一人称恋爱/伴侣/消费/家庭经历需人工复审，或明确标注投稿/代发后再发布')
        if experience:
            tags.update(experience)

    if facts:
        facts['time_state'] = 'present'
    if _ENGAGED.search(raw) and 'relationship' not in facts and self_seen:
        _add_fact(facts, 'relationship', 'engaged_married')
    for tag in ('single', 'dating', 'engaged_married', 'breakup'):
        if facts.get('relationship') == tag:
            tags.add(tag)
    for tag in ('student', 'working', 'graduated'):
        if facts.get('stage') == tag:
            tags.add(tag)
    return {
        'facts': facts,
        'tags': sorted(tags),
        'experience': sorted(experience),
        'subject': 'self' if self_seen else 'none',
        'sourced': sourced,
        'review': bool(review_reasons),
        'review_reasons': review_reasons,
        'length': len(raw),
    }


def analyze(text):
    """Return a JSON-safe analysis; cached, deterministic and model-free."""
    return json.loads(json.dumps(_analyze_cached(_clean(text)), ensure_ascii=False))


def extract_anchors(text):
    """Return only present self facts suitable for progressive_persona."""
    return dict(analyze(text).get('facts') or {})


def explicit_gender(text):
    """Return 'male'/'female' only for an explicit self statement."""
    return analyze(text).get('facts', {}).get('gender')


def _connect_ro(path):
    return sqlite3.connect('file:%s?mode=ro' % path, uri=True, timeout=3)


def schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS progressive_persona(
      circle TEXT NOT NULL, actor TEXT NOT NULL, grade TEXT, gender TEXT, relationship TEXT,
      cycle_reset_at INTEGER, PRIMARY KEY(circle,actor))""")
    cols = {r[1] for r in con.execute('PRAGMA table_info(progressive_persona)')}
    for name, decl in (('stage', 'TEXT'), ('time_state', 'TEXT'), ('experience', 'TEXT')):
        if name not in cols:
            con.execute('ALTER TABLE progressive_persona ADD COLUMN %s %s' % (name, decl))


def _has_table(con, name):
    return bool(con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def load_anchors(con, circle, actor):
    if not _has_table(con, 'progressive_persona'):
        return {}, 0
    cols = {r[1] for r in con.execute('PRAGMA table_info(progressive_persona)')}
    wanted = [c for c in ('grade', 'gender', 'relationship', 'stage', 'time_state', 'experience') if c in cols]
    row = con.execute('SELECT %s FROM progressive_persona WHERE circle=? AND actor=?' %
                      (','.join(wanted) if wanted else 'cycle_reset_at'), (circle, str(actor))).fetchone()
    if not row:
        return {}, 0
    data = dict(zip(wanted, row))
    cycle = 0
    try:
        cycle = int(con.execute('SELECT cycle_reset_at FROM progressive_persona WHERE circle=? AND actor=?',
                                (circle, str(actor))).fetchone()[0] or 0)
    except Exception:
        pass
    exp = data.get('experience')
    if exp:
        try:
            data['experience'] = json.loads(exp)
        except (TypeError, ValueError):
            data['experience'] = []
    return {k: v for k, v in data.items() if v not in (None, '')}, cycle


def save_anchors(con, circle, actor, facts, at):
    facts = facts or {}
    if not facts:
        return
    schema(con)
    exp = facts.get('experience')
    if isinstance(exp, (list, tuple, set)):
        exp = json.dumps(sorted(str(x) for x in exp), ensure_ascii=False)
    con.execute("""INSERT INTO progressive_persona
        (circle,actor,grade,gender,relationship,stage,time_state,experience,cycle_reset_at)
        VALUES(?,?,?,?,?,?,?,?,0)
        ON CONFLICT(circle,actor) DO UPDATE SET
          grade=COALESCE(progressive_persona.grade,excluded.grade),
          gender=COALESCE(progressive_persona.gender,excluded.gender),
          relationship=COALESCE(progressive_persona.relationship,excluded.relationship),
          stage=COALESCE(progressive_persona.stage,excluded.stage),
          time_state=COALESCE(progressive_persona.time_state,excluded.time_state),
          experience=COALESCE(progressive_persona.experience,excluded.experience)
        WHERE COALESCE(progressive_persona.cycle_reset_at,0)<=?""",
        (str(circle), str(actor), facts.get('grade'), facts.get('gender'),
         facts.get('relationship'), facts.get('stage'), facts.get('time_state'), exp, int(at)))


def reset_anchors(con, circle, actor, at):
    schema(con)
    con.execute("""INSERT INTO progressive_persona(circle,actor,cycle_reset_at)
        VALUES(?,?,?) ON CONFLICT(circle,actor) DO UPDATE SET
        grade=NULL,gender=NULL,relationship=NULL,stage=NULL,time_state=NULL,experience=NULL,
        cycle_reset_at=excluded.cycle_reset_at
        WHERE COALESCE(progressive_persona.cycle_reset_at,0)<excluded.cycle_reset_at""",
        (str(circle), str(actor), int(at)))


def _latest_table_time(con, table, circle, actor, actor_col, time_col, condition='', required=()):
    try:
        cols = {r[1] for r in con.execute('PRAGMA table_info(%s)' % table)}
        if not {actor_col, time_col, *required} <= cols:
            return 0
        where = ' AND (%s)' % condition if condition else ''
        row = con.execute('SELECT MAX(%s) FROM %s WHERE circle=? AND %s=?%s' %
                          (time_col, table, actor_col, where), (circle, str(actor))).fetchone()
        return int(row[0] or 0) if row else 0
    except Exception:
        return 0


def cycle_since(con, circle, actor, now=None):
    now = int(now or time.time())
    fallback = now - DEFAULT_CYCLE_DAYS * 86400
    latest = 0
    for table, actor_col, time_col, condition, required in (
        ('progressive_persona', 'actor', 'cycle_reset_at', '', ()),
        ('auto_identity_state', 'actor', 'last_switch', 'last_switch>0', ()),
        ('auto_identity_log', 'actor', 'at', "result='ok'", ('result',)),
        ('persona_origin', 'identity', 'updated', '', ()),
    ):
        latest = max(latest, _latest_table_time(con, table, circle, actor, actor_col, time_col, condition, required))
    try:
        if _has_table(con, 'events'):
            rows = con.execute("SELECT at,detail,category FROM events WHERE circle=? "
                               "AND category IN ('persona','profile','rotation','configuration') "
                               "ORDER BY at DESC LIMIT 500", (circle,)).fetchall()
            for at, detail, category in rows:
                try:
                    d = json.loads(detail or '{}')
                except Exception:
                    continue
                if not isinstance(d, dict):
                    continue
                if str(d.get('actor') or d.get('identity') or d.get('uid') or '') != str(actor):
                    continue
                if category == 'configuration':
                    action = str(d.get('action') or '')
                    if action not in ('自动切换人设', '批量更换昵称', '批量更换头像'):
                        continue
                    result = str(d.get('result') or '')
                    if result and action == '自动切换人设' and result not in ('ok', 'partial', 'verified'):
                        continue
                    if result and action != '自动切换人设' and result not in ('ok', 'verified'):
                        continue
                latest = max(latest, int(at or 0))
    except Exception:
        pass
    return latest if latest > 0 else fallback


def _row_time(data):
    return int(data.get('published_at') or data.get('submitted_at') or data.get('scheduled_at')
               or data.get('planned_slot') or data.get('created_at') or 0)


def scan_cycle(con, circle, actor, now=None, exclude_job=''):
    """Return facts and tags from verified/submitted/scheduled ordinary posts."""
    if not _has_table(con, 'posting_queue'):
        return [], set()
    since = cycle_since(con, circle, actor, now=now)
    facts_rows = []
    tags = set()
    states = ('scheduled', 'verified', 'submitted', 'submitting', 'unknown', 'published', 'sent')
    try:
        rows = con.execute("SELECT id,state,value FROM posting_queue WHERE circle=? AND actor=? "
                           "AND COALESCE(kind,'normal')!='anonymous' AND state IN (%s)" %
                           ','.join('?' * len(states)),
                           (circle, str(actor), *states)).fetchall()
    except Exception:
        return [], set()
    for jid, state, raw in rows:
        if exclude_job and str(jid) == str(exclude_job):
            continue
        try:
            data = json.loads(raw or '{}')
        except Exception:
            continue
        ts = _row_time(data)
        if ts and ts < since:
            continue
        analysis = analyze(data.get('content') or '')
        if analysis.get('sourced'):
            continue
        if analysis.get('facts'):
            facts_rows.append(analysis['facts'])
            tags.update(analysis.get('tags') or [])
    # Current anchors are also part of the cycle.
    anchors, _ = load_anchors(con, circle, actor)
    if anchors:
        clean = {k: v for k, v in anchors.items() if k in FIELDS and v}
        if clean:
            facts_rows.append(clean)
            tags.update(_tags_from_facts(clean))
    return facts_rows, tags


def _tags_from_facts(facts):
    tags = set()
    rel = facts.get('relationship')
    stage = facts.get('stage')
    if rel:
        tags.add(rel)
    if stage:
        tags.add(stage)
    grade = facts.get('grade')
    if grade == '大一':
        tags.add('freshman')
    elif grade == '大四':
        tags.add('graduating')
    return tags


def cycle_tags(con, circle, actor, now=None, exclude_job=''):
    return sorted(scan_cycle(con, circle, actor, now=now, exclude_job=exclude_job)[1])


def field_conflict(facts, known):
    """Return (field, old, new) for mutually exclusive present facts."""
    if not facts or not known:
        return None
    for field in ('relationship', 'gender', 'grade'):
        a, b = facts.get(field), known.get(field)
        if a and b and str(a) != str(b):
            return (field, b, a)
    a, b = facts.get('stage'), known.get('stage')
    if a and b and a != b and {a, b} <= {'student', 'working'}:
        return ('stage', b, a)
    return None


def _reason(conflict):
    field, old, new = conflict
    return ('该账号本周期已有%s设定，与当前内容的%s设定冲突，请更换账号或素材'
            % (LABELS.get(old, old), LABELS.get(new, new)))


def check(con, circle, actor, text, kind='normal', now=None, exclude_job=''):
    """Shared decision for auto selection, manual scheduling and dispatch."""
    if str(kind or 'normal') == 'anonymous':
        return {'allow': True, 'review': False, 'reason': '', 'facts': {}, 'tags': [],
                'conflict': None}
    analysis = analyze(text)
    if analysis.get('sourced'):
        return {'allow': True, 'review': False, 'reason': '', 'facts': {}, 'tags': [],
                'conflict': None, 'sourced': True}
    facts = analysis.get('facts') or {}
    rows, tags = scan_cycle(con, circle, actor, now=now, exclude_job=exclude_job)
    for known in rows:
        hit = field_conflict(facts, known)
        if hit:
            return {'allow': False, 'review': False, 'reason': _reason(hit),
                    'facts': facts, 'tags': analysis.get('tags') or [], 'conflict': hit}
    if analysis.get('review'):
        return {'allow': False, 'review': True,
                'reason': (analysis.get('review_reasons') or ['需人工复审'])[0],
                'facts': facts, 'tags': analysis.get('tags') or [], 'conflict': None}
    return {'allow': True, 'review': False, 'reason': '', 'facts': facts,
            'tags': analysis.get('tags') or [], 'conflict': None}


def state_conflict(existing_tags, candidate_tags):
    if not existing_tags or not candidate_tags:
        return None
    for group, members in TAG_GROUPS.items():
        mset = set(members)
        for e in sorted(set(existing_tags) & mset):
            for c in sorted(set(candidate_tags) & mset):
                if e != c:
                    return (e, c)
    return None