"""Large original nickname pool; no external API or profile mutation."""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import gzip,json,re,secrets
from collections import Counter
from pathlib import Path
FILE=Path((_data_home() + '/school/assets/nicknames/nicknames-active.json.gz'))
_CACHE=None
_STYLES_BY_NAME={}
def data():
 global _CACHE
 if _CACHE is None:
  raw=json.loads(gzip.decompress(FILE.read_bytes()))
  groups=raw['styles']
  names=[n for values in groups.values() for n in values]
  if not names or len(names)!=len(set(names)):raise ValueError('昵称库校验未通过')
  _STYLES_BY_NAME.update((name.casefold(),style) for style,values in groups.items() for name in values)
  _CACHE=groups
 return _CACHE
def similar(a,b):
 a=str(a).lower();b=str(b).lower()
 if a==b:return True
 if min(len(a),len(b))>=3 and (a in b or b in a):return True
 def grams(s):return {s[i:i+2] for i in range(len(s)-1)}
 x,y=grams(a),grams(b)
 return bool(x and y and len(x&y)/max(1,len(x|y))>=.45)
# Compare templates within the circle separately from the exact-name history.
_OPENERS = re.compile(r'^(正在|偶尔|有点|有一点|不太|刚出炉|还在|又在|只想|不想|总想|快要|马上|已经|暂时|偷偷|悄悄|默默|慢慢|经常|每天|最近|今天|明天|准备|刚刚)')
_ANIMAL_WORDS=tuple(sorted(('金毛','萨摩','萨摩耶','暹罗','布偶','布偶猫','柯基','柴犬','哈士奇','泰迪','比熊','边牧','英短','美短','橘猫','狸花','奶牛猫','龙猫','雪纳瑞','博美','吉娃娃','阿拉斯加','拉布拉多','金渐层','银渐层','折耳','仓鼠','豚鼠','刺猬','海豹','水豚','水獭','海獭','考拉','企鹅','松鼠','狐狸','赤狐','白狐','雪狐','狸猫','小狐','小鼠','小猫','小狗','小鹿','小马','小牛','小羊','小狼','小虎','小熊','小象','小兔','小鸭','小鸡','小鹅','小鸽','小鹭','小鹤','小鲨','小鲸','小蛇','小猴','小獭','小貂','小蟹','小雀','小猪','小龟','小虾','小貂','黑猫','白猫','小鱼','熊猫','小鸥','海豚','兔子','鹦鹉','鸽子','乌鸦','喜鹊','麻雀','候鸟','小鹿','小羊','小牛','小马','小虎','小熊','小狼','小兔','小鸭','小鸡','小鹅','小鸽','小鹭','小鹤','小鲨','小鲸','小蛇','小猴','小獭','小貂','小蟹','小雀','小猪','小龟','小虾','小貂','小鱼','小猫','小狗','小狐','小鼠','小象'),key=len,reverse=True))
_ANIMAL_END = re.compile(r'(?:小[猫狗狐鼠象熊鹿兔羊猪狼鸟鸭鱼龙虎企鹅]|柯基|布偶猫|仓鼠|柴犬|水豚|海獭|刺猬|小鲨|小鲸|小鹅|小鸽|小鹭|小马|小牛|小猴|小蛇)$')
_STATUS_END = re.compile(r'(?:有点困|未读信|同学|本人|一小口|在放假|已下课|在听歌|刚睡醒|在休息|不营业|请稍候|等下课|慢半拍|不着急|在晒太阳|已离线|在发呆|别催啦|不在线|想下班|在路上|慢递)$')
_COMMON_PREFIX = re.compile(r'^(?:常温|快乐|忙碌|勇敢|元气|幸运|安静|自由|社恐|干饭|摸鱼|放空|走神|发呆|梦游|迷糊|清醒|温柔|可爱|认真|努力|低调|快乐)')
_POETIC_END = re.compile(r'(?:尾声|留白|未眠|回声|余温|序曲|碎片|序章|手札|来信|小记|散记|片段|手记|札记|笔记|日记|信箱|记事|慢递|心事)$')
_COLORS=tuple(sorted(('丁香紫','松绿','靛紫','天蓝','浅灰','茶色','浅黄','酒红','象牙白','梅子色','石灰','墨灰','墨绿','鹅黄','银灰','雾蓝','豆绿','香芋紫','橘色','纯白','烟粉','珊瑚粉','栗色','浅蓝','深蓝','浅绿','深绿','粉','红','橙','黄','绿','青','蓝','紫','白','黑','灰','棕','金','银'),key=len,reverse=True))
_NAME_SMALL = re.compile(r'^[一-鿿]小[一-鿿]')
_NAME_REDUP = re.compile(r'^[\u4e00-\u9fff](.)\1$')
_ROLE = re.compile(r'(?:测试员|收藏家|巡逻员|观察员|记录员|听众|观众|乘客|会员|用户|打工人|铲屎官|干饭人|梦游者|游客|候鸟|流浪者|研究员)')
_PERSONA_END = re.compile(r'(?:者|员|家|师|灯|人)$')
_POETIC_IMAGE = re.compile(r'星光|月光|海浪|玫瑰|晚风|落日|初春|假日|小镇|雨季')
SCHEDULE_VERSION = 3


def structures(name):
 name=re.sub(r'[\W\d_]+$','',str(name).strip())
 shapes=set()
 opener=_OPENERS.match(name)
 if opener:
  shapes.add('opener:'+opener.group(1))
  if re.search(r'[呢呀啦]$',name):shapes.add('opener-modal')
 animal=next((w for w in _ANIMAL_WORDS if w in name),None)
 if animal:
  shapes.add('animal:'+animal)
  if len(name)-len(animal)>=2:shapes.add('phrase-animal')
  if opener:shapes.add('opener+animal')
 status=_STATUS_END.search(name)
 if status:
  shapes.add('suffix:'+status.group());shapes.add('status-template')
 prefix=_COMMON_PREFIX.match(name)
 if prefix:
  shapes.add('prefix:'+prefix.group());shapes.add('prefix-template')
 if name.endswith(('一小口','一口')):shapes.add('food-portion')
 if any(name.startswith(c) for c in _COLORS):shapes.add('color-prefix')
 if _NAME_SMALL.match(name):shapes.add('name-small')
 if _NAME_REDUP.match(name):shapes.add('name-redup')
 role=_ROLE.search(name)
 if role:
  shapes.add('role:'+role.group());shapes.add('role-template')
 if _PERSONA_END.search(name):shapes.add('persona-template')
 if _POETIC_END.search(name):shapes.add('poetic-suffix')
 if name.endswith(('记事','日记','手记','札记','笔记','手帐','手账')):shapes.add('journal')
 if re.fullmatch(r'[\u3400-\u9fff]{2,}的[\u3400-\u9fff]{1,5}',name):shapes.add('possessive')
 return shapes


def conflicts(candidate, names):
 return any(similar(candidate, name) or structures(candidate) & structures(name) for name in names if name)


def nickname_family(style,name):
 if re.fullmatch(r'[a-zA-Z]+',name):return '短英文'
 if re.fullmatch(r'([\u3400-\u9fff])\1',name):return '叠字'
 if style=='名字绰号':return '名字绰号'
 if len(name)<=2:return '简短称呼'
 if style in ('日常碎念','随口一句'):return '口语短句'
 if style in ('动物绰号','吃喝口袋','景物来信','物件收藏','花草手札'):return '修饰词加名词'
 return '其他昵称'


def choose(excluded=(),style=None,avoid=()):
 groups=data();excluded={str(v).strip().casefold() for v in excluded};avoid=[str(v).strip() for v in avoid if v]
 occupied_shapes=set().union(*(structures(name) for name in avoid))
 # Count the shared structure across topics before applying the requested style.
 counts=Counter(nickname_family(_STYLES_BY_NAME.get(name.casefold()),name) for name in set(avoid))
 rng=secrets.SystemRandom()
 candidates=[(group,n) for group,names in groups.items() for n in rng.sample(names,min(35,len(names)))]
 candidates.sort(key=lambda item:(counts[nickname_family(*item)],item[0]!=style))
 for group,n in candidates:
  if n.casefold() in excluded or re.search(r'\d$',n) or structures(n)&occupied_shapes:continue
  if any(similar(n,old) for old in avoid):continue
  return group,n
 # A wider search preserves the existing fallback when the first sample is crowded.
 fallback=[(group,n) for group,names in groups.items() for n in names]
 rng.shuffle(fallback)
 fallback.sort(key=lambda item:(counts[nickname_family(*item)],item[0]!=style))
 for group,n in fallback:
  if n.casefold() in excluded or re.search(r'\d$',n) or structures(n)&occupied_shapes:continue
  if not any(similar(n,old) for old in avoid):return group,n
 raise ValueError('当前候选过于相近，请换一组')
