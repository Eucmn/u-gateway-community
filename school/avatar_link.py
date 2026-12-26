"""公众号文章 → 头像批量导入（进待审核，不直接进池子）。

只从白名单站点抓取，避免变成 SSRF 跳板：
- 文章页只允许 https://mp.weixin.qq.com/...
- 图片只允许 https://mmbiz.qpic.cn/...
- 跟随跳转后要复核最终主机，仍在白名单里才处理
"""

def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import io, json, re, secrets, urllib.parse, urllib.request
from pathlib import Path

HOST_ARTICLE = 'mp.weixin.qq.com'
HOST_IMAGE = 'mmbiz.qpic.cn'
UA = ('Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36')
MAX_IMAGES = 200
MAX_HTML = 8 * 1024 * 1024
MAX_ONE = 8 * 1024 * 1024

# 剩下 31 张全部静默失败（用户看到的就是“导了一半”）。放到 64MB，覆盖常见推文。
MAX_TOTAL = 64 * 1024 * 1024
INC = Path((_data_home() + '/school/assets/avatars/incoming'))
IMG_RE = re.compile(r'data-src="(https://mmbiz\.qpic\.cn/[^"]+)"')


def _check(url):
    u = str(url or '').strip()
    if not u:
        raise ValueError('先粘贴文章链接')
    p = urllib.parse.urlsplit(u)
    if p.scheme != 'https':
        raise ValueError('只支持 https 开头的链接')
    if p.username or p.password or p.port not in (None, 443):
        raise ValueError('链接无效')
    if (p.hostname or '') != HOST_ARTICLE:
        raise ValueError('只支持公众号文章链接（mp.weixin.qq.com）')
    return u


def _get(url, limit, timeout, host):
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        if (urllib.parse.urlsplit(r.geturl()).hostname or '') != host:
            raise ValueError('跳转到了不允许的地址')
        data = r.read(limit + 1)
    if len(data) > limit:
        raise ValueError('内容太大')
    return data


def fetch(url):
    """抓文章里的图，返回原始字节列表（还没入库）。"""
    u = _check(url)
    html = _get(u, MAX_HTML, 20, HOST_ARTICLE).decode('utf-8', 'replace')
    links = IMG_RE.findall(html)
    if not links:
        raise ValueError('这篇文章里没找到图片')
    truncated = len(links) > MAX_IMAGES
    links = links[:MAX_IMAGES]
    blobs, failed, total = [], 0, 0
    for link in links:
        if total >= MAX_TOTAL:
            truncated = True
            break
        try:
            raw = _get(link.replace('&amp;', '&'), min(MAX_ONE, MAX_TOTAL - total), 15, HOST_IMAGE)
            blobs.append(raw)
            total += len(raw)
        except Exception:
            failed += 1
    if not blobs:
        raise ValueError('图片一张都没下载下来，稍后再试')
    return {'blobs': blobs, 'failed': failed, 'total': len(links), 'truncated': truncated}


def save(blobs, con, school, circle, now):
    """裁 200×200、压到 8KB 以内，写 incoming 并登记待审。返回 (成功, 失败)。"""
    from PIL import Image
    INC.mkdir(parents=True, exist_ok=True)
    con.execute('CREATE TABLE IF NOT EXISTS avatar_uploads('
                'id TEXT PRIMARY KEY,school TEXT,file TEXT,bytes INTEGER,created INTEGER,'
                'state TEXT,note TEXT DEFAULT "",reviewed INTEGER DEFAULT 0,code TEXT DEFAULT "")')
    ok = fail = 0
    for raw in blobs:
        try:
            im = Image.open(io.BytesIO(raw)).convert('RGB')
            w, h = im.size
            side = min(w, h)
            im = im.crop(((w - side) // 2, (h - side) // 2,
                          (w + side) // 2, (h + side) // 2)).resize((200, 200), Image.LANCZOS)
            uid = secrets.token_hex(8)
            out = INC / (uid + '.jpg')
            q = 82
            while q >= 40:
                im.save(out, 'JPEG', quality=q, optimize=True)
                if out.stat().st_size <= 8000:
                    break
                q -= 8
            con.execute('INSERT OR REPLACE INTO avatar_uploads'
                        '(id,school,file,bytes,created,state) VALUES(?,?,?,?,?,?)',
                        (uid, school, uid + '.jpg', out.stat().st_size, now, 'pending'))
            ok += 1
        except Exception:
            fail += 1
    con.execute('INSERT INTO events(circle,category,at,detail) VALUES(?,?,?,?)',
                (circle, 'configuration', now,
                 json.dumps({'action': '链接导入', 'count': ok, 'failed': fail, 'result': '待审核'},
                            ensure_ascii=False)))
    return ok, fail
