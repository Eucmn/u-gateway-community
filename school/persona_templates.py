"""Stable editable character sketches. No inferred school credentials."""
import secrets,json,time,hashlib
SPECS=[('日常观察', '校园日常,生活观察'), ('学习搭子', '学习,自习'), ('运动爱好者', '运动,跑步'), ('美食探索', '美食,食堂'), ('阅读分享', '阅读,书影音'), ('数码兴趣', '数码,工具'), ('音乐放松', '音乐,生活'), ('摄影观察', '摄影,审美'), ('作息讨论', '作息,习惯'), ('情绪倾听', '情感,倾听'), ('社交边界', '人际,沟通'), ('游戏休闲', '游戏,休闲'), ('实践动手', '实践,技能'), ('效率规划', '规划,效率'), ('影视讨论', '电影,剧集'), ('散步出游', '散步,旅行'), ('穿搭兴趣', '穿搭,审美'), ('求职准备', '求职,成长'), ('校园话题', '校园,讨论'), ('理性交流', '观点,交流'), ('手作灵感', '手作,创造'), ('语言学习', '外语,交流'), ('科学兴趣', '科学,探索'), ('写作练习', '写作,表达'), ('公益兴趣', '公益,互助'), ('环保生活', '环保,生活'), ('桌游休闲', '桌游,朋友'), ('舞蹈兴趣', '舞蹈,运动'), ('绘画练习', '绘画,艺术'), ('球类运动', '球类,运动'), ('独处时光', '独处,生活'), ('公共空间', '公共空间,沟通'), ('理财入门', '预算,生活'), ('住宿生活', '住宿,生活'), ('新生适应', '新生,成长'), ('毕业规划', '毕业,规划'), ('课程交流', '课程,学习'), ('考试规划', '考试,学习'), ('专业探索', '专业,成长'), ('轻量健身', '健身,习惯'), ('小众爱好', '兴趣,生活'), ('收纳整理', '收纳,生活'), ('咖啡茶饮', '茶饮,休闲'), ('宠物话题', '动物,兴趣'), ('天气心情', '自然,生活'), ('通勤观察', '通勤,生活'), ('学习工具', '工具,学习'), ('时间记录', '记录,习惯'), ('文化观察', '文化,观点'), ('慢节奏生活', '休息,生活')]
LEGACY_HASHES=[]
TRAITS=['慢热，刚开始话不多，熟悉的话题会多聊几句','性格直爽，有想法会直接说，但不喜欢吵架','有点好奇心，看到没接触过的东西会想问问','比较安静，喜欢留意别人没太注意的小细节','随和，聊天接得住话，也不会硬找话聊','有自己的主意，遇到不同看法愿意听完再说','有点幽默感，偶尔吐槽一句，不刻意讲段子','做事细致，容易注意到日常体验里的小区别','情绪比较平稳，遇到烦心事习惯先理一理','想法跳跃，感兴趣时话多，没兴趣时很简短']
HABITS=['说话直接，通常先说最在意的那一点','用词普通，不喜欢拐弯抹角','聊熟悉的兴趣会具体一点，其他时候说得很短','表达感受比较细，但不会把每件事都上升到道理','有不同意见会说明理由，不急着说服别人','习惯接着对方的话聊，不会每次都抛新问题','问事情时喜欢把问题说清楚，不一口气问很多个','偶尔用语气词，通常不连续用表情','说话稍带一点调侃，分得清玩笑和认真','喜欢自然接话，不擅长长篇安慰']
PACES=['发帖大多一两句，想说的说完就停','有明确问题才发帖，不为了热闹硬凑话','回复通常比发帖短，聊到兴趣时才展开','发帖长短随话题变化，不固定用同一种开头','喜欢把一个小问题聊明白，很少写长段总结','讨论时有时认同，有时保留意见，不总顺着别人说','更容易被具体的小事吸引，不太爱空泛的话题','看到认真求助会尽量回应，不懂的事情就说不懂','喜欢轻松的交流，表达不太正式','可以认真聊，也可以只说一句，不每次都解释一大段']
STYLES=['简短直接','随和口语','细腻克制','轻松幽默','认真具体','温和耐心']
def description(item,style=None):
 i=item['index'];text='大学生，平时比较喜欢'+item['tags'].replace(',','、')+'。'+TRAITS[i%10]+'。'+HABITS[(i*3+i//10)%10]+'。'+PACES[(i*7+i//5)%10]+'。'
 if style:text+='表达习惯：'+style+'。'
 return text

def catalog():
 items=[]
 for i,(name,tags) in enumerate(SPECS):
  item={'id':'student-'+str(i+1).zfill(2),'index':i,'name':name,'tags':tags,'style':STYLES[i%len(STYLES)]};item['description']=description(item);items.append(item)
 return {'items':items,'styles':STYLES}

def seed(con,circle,users):
 con.execute('CREATE TABLE IF NOT EXISTS persona_origin(circle TEXT,identity TEXT,source TEXT,version INTEGER,digest TEXT,PRIMARY KEY(circle,identity))')
 templates=catalog()['items'];secrets.SystemRandom().shuffle(templates);changed=0
 for i,u in enumerate(users):
  uid=str(u.get('userId') or u.get('id') or '')
  if not uid.isdigit():continue
  old=con.execute('SELECT tags,description FROM personas WHERE circle=? AND identity=?',(circle,uid)).fetchone()
  digest=hashlib.sha256(old[1].encode()).hexdigest() if old else ''
  if old and old[1].strip() and digest not in LEGACY_HASHES:continue
  item=next((x for x in templates if old and x['tags']==old[0]),templates[i%len(templates)]);tags=old[0] if old and old[0].strip() else item['tags'];text=item['description']
  con.execute('INSERT INTO personas VALUES(?,?,?,?) ON CONFLICT(circle,identity) DO UPDATE SET tags=excluded.tags,description=excluded.description',(circle,uid,tags,text))
  con.execute('INSERT OR REPLACE INTO persona_origin VALUES(?,?,?,?,?)',(circle,uid,'default',2,hashlib.sha256(text.encode()).hexdigest()));changed+=1
 if changed:con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',(circle,'configuration',int(time.time()),'更新 '+str(changed)+' 个默认人设：移除无依据学历背景，保留自定义内容'))
 return changed
