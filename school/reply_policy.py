"""Reply permissions: knowledge Q&A may reply as any account of this circle."""
TRIGGERS=('mention','question','all')
MAX_FALLBACK=120

def actor_config(actor,admin,value):
 result=dict(value)
 if str(actor)!=str(admin):
  result['faq']=False;result['reply_mode']='short_social'
 else:result['reply_mode']='administrator'
 return result

def qa_config(admin,value):
 """回复账号由圈主自己选：管理员或本圈任一填充账号都能用。
 选填充账号时前端会把该账号设为专用（不参与自动发帖、不参与自动评论）。
 触发方式默认「被 @ 时」；兜底回复留空就不回。"""
 result=dict(value);selected=str(result.get('actor') or '')
 result['actor']=selected;result.pop('allow_fill',None);result['ai_label']=True
 mode=str(result.get('mode') or 'mention')
 if mode not in TRIGGERS:mode='mention'
 result['mode']=mode
 fallback=' '.join(str(result.get('fallback') or '').split())
 if len(fallback)>MAX_FALLBACK:raise ValueError('兜底回复不能超过 %d 个字'%MAX_FALLBACK)
 result['fallback']=fallback
 result['review']=bool(result.get('review',True))
 _limit=result.get('daily_limit')
 if _limit is None or _limit=='':_limit=10
 try:limit=int(_limit)
 except (TypeError,ValueError):raise ValueError('每日问答上限请填整数')
 if limit<1:raise ValueError('每日问答上限请填大于 0 的整数')
 result['daily_limit']=limit
 return result


def require_actor(value):
    """开启问答前必须指定回复账号。2026-11-10 圈主要求：没指定账号不许发。"""
    if value.get('enabled') and not str(value.get('actor') or '').strip():
        raise ValueError('请先指定回复账号，再开启 AI 问答')
    return value
