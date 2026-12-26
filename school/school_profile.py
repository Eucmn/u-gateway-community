"""学校资料：本科还是专科、本校有哪些专业大类、具体专业清单。圈主自己在后台确认。

采集素材时按这份资料判断：专科不采考研保研，专业大类对不上的也不采。
新圈扫码绑定时自动调用大模型预填默认值（本专科、保研资格、专业大类、具体专业清单），
圈主在后台看到的是已填好的默认值，需要改再手动改；手动保存后不再被自动覆盖。
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json, sqlite3, threading, time
import region_guard

LEVELS = ('本科', '专科')

# 采集时要认的专业大类。名字要短，圈主一眼看得懂。
SUBJECTS = ('工学', '理学', '经济管理', '法学', '医学', '师范教育',
            '文学外语', '历史哲学', '农学', '艺术', '体育', '军事公安')

BAOYAN_PRESET = set()
SELECTION_PRESET = set()
PRESET = {}


def _clean_majors(raw):
    if isinstance(raw, str):
        raw = [x for x in raw.replace('、', ',').replace('，', ',').split(',') if x.strip()]
    out = []
    for m in (raw or []):
        m = str(m).strip()
        if m.endswith('专业') and len(m) > 3:
            m = m[:-2].strip()
        if len(m) >= 2 and m not in out:
            out.append(m)
    return out[:120]


def load(con, circle):
    """读这所学校的资料。没保存过就返回预置值，confirmed=False。"""
    key = str(circle)
    row = con.execute("SELECT value FROM settings WHERE circle=? AND scope='school_profile'", (key,)).fetchone()
    if row:
        try:
            value = json.loads(row[0])
        except Exception:
            value = {}
        if isinstance(value, dict) and value.get('level') in LEVELS:
            subs = [s for s in (value.get('subjects') or []) if s in SUBJECTS]
            majors = _clean_majors(value.get('majors') or [])
            return {
                'level': value['level'],
                'subjects': subs,
                'baoyan': bool(value.get('baoyan')),
                'select': key in SELECTION_PRESET,
                'majors': majors,
                'confirmed': not bool(value.get('auto_filled')),
                **region_guard.load(con, key),
            }
    return {
        'level': '',
        'subjects': list(PRESET.get(key, ())),
        'baoyan': key in BAOYAN_PRESET,
        'select': key in SELECTION_PRESET,
        'majors': [],
        'confirmed': False,
        **region_guard.load(con, key),
    }


def clean(value, old=None):
    """后台提交上来的值，校验完再存。

    前端勾选框提交上来是 {'level':'本科','subj:工学':true,...}，
    也接受直接给 {'level':'本科','subjects':['工学']} 的写法。
    """
    if not isinstance(value, dict):
        raise ValueError('资料格式错误')
    old = old if isinstance(old, dict) else {}
    level = str(value.get('level', old.get('level')) or '').strip()
    if level not in LEVELS:
        raise ValueError('学校层次只能选本科或专科')
    if 'subjects' in value:
        raw = value['subjects']
    elif any(k.startswith('subj:') for k in value):
        raw = [k[5:] for k, v in value.items() if k.startswith('subj:') and v in (True, 'true', 'on', '1')]
    else:
        raw = old.get('subjects', [])
    if isinstance(raw, str):
        raw = [x for x in raw.split(',') if x]
    subs = []
    for s in (raw or []):
        s = str(s).strip()
        if s in SUBJECTS and s not in subs:
            subs.append(s)
    baoyan = value.get('baoyan', old.get('baoyan')) in (True, 'true', 'on', '1', 1)
    majors = _clean_majors(value.get('majors') if 'majors' in value else old.get('majors', []))
    out = {**old, 'level': level, 'subjects': subs, 'baoyan': baoyan, 'majors': majors}
    out.pop('auto_filled', None)
    return out


def save(con, circle, value):
    row = con.execute("SELECT value FROM settings WHERE circle=? AND scope='school_profile'",
                      (str(circle),)).fetchone()
    old = json.loads(row[0]) if row else load(con, circle)
    got = clean(value, old)
    con.execute('INSERT OR REPLACE INTO settings VALUES (?,?,?)',
                (str(circle), 'school_profile', json.dumps(got, ensure_ascii=False)))
    return got


_PREFILL_SYS = """你是中国高等教育院校信息核验助手。根据给定的校园圈名称，识别对应的中国高校，并严格按 JSON 格式返回该校的公开办学信息：
{
  "is_college": true,
  "school_name": "规范全称",
  "level": "本科" 或 "专科",
  "baoyan": true 或 false,
  "subjects": ["工学", "经济管理"],
  "majors": ["水利水电工程", "电气工程及其自动化", "..."]
}
要求：
1. 如果圈子名称明显不是高校（如地方百事通、纯兴趣社区），设 "is_college": false，其余留空。
2. level 只能是 "本科" 或 "专科"（职业技术学院/高等专科学校/职业学院通常为"专科"，职业技术大学/本科高校为"本科"）。
3. baoyan 表示该校是否具有教育部批准的推免（保研）资格；专科院校和绝大多数民办本科、普通二本无保研资格，填 false。
4. subjects 只能从以下 12 个标准大类中选择该校实际开设的门类：工学、理学、经济管理、法学、医学、师范教育、文学外语、历史哲学、农学、艺术、体育、军事公安。宁可只填确有把握的，不要乱填。
5. majors 列出该校实际开设的主要具体本科/专科专业名称（20~60个常见专业，不带"专业"二字后缀，只列确有开设的，不要编造）。
6. 只输出纯 JSON，不要任何解释或 Markdown 代码块。"""


def prefill(con, circle, school_name, key_path=None, overwrite=False):
    """调用大模型自动检测并补全 school_profile 的空字段，绝不覆盖圈主已手动设置的值。"""
    key = str(circle)
    name = str(school_name or '').strip()
    if not name or name == '待绑定圈子':
        return {'skipped': True, 'reason': 'empty_name'}
    row = con.execute("SELECT value FROM settings WHERE circle=? AND scope='school_profile'", (key,)).fetchone()
    old = {}
    if row:
        try:
            old = json.loads(row[0]) or {}
        except Exception:
            old = {}
    geography = region_guard.infer(name)
    merged_geo = {**geography, **old}
    if row and merged_geo != old:
        con.execute('UPDATE settings SET value=? WHERE circle=? AND scope=\'school_profile\'',
                    (json.dumps(merged_geo, ensure_ascii=False), key))
    old = merged_geo
    if not row and geography:
        con.execute('INSERT INTO settings VALUES (?,?,?)',
                    (key, 'school_profile', json.dumps({**geography, 'auto_filled': True}, ensure_ascii=False)))
    has_level = old.get('level') in LEVELS
    has_subs = bool([s for s in (old.get('subjects') or []) if s in SUBJECTS])
    has_majors = bool(_clean_majors(old.get('majors') or []))
    if not overwrite and has_level and has_subs and has_majors:
        return {'skipped': True, 'reason': 'already_complete'}

    import model_client
    kp = key_path or (_data_home() + '/school/model.key')
    _cfg, _eff = model_client.effective(con, key, kp, 'text')
    _api_key = (_eff or {}).get('key') or ''
    if not _api_key:
        return {'ok': False, 'reason': 'no_model_key'}
    _prov = (_eff or {}).get('provider') or 'deepseek'
    _base = (_eff or {}).get('base_url') or model_client.PROVIDERS.get(_prov, {}).get('base_url') or 'https://api.deepseek.com'
    _mdl = 'deepseek-chat' if _prov == 'deepseek' else ((_eff or {}).get('model') or 'deepseek-chat')
    _asked = model_client._ask(_base, _api_key, _mdl, _PREFILL_SYS, {'circle_name': name}, max_tokens=1500, timeout=45)
    res = _asked[0] if isinstance(_asked, tuple) else _asked
    if not isinstance(res, dict):
        return {'ok': False, 'reason': 'bad_llm_response'}
    if not res.get('is_college', True):
        return {'skipped': True, 'reason': 'not_college'}

    llm_level = str(res.get('level') or '').strip()
    llm_subs = [s for s in (res.get('subjects') or []) if s in SUBJECTS]
    llm_baoyan = bool(res.get('baoyan')) and llm_level == '本科'
    llm_majors = _clean_majors(res.get('majors') or [])

    merged = dict(old)
    if overwrite or not has_level:
        if llm_level in LEVELS:
            merged['level'] = llm_level
    if overwrite or not has_subs:
        if llm_subs:
            merged['subjects'] = llm_subs
    if overwrite or not row:
        merged['baoyan'] = llm_baoyan
    if overwrite or not has_majors:
        if llm_majors:
            merged['majors'] = llm_majors
    if not row:
        merged['auto_filled'] = True

    if merged.get('level') not in LEVELS:
        return {'ok': False, 'reason': 'no_valid_level'}

    con.execute('INSERT OR REPLACE INTO settings VALUES (?,?,?)',
                (key, 'school_profile', json.dumps(merged, ensure_ascii=False)))
    return {'ok': True, 'profile': merged}


def prefill_async(db_path, circle, school_name, key_path=None, delay=1):
    """扫码绑定后异步执行一次自动检测与预填，不阻塞绑定接口。"""
    def _run():
        if delay:
            time.sleep(delay)
        try:
            con = sqlite3.connect(str(db_path), timeout=30)
            try:
                prefill(con, circle, school_name, key_path=key_path, overwrite=False)
                con.commit()
            finally:
                con.close()
        except Exception:
            pass
    threading.Thread(target=_run, daemon=True, name=f'sp-prefill-{circle}').start()
