"""One-yuan experience order ledger, kept in the school registry."""
import secrets
from datetime import datetime,timedelta
from zoneinfo import ZoneInfo
ZONE=ZoneInfo('Asia/Shanghai')
PRICE=100
DAYS=7
DAILY=100000
MAX_ORDER=5000
PILOT = __import__('os').environ.get('HUYOU_PRIMARY_SCHOOL', '')

def initialize(con):
    con.execute("""CREATE TABLE IF NOT EXISTS huyou_trial_live(
        school TEXT PRIMARY KEY, order_no TEXT NOT NULL UNIQUE,
        amount INTEGER NOT NULL, created INTEGER NOT NULL,
        trade_no TEXT UNIQUE, paid_at INTEGER, expires INTEGER
    )""")

def create(con, school, now):
    if school!=PILOT:
        raise ValueError('1 元体验暂未向本圈开放')
    with con:
        con.execute('BEGIN IMMEDIATE')
        row=con.execute("""SELECT s.suspended,s.archived,COALESCE(b.paid,0)
              FROM schools s JOIN tenants t ON t.school=s.id
              LEFT JOIN circle_billing b ON b.school=s.id WHERE s.id=?""",(school,)).fetchone()
        if not row or any(row):raise ValueError('当前圈子不能购买体验')
        existing=con.execute('SELECT order_no,paid_at FROM huyou_trial_live WHERE school=?',(school,)).fetchone()
        if existing:
            if existing[1]:raise ValueError('这个圈子已经购买过 1 元体验')
            return existing[0]
        dt=datetime.fromtimestamp(now,ZONE)
        begin=int(dt.replace(hour=0,minute=0,second=0,microsecond=0).timestamp())
        reserved=con.execute('SELECT COALESCE(SUM(amount),0) FROM huyou_trial_live WHERE paid_at IS NULL OR paid_at>=?',(begin,)).fetchone()[0]
        if PRICE>MAX_ORDER or reserved+PRICE>DAILY:
            raise ValueError('今日支付额度已满')
        order='vibetrial'+secrets.token_hex(16)
        con.execute('INSERT INTO huyou_trial_live(school,order_no,amount,created) VALUES(?,?,?,?)',(school,order,PRICE,now))
        return order

def settle(con, number, reference, amount, now):
    if not reference:raise ValueError('缺少支付宝交易号')
    with con:
        con.execute('BEGIN IMMEDIATE')
        row=con.execute('SELECT school,amount,trade_no,expires FROM huyou_trial_live WHERE order_no=?',(number,)).fetchone()
        if not row or amount!=row[1]:raise ValueError('订单或金额不一致')
        school,_,previous,expires=row
        if previous:
            if previous!=reference:raise ValueError('交易号不一致')
            return expires
        dt=datetime.fromtimestamp(now,ZONE)
        starts=int((dt.replace(hour=0,minute=0,second=0,microsecond=0)+timedelta(days=1)).timestamp())
        con.execute("""INSERT INTO service_access(circle,starts,expires,opened,day_rule)
            VALUES(?,?,?,?,1) ON CONFLICT(circle) DO UPDATE SET
              opened=CASE WHEN service_access.expires>? THEN service_access.opened ELSE excluded.opened END,
              starts=CASE WHEN service_access.expires>? THEN service_access.starts ELSE excluded.starts END,
              expires=CASE WHEN service_access.expires>? THEN service_access.expires+? ELSE excluded.expires END,
              day_rule=1""",(school,starts,starts+DAYS*86400,now,now,now,now,DAYS*86400))
        expires=con.execute('SELECT expires FROM service_access WHERE circle=?',(school,)).fetchone()[0]
        con.execute('UPDATE huyou_trial_live SET trade_no=?,paid_at=?,expires=? WHERE order_no=?',(reference,now,expires,number))
        return expires
