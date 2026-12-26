"""人物设定库：圈主自建 + AI 生成。

边界（重要）：
- 只读写本地 SQLite 的 persona_library 表和 personas 表；
- 不调用任何狐友接口，不改昵称/头像，不发布、不评论、不移帖；
- AI 生成只产出"一段人设文字"，不生成帖子，不写 hot_drafts/posting_queue。

表结构（首次调用自动建）：
  persona_library(id, circle, title, body, tags, source, created, updated)
  source：manual 手写 / ai 生成。库初始为空，不预置任何条目。
"""
import re
import secrets
import threading
import time

import model_client

MAX_BODY = 1200
MAX_TITLE = 40
BULK_DEFAULT = 30
BULK_BATCH = 5
BULK_MAX = 60

# 学校名 → 校区规则。没登记的学校只写学校名，不替它编校区。
SCHOOL_RULES = {}

_JOBS = {}
_JOB_LOCK = threading.Lock()


FIXED_MAJORS = ('汉语言', '英语', '日语', '法学', '翻译', '新闻', '视觉传达', '环境设计',
                '产品设计', '动画', '绘画', '摄影', '数媒', '数字媒体', '会计', '工商管理',
                '市场营销', '经济学', '金融', '管理科学', '人力资源', '数学', '物理', '化学',
                '统计', '印刷', '包装', '食品', '电气', '微电子', '印包')
# 这几个专业大一大二在曲江、大三大四在金花。
SPLIT_MAJORS = ('土木', '建筑', '工程管理', '给排水', '材料', '焊接', '水利', '水电', '水文',
                '能源与动力', '能动', '计算机', '软件', '网络工程', '物联网', '人工智能',
                '机械', '车辆', '测控', '自动化')


def school_name(raw):
    """registry 里存的是「XX大学校园圈子」，这里取回学校本名。"""
    text = str(raw or '').strip()
    for suffix in ('校园圈子', '校园圈', '圈子'):
        if text.endswith(suffix) and len(text) > len(suffix):
            return text[:-len(suffix)].strip()
    return text


def grades(school):
    """年级范围按学校层次走；人设正文里不写学历字样，只写年级。"""
    text = str(school or '')
    if any(k in text for k in ('职业', '高职', '专科', '技师', '中专', '卫生学校')):
        return ('大一', '大二', '大三')
    return ('大一', '大二', '大三', '大四')


def _common(school):
    name = school_name(school)
    parts = [
        '你为「狐友圈子」里的一个填充身份写一段人物设定。学校是%s。' % (name or '一所大学'),
        '正文不少于140个汉字、不超过210个汉字，一段话写完，不分点、不列表、不加小标题、不用引号包裹。',
        '正文开头先写「男生」或「女生」，接着写年级加专业加住宿（哪个校区、几人间、上床下桌还是上下铺、几点熄灯），专业写简称，'
        '比如「大二计算机」「大三水利水电」，不要把学院全称当专业写；'
        '最近在忙什么（考研、考公、秋招、赶毕设、打游戏、社团招新之类，挑一到两样说具体）；'
        '性格怎么样；说话长短和标点习惯（爱不爱用感叹号、句尾打不打标点、爱不爱用省略号）；'
        '一到两个口头禅，用「」包起来；平时在意什么、爱聊什么；明确不聊什么、不会做什么。',
        '年级只能从这几个里挑：%s。' % '、'.join(grades(name)),
        '不要出现学历层次的字样（本科、专科、硕士、研究生、博士、专升本），只写年级和专业。',
        '写成对一个真实学生的侧写，语气平实，不要简历腔；'
        '不要出现「该用户」「人设」「角色」「AI」这些词，也不要写「他是一个……的人」这种总结句。',
        '最后一句要写完整，用句号或问号收尾，不要写到一半停住。',
    ]
    rule = SCHOOL_RULES.get(name)
    if rule:
        parts.append('校区规则：' + rule)
    return ''.join(parts)


def _system_one(school):
    return _common(school) + ('只输出 JSON，格式：'
                              '{"title":"不超过14字的短标题","body":"人物设定正文","tags":"2到4个短标签，用逗号分隔"}。')


def _system_bulk(school, count):
    return _common(school) + (
        '这次一次写 %d 条互不相同的人设，年级、学院、性格、作息、说话方式都要拉开距离，不要一个模子；'
        '这一批里不许有两条的年级加专业是一样的，每条正文都不许少于140个汉字。' % count
    ) + ('只输出 JSON，格式：'
         '{"items":[{"title":"不超过14字的短标题","body":"人物设定正文","tags":"2到4个短标签，用逗号分隔"}]}，'
         'items 里必须是 %d 条。' % count)


def ensure(con):
    con.execute('CREATE TABLE IF NOT EXISTS persona_library (id TEXT PRIMARY KEY,circle TEXT NOT NULL DEFAULT \'\','
                'title TEXT NOT NULL,body TEXT NOT NULL,tags TEXT NOT NULL DEFAULT \'\',source TEXT NOT NULL DEFAULT \'manual\','
                'created INTEGER NOT NULL,updated INTEGER NOT NULL)')


def items(con, circle):
    ensure(con)
    rows = con.execute('SELECT id,title,body,tags,source,updated FROM persona_library '
                       'WHERE circle=? ORDER BY updated DESC, id',
                       (circle,)).fetchall()
    return [{'id': r[0], 'title': r[1], 'body': r[2], 'tags': r[3], 'source': r[4], 'updated': r[5]} for r in rows]


def _clean_title(title, text):
    title = str(title or '').strip()[:MAX_TITLE]
    return title or (text[:14] + ('…' if len(text) > 14 else ''))


def _norm(text):
    return re.sub(r'[\s，。、,.；;：:「」]', '', str(text or ''))


def _head(body):
    """取正文里的「年级加专业」：从第一个「大几」开始截到第一个逗号。"""
    text = str(body or '')
    m = re.search(r'大[一二三四]', text[:60])
    if not m:
        return ''
    first = text[m.start():].split('，')[0]
    first = ''.join(ch for ch in first if ch not in '，。、；：！？…「」（） ')
    return first[:8]


def campus_bad(text):
    """只拦明确写反的：大一大二写金花，或分段培养专业的大三大四写曲江，以及反过来。"""
    head = _head(text)
    grade = head[:2]
    if grade in ('大一', '大二'):
        return '金花' in text
    if grade in ('大三', '大四'):
        if any(k in head for k in SPLIT_MAJORS):
            return '曲江' in text
        if any(k in head for k in FIXED_MAJORS):
            return '金花' in text
    return False


def save(con, circle, body):
    ensure(con)
    text = str(body.get('body') or '').strip()
    title = _clean_title(body.get('title'), text)
    tags = str(body.get('tags') or '').strip()[:80]
    if not text:
        raise ValueError('人设内容不能为空')
    if len(text) > MAX_BODY:
        raise ValueError('人设内容请控制在 %d 字以内，现在 %d 字' % (MAX_BODY, len(text)))
    rid = str(body.get('id') or '').strip()
    now = int(time.time())
    if rid:
        row = con.execute('SELECT circle FROM persona_library WHERE id=?', (rid,)).fetchone()
        if not row:
            raise ValueError('这条人设不存在，可能已被删除')
        if row[0] != circle:
            raise ValueError('这条人设不属于当前圈子')
        con.execute('UPDATE persona_library SET title=?,body=?,tags=?,updated=? WHERE id=?',
                    (title, text, tags, now, rid))
        return {'saved': True, 'id': rid, 'updated': True}
    rid = 'L' + secrets.token_hex(8)
    con.execute('INSERT INTO persona_library VALUES (?,?,?,?,?,?,?,?)',
                (rid, circle, title, text, tags, 'manual', now, now))
    return {'saved': True, 'id': rid, 'updated': False}


def remove(con, circle, rid):
    ensure(con)
    row = con.execute('SELECT circle FROM persona_library WHERE id=?', (rid,)).fetchone()
    if not row:
        raise ValueError('这条人设不存在')
    if row[0] != circle:
        raise ValueError('这条人设不属于当前圈子')
    con.execute('DELETE FROM persona_library WHERE id=?', (rid,))
    return {'deleted': True, 'id': rid}


def apply_to_actors(con, circle, rid, ids, text=''):
    """把一条人设写给指定账号：只改 personas 表，tags 保留原值。"""
    ensure(con)
    ids = [str(x) for x in (ids or []) if str(x).isdigit()]
    if not ids:
        raise ValueError('先选要套用的账号')
    if rid:
        row = con.execute('SELECT body FROM persona_library WHERE id=? AND circle=?', (rid, circle)).fetchone()
        if not row:
            raise ValueError('这条人设不存在')
        text = row[0]
    text = str(text or '').strip()
    if not text:
        raise ValueError('人设内容为空')
    if len(text) > MAX_BODY:
        raise ValueError('人设内容请控制在 %d 字以内' % MAX_BODY)
    done = []
    for uid in ids:
        row = con.execute('SELECT tags FROM personas WHERE circle=? AND identity=?', (circle, uid)).fetchone()
        con.execute('INSERT OR REPLACE INTO personas VALUES (?,?,?,?)',
                    (circle, uid, row[0] if row else '', text))
        done.append(uid)
    return {'applied': len(done), 'ids': done, 'body': text}


def _take(out):
    title = str(out.get('title') or '').strip()
    text = str(out.get('body') or '').strip()
    tags = str(out.get('tags') or '').strip()
    if not text:
        raise ValueError('模型没有给出可用的人设，请换一种描述再试')
    if len(text) < 40:
        raise ValueError('模型给的内容太短（%d 字），请把要求写具体一点再试' % len(text))
    if len(text) > MAX_BODY:
        text = text[:MAX_BODY]
    return {'title': _clean_title(title, text), 'body': text, 'tags': tags[:80],
            'source': 'ai', 'saved': False}


def generate(con, circle, key_path, description, school=''):
    description = str(description or '').strip()
    if len(description) < 4:
        raise ValueError('先写一下你要什么样的人，比如「大三女生，学建筑，说话冷，不爱劝人」')
    if len(description) > 500:
        raise ValueError('描述请控制在 500 字以内')
    out, meta = model_client.call(con, circle, key_path, _system_one(school),
                                  {'圈主的要求': description}, max_tokens=900, business_ref=model_client.task_ref(con,circle,'persona_lib/0',(school,description)))
    return {'item': _take(out), 'model': meta.get('model', ''), 'note': '还没入库，点「存入库」才保存'}


def _public(job):
    return {'state': job['state'], 'total': job['total'], 'done': job['done'],
            'added': job['added'], 'error': job['error'], 'items': list(job['items'][-6:])}


def bulk_status(circle):
    job = _JOBS.get(str(circle))
    if not job:
        return {'state': 'idle', 'total': 0, 'done': 0, 'added': 0, 'error': '', 'items': []}
    return _public(job)


def bulk_start(connect, circle, key_path, school, count=None, hint=''):
    if connect is None:
        raise ValueError('生成任务不可用，请重启后台服务')
    try:
        total = int(count)
    except (TypeError, ValueError):
        total = BULK_DEFAULT
    total = max(1, min(BULK_MAX, total))
    key = str(circle)
    with _JOB_LOCK:
        job = _JOBS.get(key)
        if job and job['state'] == 'running':
            return _public(job)
        job = {'state': 'running', 'total': total, 'done': 0, 'added': 0, 'error': '',
               'items': [], 'started': int(time.time())}
        _JOBS[key] = job
    threading.Thread(target=_worker, args=(connect, circle, key_path, school, job, str(hint or '')),
                     daemon=True).start()
    return _public(job)


def _worker(connect, circle, key_path, school, job, hint):
    try:
        seen = set()
        heads = set()
        with connect() as con:
            ensure(con)
            for row in con.execute('SELECT title,body FROM persona_library WHERE circle=?', (circle,)):
                seen.add(_norm(str(row[0]) + str(row[1])[:24]))
                h = _head(row[1])
                if h:
                    heads.add(h)
        stall = 0
        while job['done'] < job['total']:
            size = min(BULK_BATCH, job['total'] - job['done'])
            with connect() as con:
                out, _meta = model_client.call(
                    con, circle, key_path, _system_bulk(school, size),
                    {'这一批写几条': '%d 条' % size,
                     '已经写过的年级加专业（这次一个都不要重复）': sorted(heads),
                     '圈主的补充要求': hint or '无'}, max_tokens=2600, business_ref=model_client.task_ref(con,circle,'persona_lib/1',(job.get('started'),job['total'],job['done'],stall,hint)))
            rows = out.get('items') if isinstance(out, dict) else None
            if not isinstance(rows, list) or not rows:
                raise ValueError('模型没有返回人设列表')
            added = 0
            now = int(time.time())
            with connect() as con:
                for row in rows:
                    if job['done'] >= job['total']:
                        break
                    if not isinstance(row, dict):
                        continue
                    text = str(row.get('body') or '').strip()
                    if len(text) < 125:
                        continue
                    if campus_bad(text):
                        continue
                    sig = _norm(str(row.get('title') or '') + text[:24])
                    h = _head(text)
                    if sig in seen or h in heads:
                        continue
                    seen.add(sig)
                    heads.add(h)
                    con.execute('INSERT INTO persona_library VALUES (?,?,?,?,?,?,?,?)',
                                ('L' + secrets.token_hex(8), circle, _clean_title(row.get('title'), text),
                                 text[:MAX_BODY], str(row.get('tags') or '').strip()[:80], 'ai', now, now))
                    job['done'] += 1
                    job['added'] += 1
                    job['items'].append(_clean_title(row.get('title'), text))
                    added += 1
            if not added:
                stall += 1
                if stall >= 4:
                    job['error'] = '模型连续给出重复内容，先停在这里，已经入库的照样保留'
                    break
        job['state'] = 'done'
    except Exception as e:
        job['state'] = 'failed'
        job['error'] = str(e) or '生成中断'


def handle(con, circle, body, key_path, connect=None, school=''):
    action = str(body.get('action') or 'list')
    if action == 'list':
        all_items = items(con, circle)
        return {'items': all_items, 'total': len(all_items)}
    if action == 'save':
        return save(con, circle, body)
    if action == 'delete':
        return remove(con, circle, str(body.get('id') or ''))
    if action == 'apply':
        return apply_to_actors(con, circle, str(body.get('id') or ''), body.get('ids'), body.get('body') or '')
    if action == 'generate':
        return generate(con, circle, key_path, body.get('description'), school)
    if action == 'bulk':
        return bulk_start(connect, circle, key_path, school, body.get('count'), body.get('hint'))
    if action == 'bulk_status':
        return bulk_status(circle)
    raise ValueError('未配置的操作')
