
def _data_home():
    import os
    from pathlib import Path
    return Path(os.environ.get("HUYOU_DATA_DIR", Path(__file__).resolve().parents[1] / "data")).resolve().as_posix()

import base64, hmac, html, json, os, secrets, socket, sqlite3, time
from contextlib import closing
from decimal import Decimal
from http.cookies import SimpleCookie
import trial_ledger
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import sys as _sys
_sys.dont_write_bytecode = True
_sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parents[1] / 'credit'))

import credit_pay
import pricing
import subscription_pay
from app.services import channel_billing
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from alipay.aop.api.AlipayClientConfig import AlipayClientConfig
from alipay.aop.api.DefaultAlipayClient import DefaultAlipayClient
from alipay.aop.api.domain.AlipayTradePagePayModel import AlipayTradePagePayModel
from alipay.aop.api.domain.AlipayTradeQueryModel import AlipayTradeQueryModel
from alipay.aop.api.request.AlipayTradePagePayRequest import AlipayTradePagePayRequest
from alipay.aop.api.request.AlipayTradeQueryRequest import AlipayTradeQueryRequest

ROOT=Path(__file__).resolve().parent
APP=__import__('os').environ.get('ALIPAY_APP','')
PUB=__import__('os').environ.get('ALIPAY_PUB','')
APP_PUB=__import__('os').environ.get('ALIPAY_APP_PUB','')
CALLBACK='https://portal.example.invalid/payment/alipay/verify-notify'
CREDIT_CALLBACK='https://portal.example.invalid/payment/alipay/credit-notify'
CREDIT_RETURN='https://portal.example.invalid/payment/alipay/credit-return'
SUBSCRIPTION_CALLBACK='https://portal.example.invalid/payment/alipay/subscription-notify'
SUBSCRIPTION_RETURN='https://portal.example.invalid/payment/alipay/subscription-return'
CHANNEL_CALLBACK='https://portal.example.invalid/payment/alipay/channel-notify'
CHANNEL_RETURN='https://portal.example.invalid/payment/alipay/channel-return'
CHANNEL_CREDIT_CALLBACK='https://portal.example.invalid/payment/alipay/channel-credit-notify'
CHANNEL_CREDIT_RETURN='https://portal.example.invalid/payment/alipay/channel-credit-return'
PRIVATE=(ROOT/'app-private.b64').read_text().strip()
key=serialization.load_der_private_key(base64.b64decode(PRIVATE,validate=True),password=None)
assert key.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)==base64.b64decode(APP_PUB)
verify_key=serialization.load_der_public_key(base64.b64decode(PUB))
def client():
    c=AlipayClientConfig()
    c.server_url='https://openapi.alipay.com/gateway.do'
    c.app_id=APP
    c.app_private_key=base64.b64encode(key.private_bytes(serialization.Encoding.DER,serialization.PrivateFormat.TraditionalOpenSSL,serialization.NoEncryption())).decode()
    c.alipay_public_key=PUB
    c.sign_type='RSA2'
    c.charset='utf-8'
    return DefaultAlipayClient(alipay_client_config=c)

def db():
    return sqlite3.connect(ROOT/'order.sqlite3',timeout=8)

def initialize():
    with closing(db()) as c,c:
        c.execute("create table if not exists verification(id integer primary key check(id=1), order_no text unique, trade_no text, paid_at integer, notified_at integer)")
        c.execute("insert or ignore into verification(id,order_no) values(1,?)",('vibeverify'+secrets.token_hex(12),))

def order():
    with closing(db()) as c:
        return c.execute('select order_no,trade_no,notified_at from verification where id=1').fetchone()

def page_pay(number, trial=False):
    model=AlipayTradePagePayModel()
    model.out_trade_no=number
    model.total_amount='1.00' if trial else '0.01'
    model.subject='狐友一周体验套餐' if trial else '狐友网页收款验证'
    model.product_code='FAST_INSTANT_TRADE_PAY'
    model.timeout_express='15m'
    request=AlipayTradePagePayRequest(biz_model=model)
    request.notify_url=CALLBACK
    if trial:
        request.return_url='https://portal.example.invalid/payment/alipay/return'
    return client().page_execute(request,http_method='GET' if trial else 'POST')

def page_pay_credit(number, amount_fen, subject):
    model=AlipayTradePagePayModel()
    model.out_trade_no=number
    model.total_amount='%d.%02d'%(amount_fen//100,amount_fen%100)
    model.subject=subject
    model.product_code='FAST_INSTANT_TRADE_PAY'
    model.timeout_express='15m'
    request=AlipayTradePagePayRequest(biz_model=model)
    request.notify_url=CREDIT_CALLBACK
    request.return_url=CREDIT_RETURN
    # 前端要用 location.assign 直接跳，必须拿 URL 而不是 POST 表单
    return client().page_execute(request,http_method='GET')


def page_pay_subscription(number, amount_fen, subject):
    model=AlipayTradePagePayModel()
    model.out_trade_no=number
    model.total_amount='%d.%02d'%(amount_fen//100,amount_fen%100)
    model.subject=subject
    model.product_code='FAST_INSTANT_TRADE_PAY'
    model.timeout_express='15m'
    request=AlipayTradePagePayRequest(biz_model=model)
    request.notify_url=SUBSCRIPTION_CALLBACK
    request.return_url=SUBSCRIPTION_RETURN
    return client().page_execute(request,http_method='GET')


def channel_key():
    for path in ((_data_home() + '/channel-registry/internal.key'),
                 'data/pay/alipay.key'):
        try:
            return open(path, encoding='utf-8').read().strip()
        except OSError:
            continue
    return ''




def page_pay_channel_credit(order_id, amount_fen=None, subject=None):
    info=channel_billing.credit_order_status(order_id)
    if not info or info.get('status')!='pending':
        raise ValueError('频道模型额度订单不存在或已处理')
    fen=int(info['amount_fen'])
    model=AlipayTradePagePayModel()
    model.out_trade_no=order_id
    model.total_amount='%d.%02d'%(fen//100,fen%100)
    model.subject=str(subject or '频道模型额度')[:60]
    model.product_code='FAST_INSTANT_TRADE_PAY'
    model.timeout_express='15m'
    request=AlipayTradePagePayRequest(biz_model=model)
    request.notify_url=CHANNEL_CREDIT_CALLBACK
    request.return_url=CHANNEL_CREDIT_RETURN+'?order='+order_id
    return client().page_execute(request,http_method='GET')


def _channel_credit_paid_fen(trade, info):
    if (not trade or trade.get('trade_status') not in ('TRADE_SUCCESS','TRADE_FINISHED')
            or not trade.get('trade_no')):
        return None
    expected=Decimal(info['amount_fen'])/100
    if Decimal(str(trade.get('total_amount')))!=expected:
        return None
    return int(info['amount_fen'])


def query_channel_credit_status(order_id):
    info=channel_billing.credit_order_status(order_id)
    if not info:
        return None
    if info.get('status')=='pending':
        try:
            trade=query_trade_credit(order_id)
            fen=_channel_credit_paid_fen(trade,info)
            if fen is not None:
                channel_billing.credit_settle(order_id,str(trade['trade_no']),fen)
                info=channel_billing.credit_order_status(order_id)
        except Exception:
            pass
    return info


def settle_channel_credit_notice(form):
    if (form.get('app_id')!=APP or form.get('sign_type')!='RSA2'
            or form.get('trade_status') not in ('TRADE_SUCCESS','TRADE_FINISHED')
            or not form.get('trade_no') or not form.get('out_trade_no')):
        return False
    msg='&'.join(f'{k}={v}' for k,v in sorted(form.items()) if k not in ('sign','sign_type') and v)
    try:
        verify_key.verify(base64.b64decode(form.get('sign',''),validate=True),
                          msg.encode(),padding.PKCS1v15(),hashes.SHA256())
        order=form['out_trade_no']
        info=channel_billing.credit_order_status(order)
        if not info or Decimal(form['total_amount'])!=Decimal(info['amount_fen'])/100:
            return False
        if info.get('status')=='paid':
            return info.get('trade_id')==form['trade_no']
        trade=query_trade_credit(order)
        fen=_channel_credit_paid_fen(trade,info)
        if fen is None or trade['trade_no']!=form['trade_no']:
            return False
        channel_billing.credit_settle(order,str(trade['trade_no']),fen)
        return True
    except Exception:
        return False


def page_pay_channel(order_id):
    info=channel_billing.order_status(order_id)
    if not info or info.get('status')!='pending':
        raise ValueError('频道订单不存在或已处理')
    model=AlipayTradePagePayModel()
    model.out_trade_no=order_id
    model.total_amount='%d.%02d'%(int(info['amount_fen'])//100,int(info['amount_fen'])%100)
    model.subject=str(info.get('subject') or '频道工具')[:60]
    model.product_code='FAST_INSTANT_TRADE_PAY'
    model.timeout_express='15m'
    request=AlipayTradePagePayRequest(biz_model=model)
    request.notify_url=CHANNEL_CALLBACK
    request.return_url=CHANNEL_RETURN+'?order='+order_id
    return client().page_execute(request,http_method='GET')


def query_channel_status(order_id):
    info=channel_billing.order_status(order_id)
    if not info:
        return None
    if info.get('status')=='pending':
        try:
            trade=query_trade_credit(order_id)
            if trade and trade.get('trade_status') in ('TRADE_SUCCESS','TRADE_FINISHED'):
                fen=int(round(float(trade.get('total_amount'))*100))
                channel_billing.settle(order_id,str(trade.get('trade_no') or ''),fen)
                info=channel_billing.order_status(order_id)
        except Exception:
            pass
    if info.get('status')=='paid':
        try:
            channel_billing.deliver_order_gift(order_id)
        except Exception as exc:
            print('[channel-order-gift] retry failed:', type(exc).__name__, flush=True)
    return info


def settle_channel_notice(form):
    if form.get('app_id')!=APP or form.get('sign_type')!='RSA2':
        return False
    if form.get('trade_status') not in ('TRADE_SUCCESS','TRADE_FINISHED'):
        return False
    sign=form.get('sign') or ''
    if not sign:
        return False
    msg='&'.join('%s=%s'%(k,v) for k,v in sorted(form.items()) if k not in ('sign','sign_type') and v)
    try:
        verify_key.verify(base64.b64decode(sign,validate=True),msg.encode(),padding.PKCS1v15(),hashes.SHA256())
    except Exception:
        return False
    order=form.get('out_trade_no') or ''
    info=channel_billing.order_status(order)
    if not info or info.get('status') not in ('pending','paid'):
        return False
    if info.get('status')=='paid':
        try:
            channel_billing.deliver_order_gift(order)
        except Exception as exc:
            print('[channel-order-gift] retry failed:', type(exc).__name__, flush=True)
            return False
        return True
    try:
        trade=query_trade_credit(order)
    except Exception:
        return False
    if not trade:
        return False
    try:
        if Decimal(str(trade.get('total_amount')))!=Decimal(str(form.get('total_amount') or '0')):
            return False
        fen=int(round(float(trade.get('total_amount'))*100))
        result=channel_billing.settle(order,str(trade.get('trade_no') or ''),fen)
    except Exception:
        return False
    return result.get('state') in ('paid','duplicate','conflict_paid')


def settle_subscription_notice(form):
    """年费订单的异步通知：验签 → 查单 → 入账。只认查单结果。"""
    if form.get('app_id')!=APP or form.get('sign_type')!='RSA2':
        return False
    if form.get('trade_status') not in ('TRADE_SUCCESS','TRADE_FINISHED'):
        return False
    sign=form.get('sign') or ''
    if not sign:
        return False
    msg='&'.join('%s=%s'%(k,v) for k,v in sorted(form.items()) if k not in ('sign','sign_type') and v)
    try:
        verify_key.verify(base64.b64decode(sign,validate=True),msg.encode(),padding.PKCS1v15(),hashes.SHA256())
    except Exception:
        return False
    order=form.get('out_trade_no') or ''
    if not order:
        return False
    with closing(registry()) as c:
        if not subscription_pay.status(c,order):
            return False
    try:
        trade=query_trade_credit(order)
    except Exception:
        return False
    if not trade:
        return False
    try:
        if Decimal(str(trade.get('total_amount')))!=Decimal(str(form.get('total_amount') or '0')):
            return False
        fen=int(round(float(trade.get('total_amount'))*100))
    except Exception:
        return False
    with closing(registry()) as c:
        try:
            result=subscription_pay.settle(c,order,str(trade.get('trade_no') or ''),fen)
        except ValueError:
            return False
    return result.get('state') in ('paid','duplicate','conflict_paid')


def query_trade_credit(order_id):
    model=AlipayTradeQueryModel()
    model.out_trade_no=order_id
    response=json.loads(client().execute(AlipayTradeQueryRequest(biz_model=model)))
    trade=response.get('alipay_trade_query_response',response)
    if not isinstance(trade,dict) or trade.get('code')!='10000':
        return {}
    if trade.get('out_trade_no')!=order_id:
        raise ValueError('商户订单号不一致')
    return trade


def settle_credit_notice(form):
    """额度订单的异步通知：验签 → 查单 → 入账。只认查单结果。"""
    if form.get('app_id')!=APP or form.get('sign_type')!='RSA2':
        return False
    if form.get('trade_status') not in ('TRADE_SUCCESS','TRADE_FINISHED'):
        return False
    sign=form.get('sign') or ''
    if not sign:
        return False
    msg='&'.join('%s=%s'%(k,v) for k,v in sorted(form.items()) if k not in ('sign','sign_type') and v)
    try:
        verify_key.verify(base64.b64decode(sign,validate=True),msg.encode(),padding.PKCS1v15(),hashes.SHA256())
    except Exception:
        return False
    order=form.get('out_trade_no') or ''
    if not order:
        return False
    with closing(credit_pay.conn()) as c:
        if not credit_pay.status(c,order):
            return False
    try:
        trade=query_trade_credit(order)
    except Exception:
        return False
    if not trade:
        return False
    try:
        if Decimal(str(trade.get('total_amount')))!=Decimal(str(form.get('total_amount') or '0')):
            return False
        fen=int(round(float(trade.get('total_amount'))*100))
    except Exception:
        return False
    with closing(credit_pay.conn()) as c:
        try:
            result=credit_pay.settle(c,order,str(trade.get('trade_no') or ''),fen)
        except ValueError:
            return False
    return bool(result.get('ok'))


def verify_trade(number, expected=None, trial=False):
    model=AlipayTradeQueryModel()
    model.out_trade_no=number
    response=json.loads(client().execute(AlipayTradeQueryRequest(biz_model=model)))
    trade=response.get('alipay_trade_query_response',response)
    if trade.get('code')!='10000' or trade.get('trade_status') not in ('TRADE_SUCCESS','TRADE_FINISHED'):
        return False
    ref=trade.get('trade_no')
    if not ref or (expected and ref!=expected) or trade.get('out_trade_no')!=number or Decimal(str(trade.get('total_amount')))!=(Decimal('1.00') if trial else Decimal('0.01')):
        return False
    if trial:
        with closing(registry()) as c:
            trial_ledger.settle(c,number,ref,100,int(time.time()))
        return True
    with closing(db()) as c,c:
        updated=c.execute("update verification set trade_no=?,paid_at=coalesce(paid_at,?),notified_at=case when ? then coalesce(notified_at,?) else notified_at end where order_no=? and (trade_no is null or trade_no=?)",
            (ref,int(time.time()),bool(expected),int(time.time()),number,ref))
        return updated.rowcount==1

def registry():
    return sqlite3.connect((_data_home() + '/registry/registry.sqlite3'),timeout=8)

def trial_owner(con, cookies, school):
    parsed=SimpleCookie()
    parsed.load(cookies)
    if 'school_session' not in parsed:
        return False
    row=con.execute("""SELECT COALESCE(o.owner_school,s.school) FROM school_sessions s
        LEFT JOIN school_session_owners o ON o.sid=s.sid
        WHERE s.sid=? AND s.expires>?""",(parsed['school_session'].value,int(time.time()))).fetchone()
    if not row or not con.execute('SELECT 1 FROM school_accounts WHERE school=?',(row[0],)).fetchone():
        return False
    return school==row[0] or bool(con.execute(
        'SELECT 1 FROM school_memberships WHERE school=? AND owner_school=?',(school,row[0])).fetchone())

def support_check(con, school, circles):
    if not circles or len(circles) > 20 or len(set(circles)) != len(circles):
        raise ValueError('请选择要核验的圈子')
    owner = subscription_pay.owner_of(con, school)
    for circle in circles:
        row = con.execute(
            "SELECT s.name, coalesce(f.status,'') FROM schools s "
            "LEFT JOIN circle_support f ON f.school=s.id WHERE s.id=? AND s.archived=0 "
            "AND (s.id=? OR s.id IN (SELECT school FROM school_memberships WHERE owner_school=?))",
            (circle, owner, owner)).fetchone()
        if not row:
            raise ValueError('圈子不属于当前账号')
        if row[1] == 'revoked':
            return {'state': 'ineligible', 'error': row[0]+'当前不符合无收益扶持条件'}
    for circle in circles:
        try:
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(22)
                client.connect(__import__('os').environ.get('HUYOU_SUPPORT_SOCKET','data/support.sock'))
                client.sendall(circle.encode('ascii') + b'\n')
                with client.makefile('rb') as result:
                    check = json.loads(result.readline(2048))
        except (OSError, ValueError):
            check = {'state': 'unavailable'}
        state = check.get('state')
        print(json.dumps({'event':'support_score_check','school':circle,'state':state,
                          'days':check.get('days',[])}, ensure_ascii=False), flush=True)
        if state != 'eligible':
            name = con.execute('SELECT name FROM schools WHERE id=?', (circle,)).fetchone()[0]
            if state == 'ineligible':
                return {'state':state, 'error':name+'近三天质量分均达到 50，当前不符合无收益扶持条件'}
            return {'state':'unavailable','error':name+'暂时无法核验，请联系圈主或超级管理员'}
    return {'state':'eligible'}


def verify_notice(form):
    number=form.get('out_trade_no','')
    if form.get('app_id')!=APP or not form.get('trade_no') or form.get('trade_status') not in ('TRADE_SUCCESS','TRADE_FINISHED') or form.get('sign_type')!='RSA2':
        return False
    msg='&'.join(f'{k}={v}' for k,v in sorted(form.items()) if k not in ('sign','sign_type') and v)
    verify_key.verify(base64.b64decode(form['sign'],validate=True),msg.encode(),padding.PKCS1v15(),hashes.SHA256())
    trial=number.startswith('vibetrial')
    if trial:
        with closing(registry()) as c:
            if not c.execute('SELECT 1 FROM huyou_trial_live WHERE order_no=?',(number,)).fetchone():
                return False
    elif number!=order()[0]:
        return False
    return (Decimal(form['total_amount'])==(Decimal('1.00') if trial else Decimal('0.01'))
            and verify_trade(number,form['trade_no'],trial))

class Handler(BaseHTTPRequestHandler):
    def send(self,code,data,ctype='text/html; charset=utf-8'):
        body=data.encode()
        self.send_response(code)
        self.send_header('Content-Type',ctype)
        self.send_header('Cache-Control','no-store')
        self.send_header('Content-Length',str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        target=urlsplit(self.path).path
        if target=='/payment/alipay/credit-status':
            query=parse_qs(urlsplit(self.path).query)
            order_id=(query.get('order') or [''])[0]
            with closing(credit_pay.conn()) as c:
                info=credit_pay.status(c,order_id)
            if not info:
                return self.send(404,json.dumps({'error':'订单不存在'}),'application/json')
            if info['state']=='pending':
                # 回调没到时主动查一次单，查到就入账（幂等）
                try:
                    trade=query_trade_credit(order_id)
                    if trade and trade.get('trade_status') in ('TRADE_SUCCESS','TRADE_FINISHED'):
                        fen=int(round(float(trade.get('total_amount'))*100))
                        with closing(credit_pay.conn()) as c:
                            credit_pay.settle(c,order_id,str(trade.get('trade_no') or ''),fen)
                        with closing(credit_pay.conn()) as c:
                            info=credit_pay.status(c,order_id)
                except Exception:
                    pass
            return self.send(200,json.dumps(info),'application/json')
        if target=='/payment/alipay/subscription-status':
            query=parse_qs(urlsplit(self.path).query)
            order_id=(query.get('order') or [''])[0]
            with closing(registry()) as c:
                info=subscription_pay.status(c,order_id)
            if not info:
                return self.send(404,json.dumps({'error':'订单不存在'}),'application/json')
            if info['state']=='pending':
                # 回调没到时主动查一次单，查到就入账（幂等）
                try:
                    trade=query_trade_credit(order_id)
                    if trade and trade.get('trade_status') in ('TRADE_SUCCESS','TRADE_FINISHED'):
                        fen=int(round(float(trade.get('total_amount'))*100))
                        with closing(registry()) as c:
                            subscription_pay.settle(c,order_id,str(trade.get('trade_no') or ''),fen)
                        with closing(registry()) as c:
                            info=subscription_pay.status(c,order_id)
                except Exception:
                    pass
            return self.send(200,json.dumps(info),'application/json')
        if target=='/payment/alipay/channel-credit-status':
            query=parse_qs(urlsplit(self.path).query)
            order_id=(query.get('order') or [''])[0]
            info=query_channel_credit_status(order_id)
            return self.send(200 if info else 404,json.dumps(info or {'error':'订单不存在'},ensure_ascii=False),'application/json')
        if target=='/payment/alipay/channel-credit-return':
            query=parse_qs(urlsplit(self.path).query)
            order_id=(query.get('order') or [''])[0]
            info=query_channel_credit_status(order_id) or {}
            paid=info.get('status')=='paid'
            return self.send(200,f'<!doctype html><meta charset=utf-8><title>支付结果</title><body style="font-family:system-ui;padding:36px;text-align:center"><h3>{"支付成功，额度已到账" if paid else "支付处理中"}</h3><p>您可以关闭此页面返回频道后台查看最新余额。</p></body>','text/html; charset=utf-8')
        if target=='/payment/alipay/channel-status':
            query=parse_qs(urlsplit(self.path).query)
            order_id=(query.get('order') or [''])[0]
            info=query_channel_status(order_id)
            if not info:
                return self.send(404,json.dumps({'error':'订单不存在'}),'application/json')
            return self.send(200,json.dumps(info,ensure_ascii=False),'application/json')
        if target=='/payment/alipay/channel-return':
            query=parse_qs(urlsplit(self.path).query)
            order_id=(query.get('order') or [''])[0]
            info=query_channel_status(order_id) or {}
            state=str(info.get('status') or 'pending')
            text=('支付成功，频道工具已生效。' if state=='paid'
                  else '支付结果正在确认，请稍后刷新频道后台。')
            page=('<!doctype html><meta charset="utf-8"><title>频道工具支付结果</title>'
                  '<style>body{margin:0;min-height:100vh;display:grid;place-items:center;'
                  'background:#f5f7fb;color:#1D1F23;font:15px/1.7 system-ui,"Microsoft YaHei",sans-serif}'
                  '.box{width:min(420px,92vw);background:#fff;border:1px solid #E3E8F0;border-radius:14px;'
                  'padding:28px;text-align:center}h1{font-size:19px;margin:0 0 10px}'
                  'a{display:inline-block;margin-top:16px;padding:8px 16px;border-radius:8px;'
                  'background:#2E6CF6;color:#fff;text-decoration:none;font-size:13px}</style>'
                  '<div class="box"><h1>频道工具</h1><p>'+html.escape(text)+'</p>'
                  '<a href="https://portal.example.invalid/">返回 U 门户</a></div>')
            return self.send(200,page)
        if self.headers.get('X-Vibepay-Callback') or target not in ('/','/pay','/check'):
            return self.send(404,'Not found')
        number, paid, notified=order()
        if target=='/pay' and not paid:
            try:return self.send(200,page_pay(number))
            except Exception:return self.send(502,'支付宝付款表单生成失败')
        if target=='/check' and not paid:
            try:verify_trade(number)
            except Exception:return self.send(502,'支付宝查单失败，请稍后再试')
            number,paid,notified=order()
        status='支付宝交易号 '+html.escape(paid) if paid else '尚未确认付款'
        self.send(200,'<!doctype html><meta charset="utf-8"><title>狐友小额验证</title><h1>狐友支付宝线上验证</h1><p>测试金额 ¥0.01（真实付款）</p><p>'+status+'</p><p>HTTPS 回调：'+('已验证' if notified else '待收到通知')+'</p>'+('' if paid else '<a href="/pay">打开支付宝付款</a>　')+'<a href="/check">查询付款结果</a>')

    def do_POST(self):
        if self.path=='/payment/alipay/subscription':
            if self.headers.get('X-Vibepay-Subscription')!='1' or self.headers.get('Origin')!='https://portal.example.invalid':
                return self.send(403,'{}','application/json')
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=2000:raise ValueError('请求无效')
                body=json.loads(self.rfile.read(size))
                school=str(body.get('school') or '')
                circles=[str(c) for c in (body.get('circles') or [])]
                years=int(body.get('years') or 1)
                plan=str(body.get('plan') or 'year')
                if body.get('test'):
                    return self.send(403,json.dumps({'error':'生产环境不支持测试单'}),'application/json')
                test=False
                with closing(registry()) as c:
                    if not trial_owner(c,self.headers.get('Cookie',''),school):
                        return self.send(403,json.dumps({'error':'没有该圈子的购买权限'}),'application/json')
                    if body.get('action') == 'support_check':
                        return self.send(200,json.dumps(support_check(c,school,circles)),'application/json')
                    if plan in ('trial_year','trial_early'):
                        return self.send(400,json.dumps({'error':'体验期特价年付已取消，请选择正常年付或其他套餐'}),'application/json')
                    quote=pricing.quote(plan,len(circles),years)
                    if quote.get('support'):
                        check=support_check(c,school,circles)
                        if check['state'] != 'eligible':
                            return self.send(400,json.dumps(check),'application/json')
                    amount=quote['total_fen']
                    if int(body.get('amount_fen') or 0)!=amount:
                        return self.send(400,json.dumps({'error':'金额已变化，请刷新后重新下单',
                                                         'total_fen':amount}),'application/json')
                    info=subscription_pay.create(c,school,circles,years,plan,test=False,
                                                 amount_fen=body.get('amount_fen'))
                    _names=[r[0] for r in c.execute(
                        'SELECT name FROM schools WHERE id IN (%s)'%','.join('?'*len(circles)),
                        tuple(circles)).fetchall() if r and r[0]]
                _cname=_names[0] if len(_names)==1 else (f'{_names[0]}等{len(circles)}圈' if _names else f'{len(circles)}个圈子')
                _sub_title=(f'狐友{quote["label"]}测试单-{_cname}' if test else f'狐友{quote["label"]}-{_cname}')[:60]
                url=page_pay_subscription(info['order'],info['amount_fen'],_sub_title)
                if urlsplit(url).netloc!='openapi.alipay.com':
                    raise RuntimeError('支付宝网关不匹配')
                return self.send(200,json.dumps({'url':url,'order':info['order'],
                                                 'amount_fen':info['amount_fen'],
                                                 'years':info['years'],'plan':info['plan'],
                                                 'days':info['days'],'credit_fen':info['credit_fen'],
                                                 'support':info['support'],'units':info['units'],
                                                 'test':info['test']}),'application/json')
            except ValueError as exc:
                return self.send(400,json.dumps({'error':str(exc)}),'application/json')
            except Exception:
                return self.send(502,json.dumps({'error':'支付宝暂不可用，请稍后重试'}),'application/json')
        if self.path=='/payment/alipay/credit':
            if self.headers.get('X-Vibepay-Credit')!='1' or self.headers.get('Origin')!='https://portal.example.invalid':
                return self.send(403,'{}','application/json')
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=1000:raise ValueError('请求无效')
                body=json.loads(self.rfile.read(size))
                school=str(body.get('school') or '')
                trial=bool(body.get('trial'))
                amount_fen=int(body.get('amount_fen') or 0)
                with closing(registry()) as c:
                    if not trial_owner(c,self.headers.get('Cookie',''),school):
                        return self.send(403,json.dumps({'error':'没有该圈子的购买权限'}),'application/json')
                with closing(credit_pay.conn()) as cc:
                    info=credit_pay.create(cc,school,amount_fen,trial=trial)
                url=page_pay_credit(info['order'],info['amount_fen'],info['subject'])
                if urlsplit(url).netloc!='openapi.alipay.com':
                    raise RuntimeError('支付宝网关不匹配')
                return self.send(200,json.dumps({'url':url,'order':info['order'],
                                                 'credit':info['credit'],'trial':info['trial']}),'application/json')
            except ValueError as exc:
                return self.send(400,json.dumps({'error':str(exc)}),'application/json')
            except Exception:
                return self.send(502,json.dumps({'error':'支付宝暂不可用，请稍后重试'}),'application/json')
        if self.path=='/payment/alipay/trial':
            if self.headers.get('X-Vibepay-Trial')!='1' or self.headers.get('Origin')!='https://portal.example.invalid':
                return self.send(403,'{}','application/json')
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=1000:raise ValueError('请求无效')
                school=str(json.loads(self.rfile.read(size)).get('school',''))
                with closing(registry()) as c:
                    if not trial_owner(c,self.headers.get('Cookie',''),school):
                        return self.send(403,json.dumps({'error':'没有该圈子的购买权限'}),'application/json')
                    number=trial_ledger.create(c,school,int(time.time()))
                url=page_pay(number,trial=True)
                if urlsplit(url).netloc!='openapi.alipay.com':
                    raise RuntimeError('支付宝网关不匹配')
                return self.send(200,json.dumps({'url':url}),'application/json')
            except ValueError as exc:
                return self.send(400,json.dumps({'error':str(exc)}),'application/json')
            except Exception:
                return self.send(502,json.dumps({'error':'支付宝暂不可用，请稍后重试'}),'application/json')
        if self.path=='/payment/alipay/subscription-notify':
            if self.headers.get('X-Vibepay-Callback')!='1':
                return self.send(404,'Not found')
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=16384:return self.send(400,'failure','text/plain')
                fields=parse_qs(self.rfile.read(size).decode(),max_num_fields=80)
                if any(len(values)!=1 for values in fields.values()):return self.send(400,'failure','text/plain')
                accepted=settle_subscription_notice({k:v[0] for k,v in fields.items()})
            except Exception:
                accepted=False
            return self.send(200,'success' if accepted else 'failure','text/plain')
        if self.path=='/payment/alipay/credit-notify':
            if self.headers.get('X-Vibepay-Callback')!='1':
                return self.send(404,'Not found')
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=16384:return self.send(400,'failure','text/plain')
                fields=parse_qs(self.rfile.read(size).decode(),max_num_fields=80)
                if any(len(values)!=1 for values in fields.values()):return self.send(400,'failure','text/plain')
                accepted=settle_credit_notice({k:v[0] for k,v in fields.items()})
            except Exception:
                accepted=False
            return self.send(200,'success' if accepted else 'failure','text/plain')
        if self.path=='/payment/alipay/channel-credit':
            if self.headers.get('X-Vibepay-Channel')!='1':
                return self.send(404,'Not found')
            try:
                key=channel_key()
                got=self.headers.get('X-Internal-Key','')
                if not key or not got or not hmac.compare_digest(key,got):
                    return self.send(403,'{}','application/json')
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=1000:raise ValueError('请求无效')
                body=json.loads(self.rfile.read(size))
                order=str(body.get('order_id') or '')
                url=page_pay_channel_credit(order,body.get('amount_fen'),body.get('subject'))
                if urlsplit(url).netloc!='openapi.alipay.com':
                    raise RuntimeError('支付宝网关不匹配')
                return self.send(200,json.dumps({'url':url,'order':order}),'application/json')
            except ValueError as exc:
                return self.send(400,json.dumps({'error':str(exc)},ensure_ascii=False),'application/json')
            except Exception:
                return self.send(502,json.dumps({'error':'支付网关暂不可用'},ensure_ascii=False),'application/json')
        if self.path=='/payment/alipay/channel-credit-notify':
            size=int(self.headers.get('Content-Length','0'))
            raw=self.rfile.read(min(size,16384)).decode('utf-8','ignore')
            fields=parse_qs(raw,keep_blank_values=True)
            accepted=all(len(v)==1 for v in fields.values()) and settle_channel_credit_notice({k:v[0] for k,v in fields.items()})
            return self.send(200,'success' if accepted else 'failure','text/plain')
        if self.path=='/payment/alipay/channel':
            if self.headers.get('X-Vibepay-Channel')!='1':
                return self.send(404,'Not found')
            try:
                key=channel_key()
                got=self.headers.get('X-Internal-Key','')
                if not key or not got or not hmac.compare_digest(key,got):
                    return self.send(403,'{}','application/json')
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=1000:raise ValueError('请求无效')
                body=json.loads(self.rfile.read(size))
                order=str(body.get('order_id') or '')
                url=page_pay_channel(order)
                if urlsplit(url).netloc!='openapi.alipay.com':
                    raise RuntimeError('支付宝网关不匹配')
                return self.send(200,json.dumps({'url':url,'order':order}),'application/json')
            except ValueError as exc:
                return self.send(400,json.dumps({'error':str(exc)},ensure_ascii=False),'application/json')
            except Exception:
                return self.send(502,json.dumps({'error':'支付宝暂不可用，请稍后重试'},ensure_ascii=False),'application/json')
        if self.path=='/payment/alipay/channel-notify':
            if self.headers.get('X-Vibepay-Callback')!='1':
                return self.send(404,'Not found')
            try:
                size=int(self.headers.get('Content-Length','0'))
                if not 0<size<=16384:return self.send(400,'failure','text/plain')
                fields=parse_qs(self.rfile.read(size).decode(),max_num_fields=80)
                if any(len(values)!=1 for values in fields.values()):return self.send(400,'failure','text/plain')
                accepted=settle_channel_notice({k:v[0] for k,v in fields.items()})
            except Exception:
                accepted=False
            return self.send(200,'success' if accepted else 'failure','text/plain')
        if self.path!='/payment/alipay/verify-notify' or self.headers.get('X-Vibepay-Callback')!='1':
            return self.send(404,'Not found')
        try:
            size=int(self.headers.get('Content-Length','0'))
            if not 0<size<=16384:return self.send(400,'failure','text/plain')
            fields=parse_qs(self.rfile.read(size).decode(),max_num_fields=80)
            if any(len(values)!=1 for values in fields.values()):return self.send(400,'failure','text/plain')
            accepted=verify_notice({k:v[0] for k,v in fields.items()})
        except Exception:
            accepted=False
        self.send(200,'success' if accepted else 'failure','text/plain')

    def log_message(self,*args):
        pass

if __name__=='__main__':
    os.umask(0o077)
    initialize()
    with closing(registry()) as c,c:
        trial_ledger.initialize(c)
    ThreadingHTTPServer(('127.0.0.1',8789),Handler).serve_forever()
