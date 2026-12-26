"""Deterministic campus geography and strong geographic bindings in generic posts."""
import json
import re
from functools import lru_cache

# Operational north/south convention. For mixed provinces use campus city.
GROUPS = (
    ('north', '北京', '北京', '北京'),
    ('north', '吉林', '长春', '长春'),
    ('north', '天津', '天津', '天津'),
    ('north', '山东', '济南', '济南'),
    ('north', '山东', '潍坊', '潍坊'),
    ('north', '山东', '烟台', '烟台'),
    ('north', '新疆', '克拉玛依', '克拉玛依'),
    ('north', '河北', '石家庄', '石家庄'),
    ('north', '河南', '周口', '周口'),
    ('north', '河南', '濮阳', '濮阳'),
    ('north', '河南', '郑州', '郑州'),
    ('north', '甘肃', '兰州', '兰州'),
    ('north', '陕西', '咸阳', '咸阳'),
    ('north', '陕西', '商洛', '商洛'),
    ('north', '陕西', '宝鸡', '宝鸡'),
    ('north', '陕西', '渭南', '渭南'),
    ('north', '陕西', '西安', '西安'),
    ('south', '上海', '上海', '上海'),
    ('south', '四川', '德阳', '德阳'),
    ('south', '四川', '成都', '成都'),
    ('south', '四川', '眉山', '眉山'),
    ('south', '四川', '绵阳', '绵阳'),
    ('south', '安徽', '合肥', '合肥'),
    ('south', '广东', '广州', '广州'),
    ('south', '广东', '茂名', '茂名'),
    ('south', '广西', '南宁', '南宁'),
    ('south', '广西', '崇左', '崇左'),
    ('south', '江苏', '无锡', '无锡'),
    ('south', '江苏', '淮安', '淮安'),
    ('south', '江苏', '苏州', '苏州'),
    ('south', '江西', '上饶', '上饶'),
    ('south', '江西', '九江', '九江'),
    ('south', '江西', '南昌', '南昌'),
    ('south', '江西', '景德镇', '景德镇'),
    ('south', '浙江', '杭州', '杭州'),
    ('south', '浙江', '湖州', '湖州'),
    ('south', '湖北', '武汉', '武汉'),
    ('south', '湖北', '荆州', '荆州'),
    ('south', '湖南', '怀化', '怀化'),
    ('south', '湖南', '长沙', '长沙'),
    ('south', '重庆', '重庆', '重庆'),
)
_ALIASES = sorted(((alias, region, province, cities.split())
                  for region, province, cities, aliases in GROUPS
                  for alias in aliases.split('|')), key=lambda row: -len(row[0]))
_NORTH = '北京 天津 河北 山西 内蒙古 辽宁 吉林 黑龙江 山东 河南 陕西 甘肃 青海 宁夏 新疆'.split()
_SOUTH = '上海 浙江 江西 湖北 湖南 福建 广东 广西 海南 重庆 四川 贵州 云南 西藏'.split()
_PROVINCES = {**dict.fromkeys(_NORTH,'north'), **dict.fromkeys(_SOUTH,'south')}
_EXTRA_CITIES = '深圳 珠海 佛山 东莞 厦门 福州 泉州 南昌 南京 扬州 南通 常州 镇江 宿迁 盐城 连云港 徐州 温州 宁波 绍兴 金华 台州 嘉兴 湖州 哈尔滨 沈阳 大连 乌鲁木齐 太原 石家庄 邯郸 唐山 保定 青岛 济南 洛阳 开封 齐齐哈尔 银川 西宁 昆明 贵阳 海口 三亚 拉萨 济宁 淄博 威海 新乡 驻马店 信阳 襄阳 宜昌 鄂州 咸宁 孝感 黄冈 桂林 柳州 玉林 北海 岳阳 衡阳 湘潭 株洲 永州 赣州 九江 合肥 芜湖 蚌埠 蚌埠 阜阳 安庆 汉中 安康 榆林 延安 铜川 铜陵'.split()
_CITIES = {city for _, _, cities, _ in GROUPS for city in cities.split()} | set(_EXTRA_CITIES)
_CITY = '(?:'+'|'.join(sorted(_CITIES,key=lambda city:(-len(city),city)))+')'
_NORTHERN = re.compile(r'北方(?:人)?(?:这里|这边|这儿)?(?:.{0,3}(?:暖气|供暖|干燥)|太干|好干|过冬)|(?:来|到|在)北方.{0,7}(?:上学|读书|上大学|过冬)|北方.{0,3}(?:上学|读书|过冬)|(?:来|到)北方[了以后]?.{0,8}(?:好干|太干)')
_SOUTHERN = re.compile(r'回南天|南方(?:这里|这边|这儿)?(?:.{0,4}(?:没暖气|不供暖|潮湿|湿冷|发霉)|太潮|好潮)|(?:来|到|在)南方.{0,7}(?:上学|读书|上大学|过冬)|南方.{0,3}(?:上学|读书|过冬)')
_CITY_PATTERNS = (
    re.compile(r'(?:来|到|在|考到|考来)(?P<city>'+_CITY+r')市?(?:这边|这里|之后|以后|这儿)?(?:上学|读书|上大学|念书|念大学|读大学|读研)'),
    re.compile(r'(?:本校|我们学校|咱们学校|咱学校|学校|本校区|我们校区)(?:就在|坐落在|位于|地处|建在|设在|是在|在)(?P<city>'+_CITY+r')市?'),
    re.compile(r'(?P<city>'+_CITY+r')市?是(?:我)?唯一(?:来|去|到)过的(?:北方|南方)?城市[^。！？\n]{0,28}(?:学校|校内|宿舍|食堂)'),
    re.compile(r'(?:来|到)(?P<city>'+_CITY+r')市?(?:后|以后|之后)[^。！？\n]{0,18}(?:本校|我们学校|咱们学校|校内)'),
)
# Travel, background and comparisons are not campus location assertions.
_OTHER = re.compile(r'旅游|想去|打算|计划|考虑|准备去|暑假|寒假|老家|家乡|听说|以前|曾经|高中|网上|回老家|羡慕|朋友在|跟.+比')

def infer(name):
    for alias, region, province, cities in _ALIASES:
        if alias in (name or ''):
            return {'region':region,'province':province,'city':cities[0],'campus_cities':list(cities)}
    for province,region in _PROVINCES.items():
        if province in (name or ''):
            return {'region':region,'province':province}
    return {}

@lru_cache(maxsize=256)
def _fallback(circle):
    import registry
    with registry.connect() as con:
        row=con.execute('SELECT s.name FROM schools s JOIN tenants t ON t.school=s.id WHERE t.circle=?',(circle,)).fetchone()
    return infer(row[0]) if row else {}

def load(con,circle):
    row=con.execute("SELECT value FROM settings WHERE circle=? AND scope='school_profile'",(str(circle),)).fetchone()
    if row:
        try:
            profile=json.loads(row[0])
        except (TypeError,ValueError):
            profile={}
        if isinstance(profile,dict) and profile.get('region') in ('south','north'):
            return {k:profile[k] for k in ('region','province','city','campus_cities') if k in profile}
    return _fallback(str(circle))

def mismatch(text,geo):
    region=geo.get('region')
    if region not in ('north','south'):
        return ''
    cities=set(geo.get('campus_cities') or [])
    if geo.get('city'):cities.add(geo['city'])
    for sentence in re.split(r'[。！？!?；;\n]+',text):
        if _OTHER.search(sentence):
            continue
        if cities:
            for pattern in _CITY_PATTERNS:
                for match in pattern.finditer(sentence):
                    city=match['city']
                    if city not in cities:
                        return '通用素材地域错位：正文把就读地绑定到%s，本校校区在%s'%(city,'、'.join(sorted(cities)))
        if region=='south' and _NORTHERN.search(sentence):
            return '通用素材地域错位：正文描述北方校园生活，本校在南方'
        if region=='north' and _SOUTHERN.search(sentence):
            return '通用素材地域错位：正文描述南方校园生活，本校在北方'
    return ''

def reason(con,circle,value):
    source_type=value.get('source_type')
    if source_type in ('local_history','local_channel','local_original'):
        return ''
    source=str(value.get('source') or value.get('id') or value.get('material_source') or '')
    if source_type not in ('package','huyou') and not source.startswith('tdoc-'):
        return ''
    text=str(value.get('content') or '')
    if not (_NORTHERN.search(text) or _SOUTHERN.search(text) or any(p.search(text) for p in _CITY_PATTERNS)):
        return ''
    return mismatch(text,load(con,circle))

