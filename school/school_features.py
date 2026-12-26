"""单校功能分级：普通学校只开放基础发帖链路，测试版学校全部开放。

判定来源只有一个：中央登记库 schools.beta，也就是总后台卡片上那个「测试功能」开关。
本模块只做策略判断，不写库。前端隐藏菜单不算数，server.py 在派发请求前拦截。
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import json,os,sqlite3,time

# 普通学校（beta=0）开放的功能键
BASE=('overview','accounts','posting','anonymous','materials','posting_logs','comments','interaction','move','knowledge','qa','content_monitor')

# 体验学校（自助申请、还没转正）不开放资料库这几块，其余同普通学校。
# 判定读中央登记库：trial_apps 有记录且 promoted_at 为空。读不到就按「不是体验」，正式学校不受影响。
TRIAL_DENY=()   # 2026-11-07 体验校功能与正式校一致，不再拦任何页；要再拦就往元组里加 key
_TRIAL_CACHE={}


def trial_school(school=None):
 """这所学校是不是还在体验期。带 30 秒缓存，渲染一次页面不用反复开库。"""
 school=school or os.environ.get('HUYOU_SCHOOL','')
 if not school:return False
 now=time.time()
 hit=_TRIAL_CACHE.get(school)
 if hit and now-hit[1]<30:return hit[0]
 value=False
 try:
  db=os.environ.get('HUYOU_REGISTRY',(_data_home() + '/registry/registry.sqlite3'))
  con=sqlite3.connect('file:%s?mode=ro'%db,uri=True,timeout=2)
  try:
   row=con.execute('SELECT promoted_at FROM trial_apps WHERE school=?',(school,)).fetchone()
   value=bool(row and not row[0])
  finally:con.close()
 except Exception:
  value=False
 _TRIAL_CACHE[school]=(value,now)
 return value

# 会执行动作的功能（各自一个开关），顺序即首页展示顺序
FEATURES=(('anonymous','匿名发帖'),('move','移帖'),('content_monitor','内容监测'),
          ('collector','资料采集'),('qa','AI 问答'))

# 功能键 → (配置作用域, 字段名)
SWITCH={'posting':('posting','enabled'),
        'anonymous':('posting','anonymous_enabled'),
        'comments':('comment','enabled'),
        'move':('move_auto','enabled'),
        'content_monitor':('content_monitor','enabled'),
        'collector':('collector','enabled'),
        'qa':('qa','enabled')}

# 历史上默认开着的功能；其余功能开通后默认关闭，由管理员自己打开
DEFAULT_ON=('move',)

def switches(con,circle):
 """读每个功能自己的开关。缺省：移帖开，其余关。"""
 out={}
 for key,(scope,field) in SWITCH.items():
  row=con.execute('SELECT value FROM settings WHERE circle=? AND scope=?',(circle,scope)).fetchone()
  value=json.loads(row[0]) if row else {}
  # Match the actual learning worker after learning configuration exists.
  if key=='collector' and con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='learning_state'").fetchone():
   learning_row=con.execute('SELECT value FROM learning_state WHERE circle=?',(circle,)).fetchone()
   learning=json.loads(learning_row[0]) if learning_row else {}
   if learning.get('start'):value=learning
  out[key]=bool(value.get(field,key in DEFAULT_ON))
 return out

def states(beta,active,con,circle):
 """首页状态胶囊：entitled=是否已开通，on=实际是否在跑。未开通或已到期一律算关闭。"""
 sw=switches(con,circle)
 rows=[]
 for key,name in FEATURES:
  entitled=bool(beta) or ('knowledge' if key=='collector' else key) in BASE
  rows.append({'key':key,'name':name,'entitled':entitled,'on':bool(entitled and active and sw.get(key))})
 return rows

# 侧栏页面 → 功能键
PAGES={
 '运行概况':'overview',
 '账号与人设':'accounts',
 '自动发帖':'posting',
 '匿名发帖':'anonymous',
 '素材库':'materials',
 '发帖记录':'posting_logs',
 '自动评论':'comments',
 '评论记录':'interaction',
 '移帖规则':'move',
 '移帖记录':'move',
 '通知设置':'overview',
 '本校资料库':'knowledge',
 '学校资料':'overview',
 'AI 问答设置':'qa',
 'AI 问答记录':'qa',
 '资料记录':'knowledge',
}

# /api/logs 的记录类别 → 功能键
LOG_CATEGORY={'posting':'posting_logs','interaction':'interaction','governance':'move','qa':'qa','knowledge':'knowledge'}

# /api/config 的配置类别 → 功能键；model/vision/contact 属于初始化，不受限
CONFIG_SCOPE={'posting':'posting','qa':'qa','admin_ai':'qa','collector':'knowledge','move':'move','governance':'move','comment':'comments'}

DENY='该功能未开通，需要开通请联系超级管理员'


def feature(path,body):
 """这个请求落在哪个功能键上；返回 None 表示不受分级限制。"""
 if path=='/api/move':return 'move'
 if path=='/api/comments':return 'comments'
 if path.startswith('/api/knowledge/'):return 'knowledge'
 if path=='/api/collector':return 'knowledge'
 if path=='/api/logs':return LOG_CATEGORY.get(str(body.get('category') or ''))
 if path=='/api/config':return CONFIG_SCOPE.get(str(body.get('scope') or ''))
 return None


def open_for(beta,path,body):
 """beta=True 全开；否则只有 BASE 里的功能可用。体验学校再扣掉资料库那几块。"""
 if beta:return True
 key=feature(path,body)
 if key in TRIAL_DENY and trial_school():return False
 return key is None or key in BASE


def page_open(beta,name):
 """侧栏某个页面是否可用；未登记的页面按未开通处理。"""
 if beta:return True
 key=PAGES.get(name)
 if key in TRIAL_DENY and trial_school():return False
 return key in BASE
