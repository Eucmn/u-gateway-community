"""Single-use activation and per-tenant expiry. No HTTP/UI integration yet."""
import hashlib
import secrets
import sqlite3
import time
from term_calendar import window
from contextlib import contextmanager

class Licenses:
    def __init__(self, path):
        self.path=str(path)
        with self.db() as c:
            c.executescript('''CREATE TABLE IF NOT EXISTS tenants (
              id TEXT PRIMARY KEY, name TEXT NOT NULL, expires INTEGER NOT NULL, suspended INTEGER NOT NULL DEFAULT 0);
              CREATE TABLE IF NOT EXISTS cards (
              digest TEXT PRIMARY KEY, days INTEGER NOT NULL, note TEXT NOT NULL,
              target TEXT, used_by TEXT, used_at INTEGER);
              CREATE TABLE IF NOT EXISTS license_audit (
              at INTEGER, tenant TEXT, action TEXT);''')
            columns={r[1] for r in c.execute('PRAGMA table_info(tenants)')}
            for name in ('opened','starts'):
                if name not in columns:c.execute('ALTER TABLE tenants ADD COLUMN '+name+' INTEGER')
            if 'day_rule' not in columns:c.execute('ALTER TABLE tenants ADD COLUMN day_rule INTEGER NOT NULL DEFAULT 0')
            for uid,expires in c.execute('SELECT id,expires FROM tenants WHERE day_rule=0').fetchall():
                row=c.execute("SELECT min(at) FROM license_audit WHERE tenant=? AND action='activate'",(uid,)).fetchone()
                if row and row[0] is not None:
                    opened=row[0];starts,_=window(opened,1)
                    c.execute('UPDATE tenants SET opened=?,starts=?,expires=?,day_rule=1 WHERE id=?',(opened,starts,expires+starts-opened,uid))
    @contextmanager
    def db(self):
        c=sqlite3.connect(self.path,timeout=10)
        c.execute('PRAGMA foreign_keys=ON')
        try:
            with c:
                yield c
        finally:
            c.close()
    def issue(self, days, note='', target=None):
        if isinstance(days,bool) or not isinstance(days,int) or not 1<=days<=3650:
            raise ValueError('有效天数应为1–3650的整数')
        key=secrets.token_urlsafe(24)
        with self.db() as c:
            if target and not c.execute('SELECT 1 FROM tenants WHERE id=?',(target,)).fetchone():
                raise ValueError('续费目标不存在')
            c.execute('INSERT INTO cards VALUES (?,?,?,?,NULL,NULL)',
                      (hashlib.sha256(key.encode()).hexdigest(),days,str(note),target))
        return key
    def activate(self, key, name='', tenant=None, now=None):
        now=int(time.time() if now is None else now)
        with self.db() as c:
            c.execute('BEGIN IMMEDIATE')
            digest=hashlib.sha256(key.encode()).hexdigest()
            row=c.execute('SELECT days,target,used_by FROM cards WHERE digest=?',(digest,)).fetchone()
            if not row or row[2] is not None:raise ValueError('卡密无效或已使用')
            days,target,_=row
            if target:
                if tenant!=target:raise ValueError('续费卡与当前后台不匹配')
                old=c.execute('SELECT expires FROM tenants WHERE id=?',(tenant,)).fetchone()
                if not old:raise ValueError('后台不存在')
                if now<old[0]:
                    expires=old[0]+days*86400
                    c.execute('UPDATE tenants SET expires=? WHERE id=?',(expires,tenant))
                else:
                    starts,expires=window(now,days)
                    c.execute('UPDATE tenants SET opened=?,starts=?,expires=?,day_rule=1 WHERE id=?',(now,starts,expires,tenant))
            else:
                if tenant or not str(name).strip():raise ValueError('开通卡需要社区名称，不能绑定已有后台')
                tenant=secrets.token_hex(16);starts,expires=window(now,days)
                c.execute('INSERT INTO tenants(id,name,expires,suspended,opened,starts,day_rule) VALUES (?,?,?,0,?,?,1)',(tenant,str(name).strip(),expires,now,starts))
            c.execute('UPDATE cards SET used_by=?,used_at=? WHERE digest=?',(tenant,now,digest))
            c.execute('INSERT INTO license_audit VALUES (?,?,?)',(now,tenant,'renew' if target else 'activate'))
        return {'tenant':tenant,'expires':expires}
    def access(self, tenant, now=None):
        now=int(time.time() if now is None else now)
        with self.db() as c:row=c.execute('SELECT expires,suspended FROM tenants WHERE id=?',(tenant,)).fetchone()
        return {'can_login':bool(row),'can_execute':bool(row and not row[1] and now<row[0]),
                'expires':row[0] if row else None}
