
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""总后台头像库：批量生成头像，压到 200x200 / 8KB 以内，入库。

- 出图用智谱 cogview-3-flash（后台那条 GLM 密钥，不用学校自己的额度）
- 智谱对免费模型强制打「AI生成」角标，参数关不掉，所以生成后先切掉底部
  再取中心正方形做自检，确认角标没带进来
- 只写 registry 库和 data/school/assets/avatars/pool/
"""
import io, json, os, random, secrets, sqlite3, sys, time, urllib.error, urllib.request

REG = (_data_home() + '/registry/registry.sqlite3')
POOL = (_data_home() + '/school/assets/avatars/pool')
MODEL = 'cogview-3-flash'
BASE = 'https://open.bigmodel.cn/api/paas/v4/images/generations'
SIZE = 200
MAX_BYTES = 8000


# 免费模型会反过来理解，出成街景/菜品照片。只保留一句「不要文字」，其余全用正向词。
TPL = ('纯白背景，卡通贴纸插画，%s%s，单个形象居中，粗描边，扁平上色，'
       '萌系表情包风格，方形构图，不要文字')

CATS = {
    '猫': ['橘色小猫', '灰白小猫', '黑猫', '三花猫', '戴围巾的猫', '打哈欠的猫'],
    '狗': ['柯基犬', '柴犬', '白色萨摩耶', '黑色法斗', '吐舌头的狗', '戴棒球帽的狗'],
    '兔子仓鼠': ['白色兔子', '灰兔子', '仓鼠抱瓜子', '垂耳兔', '胖仓鼠', '兔子捧胡萝卜'],
    '熊猫考拉': ['熊猫抱竹子', '熊猫趴着', '考拉抱树', '小熊猫', '熊猫打滚', '考拉眯眼笑'],
    '小鸟小鸭': ['黄色小鸭', '圆滚滚的小鸡', '蓝色小鸟', '白鸽', '戴帽子的雏鸟', '胖企鹅'],
    '奶茶甜品': ['珍珠奶茶杯', '草莓蛋糕', '甜甜圈', '冰淇淋甜筒', '布丁', '马卡龙'],
    '水果': ['西瓜片', '草莓', '橙子', '葡萄串', '菠萝', '桃子'],
    '书本文具': ['摊开的笔记本', '铅笔', '一摞书', '台灯', '橡皮和尺子', '书签'],
    '耳机音乐': ['一副头戴式耳机', '一台小唱片机', '一把木吉他', '一支话筒', '一副入耳耳机', '一个音箱'],
    '植物多肉': ['小仙人掌', '多肉盆栽', '向日葵', '绿萝', '小蘑菇', '蒲公英'],
    '云朵天空': ['白云', '彩虹', '月亮和星星', '太阳', '小雨滴', '流星'],
    '球类运动': ['篮球', '足球', '羽毛球', '乒乓球拍', '排球', '网球'],
    '简笔表情脸': ['眯眼笑的脸', '无语的脸', '戴眼镜的脸', '惊讶的脸', '委屈的脸', '比心的脸'],
    '小物': ['相机', '水杯', '雨伞', '闹钟', '钥匙扣', '信封'],
}
MOODS = ['', '微笑', '开心', '眯眼', '歪头', '比心']


def _key():
    sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'admin'))
    import platform_admin as pa
    con = sqlite3.connect(REG, timeout=20)
    try:
        row = con.execute("SELECT key_enc FROM platform_models WHERE provider='zhipu' LIMIT 1").fetchone()
    finally:
        con.close()
    if not row:
        raise ValueError('总后台没有智谱模型，先在模型管理里加一条')
    return pa._dec(row[0])


def _next_code(con):
    """取当前最大编号 +1，发一个四位编号；编号全库唯一（有唯一索引兜底）。"""
    n = 0
    for (c,) in con.execute("SELECT code FROM avatar_pool WHERE code IS NOT NULL"):
        try:
            n = max(n, int(str(c).strip()))
        except Exception:
            pass
    return '%04d' % (n + 1)


def schema(con):
    con.execute('CREATE TABLE IF NOT EXISTS avatar_pool('
                'id TEXT PRIMARY KEY,category TEXT NOT NULL,prompt TEXT NOT NULL DEFAULT \'\','
                'model TEXT NOT NULL DEFAULT \'\',file TEXT NOT NULL,width INTEGER NOT NULL,'
                'height INTEGER NOT NULL,bytes INTEGER NOT NULL,state TEXT NOT NULL DEFAULT \'ok\','
                'created INTEGER NOT NULL)')
    cols = [r[1] for r in con.execute('PRAGMA table_info(avatar_pool)')]
    if 'code' not in cols:
        con.execute('ALTER TABLE avatar_pool ADD COLUMN code TEXT')
    con.execute('CREATE INDEX IF NOT EXISTS avatar_pool_cat ON avatar_pool(category)')


def _fetch(url, timeout=90):
    import ipaddress, socket, urllib.parse
    parts = urllib.parse.urlsplit(str(url or '').strip())
    if parts.scheme.lower() != 'https' or not parts.hostname:
        raise ValueError('仅允许 HTTPS 图片地址')
    import http.client, ssl
    infos = socket.getaddrinfo(parts.hostname, parts.port or 443, type=socket.SOCK_STREAM)
    pinned_ip = None
    for info in infos:
        ip_str = info[4][0].split('%')[0]
        ip = ipaddress.ip_address(ip_str)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved or ip.is_unspecified:
            raise ValueError('图片地址不允许指向内网')
        if pinned_ip is None:
            pinned_ip = ip_str
    if not pinned_ip:
        raise ValueError('图片地址无法解析')
    class _PinnedHTTPSConn(http.client.HTTPSConnection):
        def connect(self):
            raw = socket.create_connection((pinned_ip, self.port), self.timeout, self.source_address)
            ctx = self._context if hasattr(self, '_context') and self._context else ssl.create_default_context()
            self.sock = ctx.wrap_socket(raw, server_hostname=self.host)
    class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, r):
            return self.do_open(_PinnedHTTPSConn, r)
    class _NoCrossHost(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            np = urllib.parse.urlsplit(newurl)
            if np.scheme.lower() != 'https' or (np.hostname or '').lower() != parts.hostname.lower():
                raise ValueError('禁止跨域名图片重定向')
            return super().redirect_request(req, fp, code, msg, headers, newurl)
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    opener = urllib.request.build_opener(_PinnedHTTPSHandler(), _NoCrossHost())
    chunks, total = [], 0
    with opener.open(req, timeout=timeout) as r:
        while True:
            buf = r.read(65536)
            if not buf:
                break
            total += len(buf)
            if total > 10 * 1024 * 1024:
                raise ValueError('图片响应超过 10MB 上限')
            chunks.append(buf)
    return b''.join(chunks)


def _request(prompt, key):
    body = json.dumps({'model': MODEL, 'prompt': prompt, 'size': '1024x1024'}).encode()
    req = urllib.request.Request(BASE, data=body, method='POST', headers={
        'Content-Type': 'application/json', 'Authorization': 'Bearer ' + key})
    with urllib.request.urlopen(req, timeout=120) as r:
        data = json.loads(r.read(1048576).decode('utf-8', 'replace'))
    url = ((data.get('data') or [{}])[0] or {}).get('url', '')
    if not url:
        raise ValueError('没拿到图片地址')
    return url


def _strip_watermark(im):
    """切掉底部 10%，再取中心正方形。智谱角标在右下角 y>=935/1024。"""
    from PIL import Image
    import warnings; Image.MAX_IMAGE_PIXELS = 4096 * 4096; warnings.simplefilter('error', Image.DecompressionBombWarning)
    w, h = im.size
    cut = int(h * 0.90)
    im = im.crop((0, 0, w, cut))
    w, h = im.size
    side = min(w, h)
    left = (w - side) // 2
    top = (h - side) // 2
    return im.crop((left, top, left + side, top + side))


def _clean(im):
    """只看右下角那一小块：还有灰底就判失败，宁可重生成也不让角标混进池子。"""
    small = im.convert('RGB').resize((80, 80))
    px = small.load()
    hits = 0
    for y in range(70, 80):
        for x in range(70, 80):
            r, g, b = px[x, y]
            if 205 <= r <= 250 and abs(r - g) < 5 and abs(g - b) < 5:
                hits += 1
    return hits < 8


def _save(im, path):
    from PIL import Image
    import warnings; Image.MAX_IMAGE_PIXELS = 4096 * 4096; warnings.simplefilter('error', Image.DecompressionBombWarning)
    im = im.convert('RGB')
    for quality in (88, 84, 80, 76, 72, 68, 64):
        buf = io.BytesIO()
        im.save(buf, format='JPEG', quality=quality, optimize=True, progressive=False)
        blob = buf.getvalue()
        if len(blob) <= MAX_BYTES:
            open(path, 'wb').write(blob)
            return len(blob), quality
    raise ValueError('压不到 8KB 以内')


def one(con, key, category, words, variant=0):
    from PIL import Image
    import warnings; Image.MAX_IMAGE_PIXELS = 4096 * 4096; warnings.simplefilter('error', Image.DecompressionBombWarning)
    mood = random.choice(MOODS)
    prompt = TPL % (words, ('，' + mood) if mood else '')
    url = _request(prompt, key)
    raw = _fetch(url)
    im = Image.open(io.BytesIO(raw))
    if im.mode in ('RGBA', 'LA', 'P'):
        from PIL import Image as _I
        import warnings as _w; _I.MAX_IMAGE_PIXELS = 4096 * 4096; _w.simplefilter('error', _I.DecompressionBombWarning)
        bg = _I.new('RGB', im.size, 'white')
        im = im.convert('RGBA')
        bg.paste(im, mask=im.split()[-1])
        im = bg
    else:
        im = im.convert('RGB')
    core = _strip_watermark(im)
    if not _clean(core):
        raise ValueError('角标没切干净')
    core = core.resize((SIZE, SIZE), Image.LANCZOS)
    pid = secrets.token_hex(8)
    code = _next_code(con)
    name = '%s.jpg' % code
    path = os.path.join(POOL, name)
    n, q = _save(core, path)
    con.execute('INSERT INTO avatar_pool(id,category,prompt,model,file,width,height,bytes,state,created,code)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                (pid, category, prompt, MODEL, name, SIZE, SIZE, n, 'ok', int(time.time()), code))
    return {'id': pid, 'code': code, 'file': name, 'bytes': n, 'q': q}


def run(category, count, per_word=1):
    words = CATS.get(category)
    if not words:
        raise ValueError('分类不存在')
    os.makedirs(POOL, exist_ok=True)
    key = _key()
    con = sqlite3.connect(REG, timeout=60)
    con.isolation_level = None
    schema(con)
    done, fail = [], []
    try:
        for i in range(count):
            w = words[i % len(words)]
            for attempt in range(3):
                try:
                    r = one(con, key, category, w, i)
                    done.append(r)
                    print('  ✓ %-6s %-12s %5dB q%d  %s' % (category, w, r['bytes'], r['q'], r['file']), flush=True)
                    break
                except Exception as e:
                    if attempt == 2:
                        fail.append((w, str(e)[:80]))
                        print('  ✗ %-6s %-12s %s' % (category, w, str(e)[:80]), flush=True)
                    else:
                        time.sleep(2)
    finally:
        con.close()
    return done, fail


if __name__ == '__main__':
    if len(sys.argv) >= 3 and sys.argv[1] == 'run':
        cat = sys.argv[2]
        n = int(sys.argv[3]) if len(sys.argv) > 3 else 1
        d, f = run(cat, n)
        print('完成 %d，失败 %d' % (len(d), len(f)))
    elif len(sys.argv) >= 2 and sys.argv[1] == 'cats':
        print('\n'.join('%s (%d)' % (k, len(v)) for k, v in CATS.items()))
    elif len(sys.argv) >= 2 and sys.argv[1] == 'list':
        con = sqlite3.connect(REG, timeout=20)
        schema(con)
        for r in con.execute('SELECT category,count(*),sum(bytes) FROM avatar_pool GROUP BY category'):
            print('%-8s %3d 张  %.1f KB' % (r[0], r[1], (r[2] or 0) / 1024))
        print('合计', con.execute('SELECT count(*) FROM avatar_pool').fetchone()[0])
        con.close()
    else:
        print('用法: avatar_gen.py run <分类> <张数> | cats | list')
