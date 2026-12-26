"""当地实时天气硬校验模块。

发帖前比对目标学校所在城市的当日实际天气（降雪/降水/温度区间）：
- 主源：t.weather.itboy.net（国内 CDN，按城市代码查询）
- 备源：wttr.in（按城市名查询）
- 缓存：内存 + data/school/weather_cache.json（TTL 2 小时）
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import datetime
import json
import os
import re
import threading
import time
import urllib.parse
import urllib.request

CACHE_PATH = os.environ.get('HUYOU_WEATHER_CACHE', (_data_home() + '/school/weather_cache.json'))
CACHE_TTL = 7200  # 2 小时
_LOCK = threading.Lock()
_MEM_CACHE = {}

# 中国天气网 citykey（覆盖全站高校及全国主要城市）
CITY_CODES = {
    '北京': '101010100', '上海': '101020100', '天津': '101030100', '重庆': '101040100',
    '西安': '101110101', '咸阳': '101110200', '商洛': '101110601', '宝鸡': '101110901',
    '渭南': '101110501', '延安': '101110300', '汉中': '101110801', '榆林': '101110401',
    '杭州': '101210101', '宁波': '101210401', '温州': '101210701', '嘉兴': '101210301',
    '湖州': '101210201', '绍兴': '101210501', '金华': '101210901', '台州': '101210601',
    '南京': '101190101', '苏州': '101190401', '无锡': '101190201', '常州': '101191101',
    '徐州': '101190801', '南通': '101190501', '淮安': '101190901', '淮阴': '101190901',
    '扬州': '101190601', '镇江': '101190301', '盐城': '101190701', '连云港': '101191001',
    '合肥': '101220101', '芜湖': '101220301', '蚌埠': '101220201', '安庆': '101220601',
    '南昌': '101240101', '九江': '101240201', '上饶': '101240301', '景德镇': '101240801',
    '赣州': '101240701', '宜春': '101240501', '吉安': '101240601', '抚州': '101240401',
    '武汉': '101200101', '荆州': '101200801', '宜昌': '101200901', '襄阳': '101200201',
    '黄石': '101200601', '十堰': '101201101', '孝感': '101200401', '黄冈': '101200501',
    '长沙': '101250101', '怀化': '101251201', '株洲': '101250301', '湘潭': '101250201',
    '衡阳': '101250401', '岳阳': '101251001', '常德': '101250601',
    '郑州': '101180101', '周口': '101181401', '洛阳': '101180901', '开封': '101180801',
    '新乡': '101180301', '南阳': '101180701', '商丘': '101181001', '信阳': '101180601',
    '济南': '101120101', '青岛': '101120201', '烟台': '101120501', '潍坊': '101120601',
    '威海': '101121301', '淄博': '101120301', '临沂': '101120901', '济宁': '101120701',
    '石家庄': '101090101', '保定': '101090201', '唐山': '101090501', '秦皇岛': '101091101',
    '邯郸': '101091001', '廊坊': '101090601', '沧州': '101090701',
    '成都': '101270101', '绵阳': '101270401', '德阳': '101272001', '宜宾': '101271101',
    '南充': '101270501', '泸州': '101271001', '乐山': '101271401',
    '南宁': '101300101', '桂林': '101300501', '柳州': '101300301', '崇左': '101300201',
    '广州': '101280101', '深圳': '101280601', '珠海': '101280701', '佛山': '101280800',
    '东莞': '101281601', '汕头': '101280501', '湛江': '101281001',
    '福州': '101230101', '厦门': '101230201', '泉州': '101230501',
    '兰州': '101160101', '天水': '101160901',
    '长春': '101060101', '吉林': '101060201', '沈阳': '101070101', '大连': '101070201',
    '哈尔滨': '101050101', '太原': '101100101', '呼和浩特': '101080101',
    '昆明': '101290101', '贵阳': '101260101', '海口': '101310101', '三亚': '101310201',
    '乌鲁木齐': '101130101', '克拉玛依': '101130201', '西宁': '101150101',
    '银川': '101170101', '拉萨': '101140101',
}

# 学校/圈子名 -> 城市（补齐名称中不含城市名的学校）
SCHOOL_CITY_OVERRIDES = {}

_PAST_OR_WISH = re.compile(
    r'去年|前年|以前|曾经|小时候|那年|上次|记得当年|什么时候|啥时候|盼着|希望|想看|想要|要是|如果|假如|听说.{0,4}(?:北方|东北|哈尔滨|新疆|吉林)'
)

# 极端降雪实时宣称
_SNOW_CLAIM = re.compile(
    r'下大雪|暴雪|大雪封路|鹅毛大雪|大雪纷飞|下雪了|正在下雪|刚下雪|满地积雪|大雪天|冰天雪地|堆雪人|打雪仗'
)

# 极端暴雨/大雨实时宣称
_HEAVY_RAIN_CLAIM = re.compile(
    r'下大雨|下暴雨|大暴雨|特大暴雨|暴雨倾盆|大雨倾盆|暴雨淹了|暴雨预警|下了一天雨|淋成落汤鸡'
)

# 极端低温/高温实时宣称
_FREEZE_CLAIM = re.compile(r'零下[一二三四五六七八九十0-9]|结冰了|冻成冰棍|冻死人了')
_HEAT_CLAIM = re.compile(r'高温预警|晒化了|热化了|四十度|3[89]度|40度')


def resolve_city(host):
    text = str(host or '').strip()
    if not text:
        return ''
    for key, city in SCHOOL_CITY_OVERRIDES.items():
        if key in text:
            return city
    for city in CITY_CODES:
        if city in text:
            return city
    return ''


def _load_disk_cache():
    try:
        with open(CACHE_PATH, 'r', encoding='utf-8') as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_disk_cache(data):
    try:
        tmp = CACHE_PATH + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, CACHE_PATH)
    except Exception:
        pass


def _parse_temp(s):
    m = re.search(r'-?\d+', str(s or ''))
    return int(m.group(0)) if m else None


def _fetch_itboy(city, day_str):
    code = CITY_CODES.get(city)
    if not code:
        return None
    url = f'http://t.weather.itboy.net/api/weather/city/{code}'
    req = urllib.request.Request(url, headers={'User-Agent': 'huyou-weather/1.0'})
    with urllib.request.urlopen(req, timeout=4) as r:
        data = json.loads(r.read().decode('utf-8', errors='ignore'))
    if data.get('status') != 200:
        return None
    forecasts = (data.get('data') or {}).get('forecast') or []
    today = None
    for item in forecasts:
        if item.get('ymd') == day_str:
            today = item
            break
    if today is None and forecasts:
        today = forecasts[0]
    if not today:
        return None
    wtype = str(today.get('type') or '')
    return {
        'city': city,
        'day': day_str,
        'type': wtype,
        'has_snow': ('雪' in wtype) or ('冰雹' in wtype),
        'has_rain': ('雨' in wtype) or ('雪' in wtype),
        'high_c': _parse_temp(today.get('high')),
        'low_c': _parse_temp(today.get('low')),
        'source': 'itboy',
        'fetched_at': int(time.time()),
    }


def _fetch_wttr(city, day_str):
    q = urllib.parse.quote(city)
    url = f'https://wttr.in/{q}?format=j1'
    req = urllib.request.Request(url, headers={'User-Agent': 'huyou-weather/1.0'})
    with urllib.request.urlopen(req, timeout=5) as r:
        data = json.loads(r.read().decode('utf-8', errors='ignore'))
    cur = (data.get('current_condition') or [{}])[0]
    today = (data.get('weather') or [{}])[0]
    descs = [str((d or {}).get('value') or '') for d in (cur.get('weatherDesc') or [])]
    for h in (today.get('hourly') or []):
        for d in (h.get('weatherDesc') or []):
            descs.append(str((d or {}).get('value') or ''))
    joined = ' '.join(descs).lower()
    has_snow = any(k in joined for k in ('snow', 'sleet', 'blizzard', 'ice pellets'))
    has_rain = has_snow or any(k in joined for k in ('rain', 'drizzle', 'shower', 'thunder'))
    return {
        'city': city,
        'day': day_str,
        'type': descs[0] if descs else '',
        'has_snow': has_snow,
        'has_rain': has_rain,
        'high_c': _parse_temp(today.get('maxtempC')),
        'low_c': _parse_temp(today.get('mintempC')),
        'source': 'wttr',
        'fetched_at': int(time.time()),
    }


def get_day_weather(city, now=None):
    if not city:
        return None
    ts = int(now or time.time())
    day_str = datetime.datetime.fromtimestamp(ts).strftime('%Y-%m-%d')
    key = f'{city}|{day_str}'
    now_ts = int(time.time())

    with _LOCK:
        cached = _MEM_CACHE.get(key)
        if cached and now_ts - int(cached.get('fetched_at') or 0) < CACHE_TTL:
            return cached
        disk = _load_disk_cache()
        dc = disk.get(key)
        if dc and now_ts - int(dc.get('fetched_at') or 0) < CACHE_TTL:
            _MEM_CACHE[key] = dc
            return dc

    info = None
    for fetcher in (_fetch_itboy, _fetch_wttr):
        try:
            info = fetcher(city, day_str)
            if info:
                break
        except Exception:
            continue

    if info:
        with _LOCK:
            _MEM_CACHE[key] = info
            disk = _load_disk_cache()
            # 只保留最近 200 条缓存
            disk[key] = info
            if len(disk) > 200:
                for old_k in sorted(disk, key=lambda k: disk[k].get('fetched_at', 0))[:-200]:
                    disk.pop(old_k, None)
            _save_disk_cache(disk)
    return info


def weather_reason(text, host, now=None):
    """当地实时天气硬校验：正文宣称当下极端天气但与当地当日实况不符时直接硬拦。"""
    text = str(text or '').strip()
    if not text:
        return ''

    has_snow_claim = bool(_SNOW_CLAIM.search(text))
    has_rain_claim = bool(_HEAVY_RAIN_CLAIM.search(text))
    has_freeze_claim = bool(_FREEZE_CLAIM.search(text))
    has_heat_claim = bool(_HEAT_CLAIM.search(text))

    if not (has_snow_claim or has_rain_claim or has_freeze_claim or has_heat_claim):
        return ''
    if _PAST_OR_WISH.search(text):
        return ''

    city = resolve_city(host)
    weather = get_day_weather(city, now=now) if city else None

    if has_snow_claim:
        if not weather:
            return f'当地实时天气硬校验：正文宣称降雪，但无法核实目标学校({city or host or "未知城市"})当日有降雪，禁止放行'
        if not weather.get('has_snow'):
            return f'当地实时天气不符：正文宣称降雪，但{city}当日无降雪（实况：{weather.get("type") or "无雪"}）'

    if has_rain_claim and weather and not weather.get('has_rain'):
        return f'当地实时天气不符：正文宣称大雨/暴雨，但{city}当日无降水（实况：{weather.get("type") or "无雨"}）'

    if weather:
        low_c = weather.get('low_c')
        high_c = weather.get('high_c')
        if has_freeze_claim and low_c is not None and low_c >= 8:
            return f'当地实时天气不符：正文宣称零下/结冰，但{city}当日最低温{low_c}℃'
        if has_heat_claim and high_c is not None and high_c <= 18:
            return f'当地实时天气不符：正文宣称高温酷暑，但{city}当日最高温仅{high_c}℃'

    return ''
