"""Scoped, conservative FAQ retrieval. No model call or automatic posting."""
import re
import unicodedata
import knowledge_freshness

def normalize(value):
    return re.sub(r'[\W_]+','',unicodedata.normalize('NFKC',value).lower())

def grams(value):
    return {value[i:i+2] for i in range(len(value)-1)}

def preview(connection,circle,question):
    if not isinstance(question,str) or not 2<=len(question.strip())<=500:
        raise ValueError('请输入2–500字的问题')
    query=normalize(question)
    if len(query)<2:raise ValueError('请输入有效的问题文字')
    rows=connection.execute('SELECT id,question,answer,source,updated FROM knowledge WHERE circle=? ORDER BY updated DESC LIMIT 500',(circle,)).fetchall()
    pilot=True
    validity=knowledge_freshness.load(connection,circle) if pilot else {}
    day=knowledge_freshness.today() if pilot else None
    ranked=[]
    inactive=False
    for uid,q,answer,source,updated in rows:
        if not source.strip():continue
        n=normalize(q)
        exact=n==query
        a,b=grams(query),grams(n)
        inter=len(a&b)
        score=1.0 if exact else max(inter/max(len(a),len(b),1), (inter/max(min(len(a),len(b)),1)*0.8) if inter>=2 else 0.0)
        if score>=.35:
            vrec=validity.get(uid)
            desc=knowledge_freshness.describe(vrec,q,answer,day) if pilot else {}
            is_perm=str((desc or {}).get('mode') or '')=='permanent' or (isinstance(vrec,(list,tuple)) and len(vrec)>0 and str(vrec[0])=='permanent')
            if pilot and not is_perm and not knowledge_freshness.usable(desc,question,day):
                inactive=True
                continue
            ranked.append({'id':uid,'question':q,'answer':answer,'source':source,
                           'updated':updated,'score':round(score,3),'exact':exact})
    ranked.sort(key=lambda x:(x['exact'],x['score']),reverse=True)
    candidates=ranked[:3]
    exact=[r for r in ranked if r['exact']]
    if exact and len({r['answer'].strip() for r in exact})>1:
        return {'state':'conflicting_sources','answer':'','sources':candidates,
                'message':'同一问题有不同答案，请先核实资料；不会自动选一个回答。','model_used':False}
    if exact:
        item=exact[0]
        return {'state':'matched','answer':item['answer'],'sources':[item],
                'message':'资料原文预览，未调用 AI，未发送到狐友。','model_used':False}
    if not candidates and inactive:
        return {'state':'no_current_evidence','answer':'','sources':[],
                'message':'没有确认适用的资料。请核实最新通知后再回答。','model_used':False}
    return {'state':'candidates' if candidates else 'no_evidence','answer':'','sources':candidates,
            'message':'找到相关资料，请人工确认后使用。' if candidates else '当前圈子没有可靠匹配资料，不生成答案。',
            'model_used':False}
