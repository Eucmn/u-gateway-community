"""Bounded, circle-local learning and document ingestion."""
import base64
import csv
from datetime import datetime
import hashlib
from html import unescape
from html.parser import HTMLParser
import io
import ipaddress
import json
from pathlib import Path
import re
import secrets
import socket
import subprocess
import tempfile
import time
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET
import zlib
from zipfile import ZipFile
from zoneinfo import ZoneInfo

import collector
import knowledge_numbered_qa

PILOT = __import__('os').environ.get('HUYOU_PRIMARY_SCHOOL', '')
MAX_FILE = 5 * 1024 * 1024
MAX_TEXT = 120_000
INTERVAL = 120
TZ = ZoneInfo('Asia/Shanghai')
SUFFIXES = {'.pdf', '.doc', '.docx', '.xls', '.xlsx', '.csv'}


def schema(con):
    con.execute('CREATE TABLE IF NOT EXISTS learning_state(circle TEXT PRIMARY KEY,value TEXT NOT NULL)')
    con.execute('''CREATE TABLE IF NOT EXISTS learning_sources(
        id TEXT PRIMARY KEY,circle TEXT NOT NULL,name TEXT NOT NULL,kind TEXT NOT NULL,
        ref TEXT NOT NULL,size INTEGER NOT NULL,state TEXT NOT NULL,position INTEGER DEFAULT 0,
        text TEXT DEFAULT NULL,error TEXT DEFAULT "",created INTEGER NOT NULL)''')
    con.execute('''CREATE TABLE IF NOT EXISTS learning_chunks(
        source TEXT NOT NULL, offset INTEGER NOT NULL, content BLOB NOT NULL,
        PRIMARY KEY(source,offset))''')


def state(con, circle):
    row = con.execute('SELECT value FROM learning_state WHERE circle=?',(circle,)).fetchone()
    return json.loads(row[0]) if row else {'enabled':False,'phase':'idle','pages':0,'posts':0}


def save(con, circle, value):
    con.execute('INSERT OR REPLACE INTO learning_state VALUES (?,?)',(circle,json.dumps(value)))


def handle(con, circle, body):
    schema(con)
    now = int(time.time())
    action = body.get('action','status')
    if action == 'status':
        collector.schema(con)
        sources = [dict(zip(('id','name','state','error','created','candidates','pending'),row)) for row in con.execute(
            """SELECT s.id,s.name,s.state,s.error,s.created,
              (SELECT count(*) FROM knowledge_candidates k WHERE k.circle=s.circle AND k.feed GLOB s.id||'-*'),
              (SELECT count(*) FROM knowledge_candidates k WHERE k.circle=s.circle AND k.feed GLOB s.id||'-*' AND k.state='pending')
            FROM learning_sources s WHERE s.circle=? AND s.state<>? ORDER BY s.created DESC LIMIT 50""",(circle,'uploading'))]
        return {'learning':state(con,circle),'sources':sources}
    if action == 'configure':
        value = state(con,circle)
        enabled = body.get('enabled') is True
        mode = body.get('mode') or ('history' if body.get('start') else 'new')
        if mode == 'new':
            if value.get('mode') != 'new' or enabled and not value.get('enabled'):
                activation = time.time_ns() // 1_000_000 if enabled else 0
                value = {'mode':'new','start':datetime.now(TZ).date().isoformat(),
                         'activated_at_ms':activation,'cutoff':activation//1000,'phase':'live',
                         'cursor':0,'pages':0,'posts':0}
        elif mode == 'history':
            start = str(body.get('start',''))
            try:
                cutoff = int(datetime.strptime(start,'%Y-%m-%d').replace(tzinfo=TZ).timestamp())
            except ValueError:
                raise ValueError('请选择有效的起始日期') from None
            if not 0 < cutoff <= now:
                raise ValueError('起始日期不能晚于今天')
            if value.get('mode')=='new' or value.get('start') != start:
                value = {'mode':'history','start':start,'cutoff':cutoff,'phase':'history','cursor':0,'pages':0,'posts':0}
            else:
                value['mode']='history'
        else:
            raise ValueError('请选择学习范围')
        value.update(enabled=enabled,error='',last=0)
        save(con,circle,value)
        return {'learning':value}
    if action in {'upload','link'}:
        stale = con.execute("SELECT id FROM learning_sources WHERE circle=? AND state='uploading' AND created<?",(circle,now-3600)).fetchall()
        con.executemany('DELETE FROM learning_chunks WHERE source=?',stale)
        con.executemany('DELETE FROM learning_sources WHERE id=?',stale)
        if con.execute("SELECT COUNT(*) FROM learning_sources WHERE circle=? AND state IN ('uploading','queued','learning')",(circle,)).fetchone()[0]>=10:
            raise ValueError('导入队列已满，请等待现有任务完成')
        uid = secrets.token_hex(16)
        if action == 'upload':
            name = Path(str(body.get('name',''))).name[:160]
            size = int(body.get('size',0))
            if Path(name).suffix.lower() not in SUFFIXES or not 0 < size <= MAX_FILE:
                raise ValueError('请选择 5 MB 以内的 PDF、Word 或 Excel 文件')
            ref, status = '', 'uploading'
        else:
            ref = str(body.get('url','')).strip()
            parsed = public_url(ref)
            name, size, status = parsed.hostname, 0, 'queued'
        con.execute('INSERT INTO learning_sources(id,circle,name,kind,ref,size,state,created) VALUES(?,?,?,?,?,?,?,?)',
                    (uid,circle,name,action,ref,size,status,now))
        return {'id':uid}
    if action == 'chunk':
        uid = str(body.get('id',''))
        source = con.execute('SELECT size,state,position FROM learning_sources WHERE id=? AND circle=?',(uid,circle)).fetchone()
        if not source:
            raise ValueError('上传任务不存在')
        size, status, position = source
        offset = int(body.get('offset',-1))
        data = base64.b64decode(body.get('data',''),validate=True)
        if status != 'uploading' or offset != position or not 0 < len(data) <= 9000 or position+len(data)>size:
            raise ValueError('上传进度不匹配，请重新上传')
        position += len(data)
        con.execute('INSERT INTO learning_chunks VALUES (?,?,?)',(uid,offset,data))
        con.execute('UPDATE learning_sources SET position=?,state=? WHERE id=?',(position,'queued' if position==size else 'uploading',uid))
        return {'received':position}
    raise ValueError('未知资料库操作')


def public_url(url):
    try:
        parsed = urlsplit(url)
        if (len(url)>1500 or re.search(r'[\s\\]',url) or parsed.scheme!='https' or not parsed.hostname
                or parsed.username or parsed.password or parsed.port not in (None,443)
                or not re.fullmatch(r'[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+',parsed.hostname)):
            raise ValueError()
    except ValueError:
        raise ValueError('请输入有效的公开 HTTPS 链接') from None
    return parsed


class PageText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {'script','style','noscript','template'}:
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in {'script','style','noscript','template'} and self.hidden:
            self.hidden -= 1

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.parts.append(data.strip())


def fetch_public(url,referer=None,limit=None,post=None,extra=None):
    host = public_url(url).hostname
    addresses = {item[4][0] for item in socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)}
    if not addresses or any(not ipaddress.ip_address(address).is_global or ipaddress.ip_address(address).is_multicast for address in addresses):
        raise ValueError('只允许读取公开网络上的链接')
    address = sorted(addresses,key=lambda address:(':' in address,address))[0]
    address = '['+address+']' if ':' in address else address
    with tempfile.TemporaryDirectory() as temp:
        target = str(Path(temp)/'page')
        cmd = ['curl','-q','--noproxy','*','--proto','=https','--globoff',
               '--resolve',f'{host}:443:{address}','--max-time','12','--max-filesize',str(limit or MAX_FILE),
               '--silent','--show-error']
        if referer:
            cmd += ['-H','Referer: '+referer]
        for _name,_value in (extra or {}).items():
            cmd += ['-H','%s: %s' % (_name,_value)]
        if post is not None:
            _body = Path(temp)/'body'
            _body.write_bytes(post)
            cmd += ['--data-binary','@'+str(_body)]
        cmd += ['-o',target,'-w','%{http_code} %{content_type}','--',url]
        proc = subprocess.run(cmd,capture_output=True,timeout=15)
        code,_,kind = proc.stdout.decode(errors='replace').partition(' ')
        if proc.returncode or code != '200':
            raise ValueError('链接读取失败。请使用能直接打开的公开链接，或导出文件上传')
        raw = Path(target).read_bytes()
    return raw,kind


QQ_REF = re.compile(r'/([a-z]{2,12})/(?:p/)?([A-Za-z0-9_-]{8,})/?$')
# 只有这几种能读正文；其余认出来但直接给准确提示，不去打接口。
QQ_READABLE = {'doc', 'sheet', 'aio'}
QQ_TIPS = {
    'space': '这是腾讯文档的「知识库」链接，不是文档本身。请打开要导入的那一页，导出 Word 或 PDF 后上传；如果它本身是普通在线文档，也可以复制那篇文档的独立链接。',
    'slide': '暂不支持直接导入腾讯演示文稿。请导出 PDF 后上传。',
    'form': '暂不支持直接导入腾讯收集表。如需导入结果，请导出 Excel 后上传。',
    'folder': '这是文件夹链接，不是文件。请打开具体文件后复制文档或表格链接，或导出文件后上传。',
    'pad': '这类链接暂不支持直接导入。请打开具体文件后复制普通文档或表格链接，或导出文件后上传。',
}
QQ_STYLE = re.compile(r'^(?:[0-9A-Z]{6,8}|\d{9,}|\d+\.\d+\.\d+)$')
QQ_FONT = re.compile(r'Helvetica|PingFang|Microsoft YaHei|Source Han Sans|Noto Sans|WenQuanYi|sans-serif')
QQ_CONTROL = re.compile(r'\\t[a-z]+ ?')
QQ_JUNK = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def qq_ref(url):
    """腾讯文档链接 → (类型, 文档编号, 页面编号)。认不出来返回 (None, None, '')。
    智能文档的 /aio/p/<pad>?p=<page> 里，p 是页面编号，取正文要一起带上。"""
    parts = urlsplit(url)
    match = QQ_REF.search(parts.path)
    if not match:
        return None, None, ''
    kind, ident = match.group(1), match.group(2)
    page = ''
    if kind == 'aio':
        page = (parse_qs(parts.query).get('p') or [''])[0]
    return kind, ident, page


def qq_flat(node):
    """把 initialAttributedText 里的插入串按顺序拼起来。"""
    parts = []
    def walk(item,depth=0):
        if depth > 12:
            return
        if isinstance(item,dict):
            if item.get('ty') == 'is' and isinstance(item.get('s'),str):
                parts.append(item['s'])
            for value in item.values():
                walk(value,depth+1)
        elif isinstance(item,list):
            for value in item:
                walk(value,depth+1)
    walk(node)
    return ''.join(parts)


def qq_varint(buf,index):
    shift = value = 0
    while index < len(buf):
        byte = buf[index]
        index += 1
        value |= (byte & 0x7f) << shift
        if not byte & 0x80:
            return value,index
        shift += 7
        if shift > 63:
            break
    raise ValueError()


def qq_wire(buf,depth=0,found=None):
    """不依赖 schema 的 protobuf 扫描：把能读成文字的分段按出现顺序收出来。"""
    if found is None:
        found = []
    index = 0
    while index < len(buf):
        try:
            key,index = qq_varint(buf,index)
        except ValueError:
            return found
        wire = key & 7
        if wire == 0:
            try:
                _,index = qq_varint(buf,index)
            except ValueError:
                return found
        elif wire == 1:
            index += 8
        elif wire == 5:
            index += 4
        elif wire == 2:
            try:
                size,index = qq_varint(buf,index)
            except ValueError:
                return found
            if size < 0 or index+size > len(buf):
                return found
            chunk = buf[index:index+size]
            index += size
            text = None
            if chunk:
                try:
                    text = chunk.decode('utf-8')
                except UnicodeDecodeError:
                    text = None
                if text is not None and not all(char.isprintable() or char in '\n\t' for char in text):
                    text = None
            if text is not None:
                found.append(text)
            elif depth < 10:
                qq_wire(chunk,depth+1,found)
        else:
            return found
    return found


def qq_inflate(blob):
    """表格正文是 base64 加 zlib 的 protobuf。"""
    try:
        return zlib.decompress(base64.b64decode(blob+'='*(-len(blob)%4)))
    except Exception:
        return b''


def qq_lines(raw):
    """洗掉腾讯富文本的控制符、字段指令和样式残留。"""
    kept = []
    depth = 0
    for char in raw:
        if char == '\x13':
            depth += 1
        elif char == '\x15':
            depth = depth-1 if depth else 0
        elif char == '\x14':
            depth = 0
        elif depth:
            continue
        else:
            kept.append(char)
    lines = []
    for line in re.split(r'[\r\n]',QQ_JUNK.sub('',QQ_CONTROL.sub(' ',''.join(kept)))):
        line = line.strip()
        if not line or QQ_STYLE.match(line) or QQ_FONT.search(line):
            continue
        if len(line) > 1 and line[0] < '\x7f' and (not line[0].isalnum() or line[1] >= '\u2e80'):
            line = line[1:].strip()
        if line:
            lines.append(line)
    return '\n'.join(lines)


QQ_AIO = 'https://docs.qq.com/api/smartdoc/get/publish/doc?xsrf='
QQ_AIO_PAGES = 60
QQ_AIO_SECONDS = 100


def _aio_page_text(payload):
    """从一页的返回里把文字按顺序拼出来。"""
    result = payload.get('result') or {}
    blocks = ((result.get('curPageData') or {}).get('records') or {}).get('block') or {}
    root = result.get('curPageId')
    if not blocks or not root:
        return ''
    seen = set()
    out = []

    def walk(ident):
        if ident in seen:
            return
        seen.add(ident)
        value = (blocks.get(ident) or {}).get('value') or {}
        title = (value.get('props') or {}).get('title') or []
        if isinstance(title, list):
            for seg in title:
                if isinstance(seg, list) and seg and isinstance(seg[0], str) and seg[0].strip():
                    out.append(seg[0])
        for child in value.get('children') or []:
            walk(child)

    walk(root)
    return '\n'.join(out)


def _aio_text(doc_id, page_id=''):
    """智能文档：走「已发布」接口。只有发布过的才读得到，没发布的要如实告诉圈主。"""
    base = 'https://docs.qq.com'
    referer = base + '/aio/p/' + doc_id + ('?p=' + page_id if page_id else '')
    headers = {'Referer': referer, 'Origin': base,
               'Content-Type': 'application/json', 'Accept': 'application/json'}

    def call(page):
        body = {'padId': doc_id, 'chunked': 1}
        if page:
            body['pageId'] = page
        raw, _ = fetch_public(QQ_AIO, referer=referer, limit=8 * 1024 * 1024,
                              post=json.dumps(body).encode('utf-8'), extra=headers)
        try:
            return json.loads(raw.decode('utf-8', errors='replace'))
        except ValueError:
            return {}

    first = call(page_id)
    code = first.get('retcode')
    if code in (11510, 19901):
        raise ValueError('这篇智能文档还没有发布，腾讯文档不对外提供正文。'
                         '请在腾讯文档里点「分享 → 发布到网页」后重新导入，或导出 Word、PDF 后上传。')
    if code != 0:
        raise ValueError('腾讯文档没有返回可读取的正文（返回码 %s）。请导出 Word、PDF 后上传。' % code)

    result = first.get('result') or {}
    pieces = [_aio_page_text(first)]
    pages = ((result.get('topPages') or {}).get('records') or {}).get('block') or {}
    current = result.get('curPageId')
    started = time.time()
    done = 0
    for key, item in list(pages.items())[:QQ_AIO_PAGES]:
        if time.time() - started > QQ_AIO_SECONDS:
            break
        ident = ((item or {}).get('value') or {}).get('id') or key
        if ident == current:
            continue
        try:
            payload = call(ident)
        except Exception:
            continue
        if payload.get('retcode') == 0:
            text = _aio_page_text(payload)
            if text:
                pieces.append(text)
            done += 1
    text = '\n'.join(piece for piece in pieces if piece)
    if not text:
        raise ValueError('腾讯文档没有返回可读取的正文。请导出 Word、PDF 后上传。')
    return text


def qq_doc_text(kind,doc_id,page_id=''):
    if kind in QQ_TIPS:
        raise ValueError(QQ_TIPS[kind])
    if kind == 'aio':
        return _aio_text(doc_id,page_id)
    if kind not in QQ_READABLE:
        raise ValueError('暂不支持从这个链接导入。请打开具体文档，复制普通文档或表格链接，或导出文件后上传。')
    api = 'https://docs.qq.com/dop-api/opendoc?id='+doc_id+'&normal=1&outformat=1&noEscape=1'
    raw,_ = fetch_public(api,referer='https://docs.qq.com/',limit=20*1024*1024)
    try:
        payload = json.loads(raw.decode('utf-8',errors='replace'))
    except ValueError:
        payload = {}
    variables = (payload.get('clientVars') if isinstance(payload,dict) else None) or {}
    node = (variables.get('collab_client_vars') or {}).get('initialAttributedText') or {}
    text = qq_lines(qq_flat(node))
    if not text:
        for field in ('related_sheet','workbook'):
            chunks = []
            for item in node.get('text') or []:
                if not isinstance(item,dict):
                    continue
                blob = item.get(field)
                if isinstance(blob,str) and len(blob) > 40:
                    chunks.extend(qq_wire(qq_inflate(blob)))
            text = qq_lines('\n'.join(chunks))
            if text:
                break
    if not text:
        raise ValueError('腾讯文档要求登录或当前无权查看这篇文档。请用无痕窗口确认链接能直接打开；'
                         '打不开就说明没开公开访问，请改成「获得链接的人可查看」，或导出 Word、Excel、PDF 后上传。')
    return text


def link_text(url):
    host = public_url(url).hostname
    if host == 'docs.qq.com' or host.endswith('.docs.qq.com'):
        ref,doc_id,page = qq_ref(url)
        if not ref:
            raise ValueError('没能从这个腾讯文档链接里认出文档编号，请复制文档页面上的完整地址，或导出 Word、Excel、PDF 后上传')
        return qq_doc_text(ref,doc_id,page)
    raw,kind = fetch_public(url)
    if kind.startswith('application/pdf') or raw.startswith(b'%PDF-'):
        return file_text('source.pdf',raw)
    if not kind.lower().startswith(('text/html','text/plain','application/xhtml+xml')):
        raise ValueError('链接没有返回可读网页或 PDF，请导出文件上传')
    charset = re.search(r'charset\s*=\s*([\w-]+)',kind,re.I)
    text = raw.decode(charset.group(1) if charset else 'utf-8',errors='replace')
    if kind.startswith('text/plain'):
        return text
    page = PageText()
    page.feed(text)
    return '\n'.join(page.parts)


def wiki_page(url,circle):
    raw,_=fetch_public(url)
    html=raw.decode('utf-8',errors='replace')
    match=re.search(r'<script\b[^>]*\bid="__NUXT_DATA__"[^>]*>(.*?)</script>',html,re.S)
    if not match:
        raise ValueError('百科页面未返回可读取的数据')
    data=json.loads(match[1])
    info=next((item for item in data if isinstance(item,dict) and {'menus','content','circleId'}<=item.keys()),None)
    if not info or str(data[info['circleId']])!=circle:
        raise ValueError('此百科不属于当前圈子，或无法确认所属圈子')
    payload=data[info['content']]
    content=data[payload['contentHtml']]
    title=str(data[payload['homePageTitle']]) if 'homePageTitle' in payload else '百科章节'
    path=urlsplit(url).path
    chapters={}
    if data[payload['isHomePage']] is True:
        for href in re.findall(r'<a\b[^>]*\bhref="([^"]+)"',content):
            parsed=urlsplit(unescape(href))
            ids=parse_qs(parsed.query).get('content_id',[])
            if (parsed.scheme=='https' and parsed.netloc=='baike.huyou.sohu.com'
                    and parsed.path==path and len(ids)==1 and ids[0].isdigit()):
                chapters[ids[0]]='https://baike.huyou.sohu.com'+path+'?content_id='+ids[0]
    page=PageText()
    page.feed(content)
    return '\n'.join(page.parts),title,list(chapters.items())[:40]


def office_xml(name, raw):
    with ZipFile(io.BytesIO(raw)) as archive:
        entries = archive.infolist()
        if len(entries)>1000 or sum(entry.file_size for entry in entries)>25*1024*1024:
            raise ValueError('文件解压后过大')
        def tree(member):
            data = archive.read(member)
            if b'<!DOCTYPE' in data.upper():
                raise ValueError('文件包含不支持的 XML 定义')
            return ET.fromstring(data)
        def texts(node):
            return ''.join(part.text or '' for part in node.iterfind('.//{*}t'))
        if name.endswith('.docx'):
            return '\n'.join(texts(p) for p in tree('word/document.xml').iterfind('.//{*}p'))
        strings = [texts(node) for node in tree('xl/sharedStrings.xml')] if 'xl/sharedStrings.xml' in archive.namelist() else []
        lines = []
        for member in archive.namelist():
            if not re.fullmatch(r'xl/worksheets/sheet\d+\.xml',member):
                continue
            lines.append(Path(member).stem)
            for row in tree(member).iterfind('.//{*}row'):
                cells = []
                for cell in row.iterfind('{*}c'):
                    value = cell.findtext('{*}v') or ''
                    kind = cell.get('t')
                    if kind=='s':
                        value = strings[int(value)]
                    elif kind=='inlineStr':
                        value = texts(cell)
                    cells.append(value)
                lines.append(' | '.join(cells))
        return '\n'.join(lines)


def file_text(name, raw):
    suffix = Path(name).suffix.lower()
    if suffix in {'.docx','.xlsx'}:
        return office_xml(name.lower(),raw)
    if suffix=='.csv':
        return '\n'.join(' | '.join(row) for row in csv.reader(io.StringIO(raw.decode('utf-8-sig'))))
    if suffix=='.xls':
        import xlrd
        book=xlrd.open_workbook(file_contents=raw,on_demand=True)
        return '\n'.join(sheet.name+'\n'+'\n'.join(' | '.join(map(str,sheet.row_values(i)))
                        for i in range(sheet.nrows)) for sheet in book.sheets())
    with tempfile.TemporaryDirectory() as temp:
        file=Path(temp)/('input'+suffix)
        file.write_bytes(raw)
        cmd=['pdftotext','-layout',str(file),'-'] if suffix=='.pdf' else ['antiword',str(file)]
        result=subprocess.run(cmd,capture_output=True,timeout=15,check=True)
        return result.stdout.decode('utf-8',errors='replace')


def import_step(con,circle,key):
    row=con.execute("""SELECT id,name,kind,ref,state,position,text FROM learning_sources
        WHERE circle=? AND state IN ('queued','learning') ORDER BY created,id LIMIT 1""",(circle,)).fetchone()
    if not row:
        return
    uid,name,kind,ref,status,position,text=row
    if status=='queued':
        try:
            raw=b''.join(item[0] for item in con.execute('SELECT content FROM learning_chunks WHERE source=? ORDER BY offset',(uid,)))
            if kind=='upload':
                text=file_text(name,raw)
            elif urlsplit(ref).hostname=='baike.huyou.sohu.com':
                text,title,chapters=wiki_page(ref,circle)
                if chapters:
                    now=int(time.time())
                    for i,(chapter,url) in enumerate(chapters,1):
                        if con.execute('SELECT 1 FROM learning_sources WHERE circle=? AND ref=?',(circle,url)).fetchone():
                            continue
                        con.execute('INSERT INTO learning_sources(id,circle,name,kind,ref,size,state,created) VALUES(?,?,?,?,?,?,?,?)',
                                    (secrets.token_hex(16),circle,f'百科章节 {i}',kind,url,0,'queued',now))
                    con.execute("UPDATE learning_sources SET name=?,state='expanded',text=NULL,error=? WHERE id=?",
                                (title,'已发现 '+str(len(chapters))+' 个章节，将逐个读取',uid))
                    return
            else:
                text=link_text(ref)
            text=text.strip()
            if len(text)<12:
                raise ValueError('未提取到可学习的文字。扫描版 PDF 请先做文字识别')
            if len(text)>MAX_TEXT:
                raise ValueError('正文超过 12 万字，请拆分后上传')
        except Exception as error:
            message=str(error)[:180] if isinstance(error,ValueError) else '无法解析来源，请检查文件格式、访问权限或链接'
            con.execute("UPDATE learning_sources SET state='failed',error=? WHERE id=?",(message,uid))
            con.execute('DELETE FROM learning_chunks WHERE source=?',(uid,))
            return
        con.execute("UPDATE learning_sources SET state='learning',text=?,position=0 WHERE id=?",(text,uid))
        con.execute('DELETE FROM learning_chunks WHERE source=?',(uid,))
        return
    if ref.startswith('https://baike.huyou.sohu.com/') and position==0 and knowledge_numbered_qa.enqueue(con,circle,uid,text,ref):
        con.execute("UPDATE learning_sources SET position=?,state='done',error='' WHERE id=?",(len(text),uid))
        return
    parts=[]
    end=position
    for _ in range(3):
        if end>=len(text):
            break
        fragment=text[end:end+3500]
        parts.append({'id':uid+'-'+str(end),'content':fragment,'url':ref or '上传文件 · '+name})
        end+=len(fragment)
    collector.handle(None,con,circle,{'action':'scan'},key,posts=parts)
    con.execute('UPDATE learning_sources SET position=?,state=?,error="" WHERE id=?',
                (end,'done' if end>=len(text) else 'learning',uid))


def historical_step(session,con,circle,key,value):
    cursor=value.get('cursor',0)
    response=session.core('/v8/circle/feed/list',{'circle_id':circle,'tpl':'1,2,3,4,26',
        'stpl':'1,2,3,4,7,9,11,12,13,16','count':20,'withTop':0,'score':cursor,'list_type':2,'extras':1})
    if response.get('status')!=100000:
        raise ValueError('读取本圈动态失败，请检查授权')
    data=response.get('data') or {}
    info=data.get('pageInfo') or {}
    next_cursor=int(info.get('score') or 0)
    if info.get('hasMore') and (not next_cursor or next_cursor==cursor):
        raise ValueError('狐友分页游标未推进，稍后重试')
    posts=[]
    reached=False
    for item in data.get('feedList',[]):
        f=item.get('sourceFeed') or {}
        uid=str(f.get('feedId') or '')
        if str((f.get('circle') or {}).get('circleId'))!=circle or not uid.isdigit():
            continue
        raw_stamp=int(f.get('score') or 0)
        stamp=raw_stamp//1000 if raw_stamp>10**12 else raw_stamp
        if not stamp:
            continue
        stamp_ms=raw_stamp if raw_stamp>10**12 else stamp*1000
        if (stamp_ms<value.get('activated_at_ms',0) or stamp<value['cutoff']
                or stamp<value.get('watermark',0)):
            reached=True
            continue
        value['cycle_head']=max(value.get('cycle_head',0),stamp)
        text=str(f.get('content') or '').strip()
        if text and not f.get('anonymous'):
            posts.append({'id':uid,'content':text[:3000],'url':'https://hy.sns.sohu.com/?feedDetail='+uid,'published_at':stamp})
    result=collector.handle(session,con,circle,{'action':'scan','source_kind':'circle'},key,posts=posts)
    value.update(cursor=next_cursor,pages=value['pages']+1,posts=value['posts']+result['scanned'],error='')
    if reached or not info.get('hasMore'):
        value.update(phase='live',cursor=0,watermark=value.pop('cycle_head',value.get('watermark',0)))


def tick(session,con,circle,key):
    schema(con)
    now=int(time.time())
    value=state(con,circle)
    if now-value.get('last',0)<INTERVAL:
        return
    value['last']=now
    save(con,circle,value)
    con.commit()
    for name,step,eligible in [
        ('import',lambda:import_step(con,circle,key),True),
        ('history',lambda:historical_step(session,con,circle,key,value),value.get('enabled') and session.authorized),
        ('answers',lambda:followup_step(session,con,circle,key),value.get('enabled') and session.authorized),
    ]:
        if not eligible:
            continue
        # Do not keep a read transaction across platform/model network calls.
        con.commit()
        try:
            step()
            con.commit()
        except Exception as error:
            con.rollback()
            message=str(error)[:180] if isinstance(error,ValueError) else '学习暂缓，请检查模型、账号授权和网络'
            if name=='import':
                con.execute("""UPDATE learning_sources SET error=? WHERE id=(SELECT id FROM learning_sources
                    WHERE circle=? AND state IN ('queued','learning') ORDER BY created,id LIMIT 1)""",(message,circle))
            else:
                value['error']=message
        finally:
            con.commit()
    latest=state(con,circle)
    if latest.get('last')==now and latest.get('start')==value.get('start'):
        save(con,circle,value)


def followup_step(session,con,circle,key):
    import knowledge_evidence as evidence
    evidence.schema(con)
    now=int(time.time())
    con.execute('DELETE FROM knowledge_followups WHERE circle=? AND expires<=?',(circle,now))
    rows=con.execute('SELECT feed,value FROM knowledge_followups WHERE circle=? AND next_check<=? ORDER BY next_check LIMIT 3',(circle,now)).fetchall()
    for feed,raw in rows:
        if con.execute("SELECT 1 FROM knowledge_candidates WHERE circle=? AND feed=? AND state<>'awaiting_answer'",(circle,feed)).fetchone():
            con.execute('DELETE FROM knowledge_followups WHERE circle=? AND feed=?',(circle,feed));continue
        con.commit()
        collector.handle(session,con,circle,{'action':'scan','source_kind':'circle'},key,posts=[json.loads(raw)])
        con.execute('UPDATE knowledge_followups SET next_check=? WHERE circle=? AND feed=?',(now+1800,circle,feed))
        con.commit()
